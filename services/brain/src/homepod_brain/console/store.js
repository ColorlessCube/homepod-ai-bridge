// 设置、密钥改动和请求记录。界面改的先放在 draft / secretDraft 里，存下时一起提交。
import * as api from './api.js';

export const now = { config: null, defaults: null, options: null, secrets: {}, draft: null, secretDraft: {} };
export const log = { enabled: true, list: [], more: false, version: null };

export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const plain = (x) => x !== null && typeof x === 'object' && !Array.isArray(x);

function take({ config, defaults, options, secrets = {} }) {
  Object.assign(now, { config, defaults, options, secrets, draft: structuredClone(config), secretDraft: {} });
}
export const load = async () => take(await api.settings());
export const undo = () => { now.draft = structuredClone(now.config); now.secretDraft = {}; };
export const save = async () => {
  const payload = patch();
  const primary = payload.tts?.order !== undefined && now.draft.tts.order[0];
  if (primary && ttsProblem(primary)) throw new api.Failed(400, ttsProblem(primary));
  if (Object.keys(now.secretDraft).length) payload.secrets = { ...now.secretDraft };
  return take(await api.change(payload));
};

/** 从 from 变成 to 要发送的改动。和配置文件里一样的写 null，意思是取消那处改动。 */
function diff(from, to, base) {
  const out = {};
  for (const key of new Set([...Object.keys(from), ...Object.keys(to)])) {
    const a = from[key], b = to[key];
    if (same(a, b)) continue;
    if (b === undefined) out[key] = null;
    else if (plain(a) && plain(b)) out[key] = diff(a, b, base?.[key]);
    else out[key] = same(b, base?.[key]) ? null : b;
  }
  return out;
}
export const patch = (draft = now.draft) => diff(now.config, draft, now.defaults);

export function count(changes = patch(), path = '') {
  const cfgCount = (() => {
    if (!plain(changes) || /^\.(devices|classifier\.rules|tts\.backends)\.[^.]+$/.test(path)) return 1;
    return Object.entries(changes).reduce((sum, [key, value]) => sum + countInner(value, `${path}.${key}`), 0);
  })();
  return cfgCount + Object.keys(now.secretDraft).length;
}
function countInner(changes, path) {
  if (!plain(changes) || /^\.(devices|classifier\.rules|tts\.backends)\.[^.]+$/.test(path)) return 1;
  return Object.entries(changes).reduce((sum, [key, value]) => sum + countInner(value, `${path}.${key}`), 0);
}

// ———— 名字和去向 ————
export const STEPS = { hear: '听', apple: '发给 Apple', fixed: '固定说法', jev: 'JEV', who: '交给谁', voice: '说' };
export const WHO = { pass_to_siri: 'Apple', fast_qa: '快速回答', complex_question: '深入回答' };
const DOES = { turn_on: '打开', turn_off: '关掉', feed: '执行', activate: '启动', press: '按下' };
export const does = (action) => DOES[action] ?? '执行';
export const actionNote = (action) => action.reason === 'on_homepod' ? '，由 HomePod 执行' : action.ok ? '' : '，没有成功';
export const did = (c) => (c.action === 'feed' ? c.device_name + does(c.action) : does(c.action) + c.device_name);
const source = (kind, id) => now.options[kind].find((x) => x.value === id);
export const sourceName = (kind, id) => source(kind, id)?.name ?? id;
export function ttsProblem(key) {
  const item = source('tts', key);
  if (!item) return '未找到这个语音服务';
  if (item.unavailable) return item.unavailable;
  if (['openai', 'google'].includes(key) && item.missing_token) return '尚未配置语音凭据';
  return null;
}

// 选新的主服务时只保留明确启用的备用项，避免切走后继续向旧服务发请求。
export function setVoiceSource(key, backup = false) {
  const { tts } = now.draft;
  if (ttsProblem(key)) return;
  if (!backup) tts.order = [key, ...tts.order.slice(1).filter(id => id !== key)];
  else if (tts.order.length && !tts.order.includes(key)) tts.order.push(key);
}

