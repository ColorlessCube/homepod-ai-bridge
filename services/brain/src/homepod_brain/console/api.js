// 和服务说话：带上令牌，把失败变成可以直接显示的话。

export class Failed extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function ask(method, path, body) {
  let reply;
  try {
    reply = await fetch(path, {
      method,
      headers: { Authorization: `Bearer ${localStorage.token ?? ''}`, ...(body !== undefined && { 'Content-Type': 'application/json' }) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(20000),
    });
  } catch { throw new Failed(0, '连不上服务'); }
  if (reply.ok) return reply;
  const said = await reply.json().catch(() => null);
  throw new Failed(reply.status, said?.error?.message ?? said?.error ?? `服务返回了错误 ${reply.status}`);
}
const json = async (...args) => (await ask(...args)).json();

export const settings = () => json('GET', 'admin/settings');
export const change = (patch) => json('PATCH', 'admin/settings', patch);
export const changeSecrets = (patch) => json('PATCH', 'admin/secrets', patch);
export const judge = async (texts, changes, askJev) => (await json('POST', 'admin/try', { texts, changes, ask_jev: askJev })).results;
export const requests = (query) => json('GET', `admin/requests?${new URLSearchParams(query)}`);
export const request = (id) => json('GET', `admin/requests/${id}`);
export const original = (id) => json('GET', `admin/requests/${id}/request`);
export const sound = async (id, which) => (await ask('GET', `admin/requests/${id}/audio/${which}`)).blob();
export async function speak(text, changes) {
  const reply = await ask('POST', 'admin/speak', { text, changes });
  const expected = changes?.tts?.order?.[0], actual = reply.headers.get('X-TTS-Backend');
  if (expected && actual !== expected && (actual || ['openai', 'google'].includes(expected))) {
    throw new Failed(502, '试听来源与所选服务不符，请检查合成设置。');
  }
  return reply.blob();
}
export const voiceName = async (source, id) => (await json('GET', `admin/voices/${source}/${encodeURIComponent(id)}`)).name;
export const entities = () => json('GET', 'admin/entities');
export const services = async () => (await json('GET', 'admin/services')).services;
export const oauthStatus = () => json('GET', 'admin/assistant/oauth');
export const oauthAction = (action) => json('POST', `admin/assistant/oauth/${action}`, {});

// ---- 代理与 HomePod 桥接管理 ----
export const proxyOverview = () => json('GET', 'admin/proxy/overview');
export const proxyBridge = (body) => json('PUT', 'admin/proxy/bridge', body);
export const proxyDeviceLabel = (id, label) => json('PUT', 'admin/proxy/devices/label', { id, label });
export const proxyPolicy = (policy) => json('PUT', 'admin/proxy/policy', policy);
export const proxyPolicyReload = () => json('POST', 'admin/proxy/policy/reload');
export const proxySessionEvents = (id, query = {}) => json('GET', `admin/proxy/sessions/${encodeURIComponent(id)}/events?${new URLSearchParams(query)}`);
export const proxyTemplateExtract = (body) => json('POST', 'admin/proxy/homekit/templates/extract', body);
export const proxyTemplateDelete = (name, action) => json('DELETE', 'admin/proxy/homekit/templates', { name, action });

export async function control(device, action) {
  const id = [...crypto.getRandomValues(new Uint8Array(12))].map((x) => x.toString(16).padStart(2, '0')).join('');
  for (let again = 2; ; again--) {
    try { return await json('POST', 'admin/control', { id, device, action }); } catch (e) {
      if (e.status || !again) throw e;
      await new Promise((r) => setTimeout(r, 800));
    }
  }
}
