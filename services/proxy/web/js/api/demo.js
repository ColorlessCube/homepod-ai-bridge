// 演示适配器：在浏览器里按真实接口约定模拟服务。tools/serve.mjs 也用它提供真实的 HTTP 接口。
import { ApiError } from './error.js';
import { demoPolicy, buildSessions, materialise, DEMO_TOKEN } from './demo-data.js';
import { validatePolicy, canonicalPolicy } from '../policy.js';

export const SCENARIOS = [
  ['normal', '正常运行'],
  ['offline', '服务离线'],
  ['expired', '令牌失效'],
  ['read-error', '读取失败'],
  ['save-error', '保存失败'],
  ['evicted', '会话被淘汰'],
  ['empty', '没有会话'],
];

export function createDemo({ getToken, latency = [90, 240], store = null }) {
  const boot = Date.now() / 1000;
  const sessions = buildSessions(boot);
  const disk = structuredClone(demoPolicy);
  let policy = canonicalPolicy(store?.get('policy') ?? demoPolicy);
  let scenario = 'normal';

  const summary = (s) => {
    const now = Date.now() / 1000;
    const ev = s.events.filter((e) => e.ts <= now);
    const by = (d, f) => ev.filter((e) => e.direction === d).reduce((a, e) => a + f(e), 0);
    const classes = {};
    for (const e of ev) if (e.plist) classes[e.plist.$class] = (classes[e.plist.$class] ?? 0) + 1;
    const { events, dropped, closes, ...meta } = s;
    return {
      ...meta,
      started_at: +meta.started_at.toFixed(3),
      updated_at: ev.at(-1)?.ts ?? meta.started_at,
      closed_at: closes,
      request_frames: by('request', () => 1) + (dropped * 0.6 | 0),
      response_frames: by('response', () => 1) + dropped - (dropped * 0.6 | 0),
      request_bytes: by('request', (e) => e.size ?? 5) + dropped * 160,
      response_bytes: by('response', (e) => e.size ?? 5) + dropped * 240,
      events_total: ev.length + dropped,
      events_retained: ev.length,
      truncated: dropped > 0,
      classes,
    };
  };

  async function enter({ auth = true, kind = 'read' } = {}) {
    await new Promise((r) => setTimeout(r, latency[0] + Math.random() * (latency[1] - latency[0])));
    if (scenario === 'offline') throw new ApiError(0, '无法连接到服务');
    if (auth && (scenario === 'expired' || getToken() !== DEMO_TOKEN)) throw new ApiError(401, 'unauthorized');
    if (kind === 'read' && scenario === 'read-error') throw new ApiError(500, 'policy file is unreadable: permission denied');
    if (kind === 'save' && scenario === 'save-error') throw new ApiError(500, 'policy save failed: read-only file system');
  }
  const find = (id) => {
    const s = scenario === 'evicted' ? null : sessions.find((x) => x.id === id);
    if (!s) throw new ApiError(404, 'session not found');
    return s;
  };

  return {
    setScenario(v) { scenario = v; },
    get scenario() { return scenario; },
    async health() {
      await enter({ auth: false, kind: 'health' });
      return { status: 'ok', version: '0.1.0', uptime_seconds: +(Date.now() / 1000 - boot + 1053492.4).toFixed(1) };
    },
    async checkToken() { await enter({ kind: 'auth' }); },
    async getPolicy() { await enter(); return structuredClone(policy); },
    async putPolicy(next) {
      await enter({ kind: 'save' });
      const [err] = validatePolicy(next);
      if (err) throw new ApiError(400, err.server);
      policy = canonicalPolicy(next);
      store?.set('policy', policy);
      return structuredClone(policy);
    },
    async reloadPolicy() {
      await enter();
      policy = canonicalPolicy(disk);
      store?.set('policy', policy);
      return structuredClone(policy);
    },
    async listSessions(limit = 50) {
      await enter();
      return scenario === 'empty' ? [] : sessions.slice(0, limit).map(summary);
    },
    async getSession(id) { await enter(); return summary(find(id)); },
    async getEvents(id, { direction, type, offset = 0, limit } = {}) {
      await enter();
      const s = find(id), now = Date.now() / 1000;
      const match = s.events.filter((e) => e.ts <= now && (!direction || e.direction === direction) && (type == null || e.type === type));
      const page = match.slice(offset, limit == null ? undefined : offset + limit);
      const shift = s.dropped;
      return { session: summary(s), total: match.length, offset, events: page.map((e) => ({ ...materialise(e), seq: e.seq + shift })) };
    },
  };
}
