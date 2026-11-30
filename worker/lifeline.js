/**
 * InstaBox lifeline (Cloudflare Worker + Cron Trigger)
 *
 * 机器里的 keepalive.py 会在跑到 sleep_at 分钟时主动 POST /suspend，
 * 这是"手动暂停"：平台会把"连续跑满被挂"的计数清零，也不会产生冷却。
 * 但机器睡着以后，里面任何东西都不会再运行，所以需要一个机器之外的东西
 * 把它叫醒 —— 就是这个 Worker 的定时触发器（免费计划够用）。
 *
 * 每个 tick 只做三件事：
 *   1. 机器处于冷却期（cooldownUntil 未到）→ 什么都不做
 *   2. state=suspended → POST /resume；state=stopped → POST /start
 *   3. 兜底：机器还在 running 但已经接近 480 分钟硬上限 → POST /suspend
 *      （正常情况下 keepalive.py 已经先做了，这只是防它没跑起来）
 *
 * 需要的绑定：
 *   IBK_API_KEY  (secret)   机器所属工作区的 API key，ibk_ 开头
 *   IBK_MACHINE  (var)      machine id，m_ 开头
 */

const BASE = 'https://api.instabox.sh';

async function ibk(env, method, path, body) {
  const headers = {
    'X-API-Key': env.IBK_API_KEY,
    'Content-Type': 'application/json',
    'User-Agent': 'ibk-lifeline/1.0',
  };
  if (method !== 'GET') headers['Idempotency-Key'] = crypto.randomUUID();
  const res = await fetch(BASE + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* 非 JSON 就把原文带回去 */ }
  return { status: res.status, json, text };
}

export async function tick(env) {
  const id = env.IBK_MACHINE;
  if (!id || !env.IBK_API_KEY) return { ok: false, reason: 'missing env' };

  const got = await ibk(env, 'GET', `/v1/machines/${id}`);
  if (got.status !== 200) {
    return { ok: false, reason: `get ${got.status}`, body: got.text.slice(0, 200) };
  }
  const m = got.json;
  const now = Date.now();

  if (m.cooldownUntil && Date.parse(m.cooldownUntil) > now) {
    return { ok: true, action: 'cooldown', until: m.cooldownUntil, state: m.state };
  }

  if (m.state === 'suspended') {
    // 刚被挂起的一分钟内不抢跑，避免和自己的 suspend 操作打架
    const since = m.autoSuspendedAt ? now - Date.parse(m.autoSuspendedAt) : Infinity;
    if (since < 30 * 1000) {
      return { ok: true, action: 'wait', state: m.state, reason: 'just suspended' };
    }
    const r = await ibk(env, 'POST', `/v1/machines/${id}/resume`, {});
    return { ok: r.status < 300, action: 'resume', status: r.status, body: r.text.slice(0, 200) };
  }

  if (m.state === 'stopped') {
    const r = await ibk(env, 'POST', `/v1/machines/${id}/start`, {});
    return { ok: r.status < 300, action: 'start', status: r.status, body: r.text.slice(0, 200) };
  }

  if (m.state === 'running' && m.runStartedAt) {
    const elapsed = (now - Date.parse(m.runStartedAt)) / 60000;
    if (elapsed >= 476) {
      const r = await ibk(env, 'POST', `/v1/machines/${id}/suspend`, {});
      return {
        ok: r.status < 300,
        action: 'suspend',
        status: r.status,
        elapsed: Math.round(elapsed),
        body: r.text.slice(0, 200),
      };
    }
    return { ok: true, action: 'noop', state: m.state, elapsed: Math.round(elapsed) };
  }

  return { ok: true, action: 'noop', state: m.state };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(tick(env).then((r) => console.log('tick', JSON.stringify(r))));
  },

  // 仅供手工验证：curl "https://<worker>/tick?key=<LIFELINE_KEY>"
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== '/tick') {
      return new Response('ibk-lifeline ok\n', { status: 200 });
    }
    if (env.LIFELINE_KEY && url.searchParams.get('key') !== env.LIFELINE_KEY) {
      return new Response('forbidden\n', { status: 403 });
    }
    const result = await tick(env);
    return new Response(JSON.stringify(result, null, 2) + '\n', {
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  },
};