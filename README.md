# instabox-keepalive

InstaBox **免费版**机器的保活方案：把一个原本 120 分钟就睡的机器，稳定维持在
「几乎一直醒着」的状态，同时不触发免费版的 max-run 冷却。

跑在白虎面板（baihu）里当第一个定时任务；另有一个 Cloudflare Worker
负责在机器睡着后把它叫醒（机器睡着时内部什么都跑不了，这一步必须在外面）。

## 为什么需要它

InstaBox 免费版有三条硬规则（见 `instabox.sh/docs/machines/auto-pause`）：

| 规则 | 数值 | 能不能改 |
| --- | --- | --- |
| 空闲挂起 | 30 分钟没人用就睡 | 免费版固定 |
| 单次运行上限 | 从 120 分钟起，最多 480 分钟 | 免费版不能设，只能靠"在用"延长 |
| 跑满上限后的冷却 | 第 1 次 5–20 分钟，第 2 次 60–75，第 3 次起 120–135 | 免费版不可跳过 |

延长的判定点很关键：**距离上限还剩 5 分钟时**，平台回看"最近 30 分钟内有多少分钟
这台机器在被使用"：

- ≥ 5 分钟 → 上限 +120 分钟
- 1–4 分钟 → 上限 +30 分钟
- 0 分钟 → 不延长，到点挂起

而"在用"只认这几种：`exec` 命令、文件读写、访问公网端口、桌面操作、
终端/SSH 流量、CPU ≥ 0.25 核。**`wake` 调用和 activity lease 都不算**，
所以拿 `wake` 保活是无效的，到 120 分钟照样睡。

## 两层设计

```
┌─ 机器内部：baihu 定时任务 ────────────────┐
│ keepalive.py  每 4 分钟                    │
│   1. GET /v1/machines/{id}  看 runStartedAt│
│   2. POST /exec {"cmd":"true"}  登记"在用" │
│   3. elapsed ≥ 462 → POST /suspend 主动暂停│
└────────────────────────────────────────────┘
                     │ 手动暂停：计数清零、无冷却
                     ▼
┌─ 机器外部：Cloudflare Worker cron ────────┐
│ lifeline.js  每 5 分钟                     │
│   state=suspended → POST /resume           │
│   state=stopped   → POST /start            │
│   running 且 ≥476 分钟 → POST /suspend 兜底│
└────────────────────────────────────────────┘
```

为什么在第 462 分钟主动暂停，而不是让它跑到 480：

- 跑到 480 是**平台**挂起 → 记一次"跑满"，冷却逐次变长（5→60→120 分钟）。
- 你在 462 分钟**手动**暂停 → 文档明确写「run 以空闲挂起或你手动暂停/停止结束时，
  计数清零」，而且手动暂停**没有冷却**。
- 暂停保留内存和进程，`resume` 之后是全新的 120 分钟起算。

于是循环变成：`462 分钟醒着 → 暂停 → 5 分钟内被 Worker 唤醒 → 新的 462 分钟`，
理论在线率 ≈ 462 / 467 ≈ 99%，且永远不吃冷却。

## 目录

```
keepalive.py            机器内脚本（标准库，无依赖）
config.example.json     配置样例，复制到机器上改
worker/lifeline.js      Cloudflare Worker + Cron Trigger
```

## 部署：机器内

```bash
# 1. 放脚本（白虎面板的脚本目录，映射到容器内 /app/data/scripts）
mkdir -p /data/baihu/data/scripts/keepalive /data/baihu/data/keepalive
cp keepalive.py   /data/baihu/data/scripts/keepalive/keepalive.py
cp config.example.json /data/baihu/data/keepalive/config.json
$EDITOR /data/baihu/data/keepalive/config.json   # 填 machine_id 和 api_key

# 2. 白盒测一次（不暂停）
docker exec baihu python3 /app/data/scripts/keepalive/keepalive.py --no-suspend
```

在白虎面板里建一个 cron 任务：

- 名称：`ibk-keepalive`
- 命令：`python3 /app/data/scripts/keepalive/keepalive.py`
- 表达式：`*/4 * * * *`
- 工作目录：`$SCRIPTS_DIR$`

## 部署：Cloudflare Worker

```bash
cd worker
npx wrangler deploy lifeline.js --name ibk-lifeline --compatibility-date 2026-01-01
npx wrangler secret put IBK_API_KEY     # ibk_ 开头的工作区 key
npx wrangler secret put LIFELINE_KEY    # 手工验证用的口令，随便一串
npx wrangler deploy                     # vars 里带上 IBK_MACHINE
```

`wrangler.toml` 最小配置：

```toml
name = "ibk-lifeline"
main = "lifeline.js"
compatibility_date = "2026-01-01"

[vars]
IBK_MACHINE = "m_xxxxxxxxxxxxxxxxxxxxxxxxxx"

[triggers]
crons = ["*/5 * * * *"]
```

手工验证：

```bash
curl "https://<worker>.<account>.workers.dev/tick?key=<LIFELINE_KEY>"
```

## 调参

| 字段 | 作用 | 建议 |
| --- | --- | --- |
| `sleep_at_minutes` | 主动暂停的时间点 | 462（留 18 分钟余量给 480 硬上限） |
| `hard_cap_minutes` | 兜底无条件暂停 | 478 |
| `defer_max_minutes` | 静默时段最多推迟多久 | 15（462+15 < 480，不能更大） |
| `quiet_hours` | 不希望被暂停打断的时段，`HH:MM-HH:MM`，逗号分隔 | 放你自己的每日脚本时间，如 `07:30-08:30` |

`quiet_hours` 是给"每日签到/外发"这类脚本用的：到点该暂停时，如果正处在你的脚本
时间窗里，就往后推，最多 `defer_max_minutes` 分钟，推不动就照常暂停（宁可暂停，
也不要去撞 480 硬上限吃冷却）。

## 注意

- 每 4 分钟一次 `exec` 是刻意的：判定要"最近 30 分钟里 ≥5 分钟在用"，
  4 分钟一 tick 能在窗口里留下 7 个"在用"分钟，留足余量。
- 免费版启动额度：3 次/分钟、50 次/小时、100 次/天；`resume` / `wake` 不算
  "启动次数"，但算每分钟速率。本方案每小时最多 1 次 resume，碰不到上限。
- 如果你的机器被手动 `stop`，Worker 会把它 `start` 起来（这是设计如此）；
  不想要这个行为，把 `lifeline.js` 里 `stopped` 那段删掉。
- 机器睡着期间，所有对外服务（含 Cloudflare Tunnel）都会断，
  `baihu.luvz.top` 会返回 502，直到 Worker 把它叫醒，通常 10–30 秒恢复。