// 试听只传所选服务的未保存设置，不调用备用服务，也不带上助手的变更。
export function voiceSample(key, language) {
  const reason = ttsProblem(key);
  if (reason) throw new api.Failed(400, reason);
  const edits = patch().tts?.backends?.[key];
  const tts = { order: [key], ...(edits && { backends: { [key]: edits } }) };
  const text = language === 'en' ? 'Hello, this is a voice sample.' : '你好，这是语音试听。现在的声音听起来怎么样？';
  return api.speak(text, { tts });
}

export const isRule = (id) => id in now.draft.devices || id in now.draft.classifier.rules;
export const named = (id) => now.config.devices[id]?.name ?? now.config.classifier.rules[id]?.name ?? (id === 'assistant' ? '助手' : id);
export const rules = (config) => Object.entries(config.classifier.rules).filter(([, r]) => now.options.jev.unavailable || !r.only_without_jev);

export const helps = (config = now.config) => config.assistant.enabled && [null, '已关闭'].includes(now.options.assistant.unavailable);
export const asked = (category, config = now.config) => (category !== 'pass_to_siri' && category in WHO && helps(config) ? '助手' : 'Apple');

export function share(chances, options) {
  const then = (id) => options[id]?.then ?? id, totals = {};
  for (const [id, chance] of Object.entries(chances)) totals[then(id)] = (totals[then(id)] ?? 0) + chance;
  const [who, total] = Object.entries(totals).reduce((a, b) => (b[1] > a[1] ? b : a));
  const top = Object.keys(chances).filter((id) => then(id) === who).reduce((a, b) => (chances[b] > chances[a] ? b : a));
  return { who, top, total };
}

export function outcome(judged, chances, config) {
  if (judged.commands.length) return judged.commands.map(did).join('，');
  if (judged.decided_by === 'rule') return asked(judged.category, config);
  if (now.options.jev.unavailable) return 'Apple';
  if (!chances) return '问 JEV';
  const { who, total } = share(chances, config.jev.options);
  return asked(total >= config.jev.min_probability ? who : config.jev.unsure, config);
}

// ———— 请求记录 ————
const PAGE = 50;
export async function refresh(wait = false) {
  const query = { limit: PAGE, ...(wait && log.version !== null && { changed_after: log.version }) };
  const reply = await api.requests(query), before = JSON.stringify(log.list.slice(0, PAGE));
  if (!log.list.length) log.more = reply.requests.length === PAGE;
  log.enabled = reply.enabled;
  log.version = reply.version;
  const oldest = reply.requests.at(-1)?.id ?? 0;
  log.list = [...reply.requests, ...log.list.filter((r) => r.id < oldest)];
  return before !== JSON.stringify(log.list.slice(0, PAGE));
}
export async function older() {
  const { requests } = await api.requests({ limit: PAGE, before: log.list.at(-1).id });
  log.list.push(...requests);
  log.more = requests.length === PAGE;
}
export function recent() {
  const seen = new Map();
  for (const { id, plan: { debug: { own_text: text, jev } } } of log.list) {
    if (text && !seen.has(text)) seen.set(text, { id, text, at: Math.floor(id / 1000), chances: jev?.choice ? jev.probabilities : null });
    if (seen.size === PAGE) break;
  }
  return [...seen.values()];
}

const answers = new Map();
export function judge(texts, { devices, classifier } = {}) {
  if (!texts.length) return Promise.resolve([]);
  const changes = { ...(devices && { devices }), ...(classifier && { classifier }) };
  const key = JSON.stringify([texts, now.config.devices, now.config.classifier, changes]);
  if (!answers.has(key)) {
    if (answers.size > 30) answers.clear();
    const asking = api.judge(texts, changes, false);
    asking.catch(() => answers.delete(key));
    answers.set(key, asking);
  }
  return answers.get(key);
}
