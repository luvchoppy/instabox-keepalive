#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
InstaBox 免费版保活脚本（跑在机器内部，由白虎面板按 cron 调度）

目标：把免费版单次运行从 120 分钟一路顶到 480 分钟，并且在撞到硬上限
之前主动手动暂停（manual pause 会把"跑满被挂"的连续计数清零、且不产生冷却），
下一次被外部 lifeline 唤醒后又是全新的 120 分钟。

它只做两件事：
  1) 每次运行都调一次 exec，向平台登记"这台机器在用" —— 这是 max-run
     从 120 延到 240/360/480 的唯一依据（wake / 租约都不算"在用"）。
  2) 跑到 sleep_at 分钟时主动 suspend；quiet_hours 里的时段最多推迟
     defer_max 分钟，避开自己的每日签到脚本。

用法:
  python3 keepalive.py            # 正常执行（就是 cPanel 里每分钟被调的那次）
  python3 keepalive.py --status   # 只打印状态，不登记使用、不暂停
  python3 keepalive.py --no-suspend  # 登记使用但绝不暂停（调试用）
"""

import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "https://api.instabox.sh"
CFG_PATH = os.environ.get("KEEPALIVE_CONFIG", "/app/data/keepalive/config.json")
STATE_DIR = os.environ.get("KEEPALIVE_STATE_DIR", "/app/data/keepalive")
TTL_MINUTES = 60000  # ms per minute


# ---------------------------------------------------------------- config

DEFAULTS = {
    "machine_id": "",
    "api_key": "",
    "sleep_at_minutes": 462,   # 主动暂停的时间点（必须 < 480）
    "hard_cap_minutes": 478,   # 兜底：到这儿无条件暂停
    "defer_max_minutes": 15,   # quiet_hours 内最多推迟多久（462+15 < 480）
    "quiet_hours": ["07:30-08:30"],
    "register_use": True,
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        print(f"[warn] 配置文件不存在: {CFG_PATH}，使用默认值")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 配置文件读取失败: {exc}")
    cfg["machine_id"] = os.environ.get("IBK_MACHINE_ID", cfg.get("machine_id", ""))
    cfg["api_key"] = os.environ.get("IBK_API_KEY", cfg.get("api_key", ""))
    return cfg


# ---------------------------------------------------------------- http


def api(cfg, method, path, body=None, timeout=20):
    url = BASE + path
    data = None
    headers = {
        "X-API-Key": cfg["api_key"],
        "Content-Type": "application/json",
        "User-Agent": "ibk-keepalive/1.0",
    }
    if method in ("POST", "PUT", "PATCH"):
        headers["Idempotency-Key"] = f"ka-{int(time.time())}-{random.randint(1000, 9999)}"
    if body is not None:
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw[:400]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:400]}
    except urllib.error.URLError as exc:
        return 0, {"error": str(exc.reason)}


# ---------------------------------------------------------------- helpers


def now_local():
    return datetime.now().astimezone()


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def in_quiet_hours(cfg):
    stamp = now_local()
    minutes = stamp.hour * 60 + stamp.minute
    for span in cfg.get("quiet_hours") or []:
        try:
            start_s, end_s = span.split("-")
            sh, sm = (int(x) for x in start_s.split(":"))
            eh, em = (int(x) for x in end_s.split(":"))
        except ValueError:
            continue
        start, end = sh * 60 + sm, eh * 60 + em
        if start <= end:
            if start <= minutes < end:
                return span
        else:  # 跨零点，例如 23:00-01:00
            if minutes >= start or minutes < end:
                return span
    return None


def write_state(payload):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        payload["checked_at"] = now_local().isoformat(timespec="seconds")
        with open(os.path.join(STATE_DIR, "state.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        with open(os.path.join(STATE_DIR, "keepalive.log"), "a", encoding="utf-8") as f:
            f.write(f"{payload['checked_at']} {payload.get('action', '')} "
                    f"{payload.get('detail', '')}\n")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 写状态失败: {exc}")


# ---------------------------------------------------------------- actions


def register_use(cfg):
    """向平台登记一次'命令执行'，这是 max-run 延长的依据。"""
    status, payload = api(cfg, "POST", f"/v1/machines/{cfg['machine_id']}/exec",
                          {"cmd": "true", "timeoutMs": 5000})
    if status in (200, 202):
        return True, f"exec {status}"
    return False, f"exec {status} {json.dumps(payload, ensure_ascii=False)[:160]}"


def suspend(cfg):
    status, payload = api(cfg, "POST", f"/v1/machines/{cfg['machine_id']}/suspend", {})
    return status, json.dumps(payload, ensure_ascii=False)[:200]


# ---------------------------------------------------------------- main


def main(argv):
    cfg = load_config()
    status_only = "--status" in argv
    no_suspend = "--no-suspend" in argv

    if not cfg.get("machine_id") or not cfg.get("api_key"):
        print("[fatal] 缺少 machine_id / api_key，检查 " + CFG_PATH)
        return 2

    status, machine = api(cfg, "GET", f"/v1/machines/{cfg['machine_id']}")
    if status != 200:
        print(f"[fatal] 读取机器状态失败: {status} {machine}")
        return 3

    state = machine.get("state")
    run_started = parse_ts(machine.get("runStartedAt"))
    elapsed = (datetime.now(timezone.utc) - run_started).total_seconds() / 60 if run_started else None
    limit = machine.get("maxRunMinutes")
    cooldown = parse_ts(machine.get("cooldownUntil"))

    stamp = now_local().strftime("%m-%d %H:%M")
    head = (f"[{stamp}] state={state} run={('%.0f' % elapsed) if elapsed is not None else '-'}min"
            f" limit={limit}min")

    if state != "running":
        print(f"{head} 非运行状态，跳过")
        write_state({"action": "skip", "detail": f"state={state}", "elapsed": elapsed})
        return 0

    if cooldown and cooldown > datetime.now(timezone.utc):
        print(f"{head} 冷却中，至 {cooldown.isoformat()}")
        write_state({"action": "cooldown", "detail": cooldown.isoformat(), "elapsed": elapsed})
        return 0

    if status_only:
        print(head)
        return 0

    # 1) 登记使用：每次 tick 都做，保证"最近 30 分钟"里至少有 5 分钟在用
    used, detail = register_use(cfg) if cfg.get("register_use") else (True, "register_use=false")
    print(f"{head} 登记使用 -> {'ok' if used else 'fail'} ({detail})")

    action = "tick"
    note = detail

    # 2) 到点主动暂停，避免撞 480 硬上限带来冷却
    if elapsed is not None and not no_suspend:
        quiet = in_quiet_hours(cfg)
        if elapsed >= cfg["hard_cap_minutes"]:
            action = "suspend"
            code, msg = suspend(cfg)
            note = f"硬上限兜底 elapsed={elapsed:.0f}min -> suspend {code} {msg}"
        elif elapsed >= cfg["sleep_at_minutes"]:
            if quiet:
                over = elapsed - cfg["sleep_at_minutes"]
                if over < cfg["defer_max_minutes"]:
                    action = "defer"
                    note = f"静默时段 {quiet}，推迟暂停（已超 {over:.0f}/{cfg['defer_max_minutes']}min）"
                else:
                    action = "suspend"
                    code, msg = suspend(cfg)
                    note = f"静默时段推迟到上限 elapsed={elapsed:.0f}min -> suspend {code} {msg}"
            else:
                action = "suspend"
                code, msg = suspend(cfg)
                note = f"到达 sleep_at elapsed={elapsed:.0f}min -> suspend {code} {msg}"

    print(f"[{stamp}] action={action} {note}")
    write_state({
        "action": action,
        "detail": note,
        "state": state,
        "elapsed_minutes": round(elapsed, 1) if elapsed is not None else None,
        "max_run_minutes": limit,
        "run_started_at": machine.get("runStartedAt"),
        "quiet_window": in_quiet_hours(cfg),
    })
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))