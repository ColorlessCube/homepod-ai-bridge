// 真实服务适配器：同源请求 /healthz 与 /v1/*，令牌只放在请求头里。
import { ApiError } from './error.js';

export function createHttp({ getToken }) {
  async function call(path, { method = 'GET', body, auth = true } = {}) {
    const headers = {};
    const token = getToken();
    if (auth && token) headers.Authorization = `Bearer ${token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res;
    try {
      res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', signal: AbortSignal.timeout(15000) });
    } catch {
      throw new ApiError(0, '无法连接到服务');
    }
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new ApiError(res.status, data?.error ?? `HTTP ${res.status}`);
    if (data === null) throw new ApiError(0, '这个地址没有返回服务数据');
    return data;
  }
  const sid = (id) => `/v1/sessions/${encodeURIComponent(id)}`;
  return {
    health: () => call('/healthz', { auth: false }),
    checkToken: () => call('/v1/policy'),
    getPolicy: () => call('/v1/policy'),
    putPolicy: (p) => call('/v1/policy', { method: 'PUT', body: p }),
    reloadPolicy: () => call('/v1/policy/reload', { method: 'POST' }),
    async listSessions(limit = 50) {
      const data = await call(`/v1/sessions?limit=${limit}`);
      return Array.isArray(data) ? data : data.sessions;
    },
    getSession: (id) => call(sid(id)),
    getEvents(id, opts = {}) {
      const q = new URLSearchParams();
      for (const k of ['direction', 'type', 'offset', 'limit']) if (opts[k] != null) q.set(k, opts[k]);
      return call(`${sid(id)}/events${q.size ? `?${q}` : ''}`);
    },
  };
}
