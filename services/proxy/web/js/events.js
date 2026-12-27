// 解码后的事件怎样归类、合并与命名。
import { bytes, b64size, num } from './ui.js';

export const DIRECTION = { request: '请求', response: '响应' };
export const KINDS = { object: '对象', raw: '二进制数据', beat: '控制帧' };
export const kindOf = (e) => (e.type === 2 ? 'object' : e.type === 3 || e.type === 4 ? 'beat' : 'raw');

export const special = (v) => {
  if (!v || typeof v !== 'object' || Array.isArray(v)) return null;
  const k = Object.keys(v);
  return k.length === 1 && ['$base64', '$datetime', '$uid'].includes(k[0]) ? k[0] : null;
};

// 主要内容是一段二进制的对象，例如音频分块
const heavy = (e) => e.plist && Object.values(e.plist).some((v) => special(v) === '$base64' && b64size(v.$base64) > e.size / 2);

const runKey = (e) => {
  const k = kindOf(e);
  if (k === 'beat') return 'beat';
  if (k === 'raw') return `${e.direction}/${e.type}`;
  return heavy(e) ? `${e.direction}/${e.plist.$class}` : null;
};

// 连续的二进制数据、音频分块和控制帧合成一行，避免淹没解开的对象
export function groupRuns(events) {
  const out = [];
  for (const e of events) {
    const key = runKey(e), last = out.at(-1);
    if (key && last?.key === key) last.events.push(e);
    else out.push({ key, events: [e] });
  }
  return out;
}

export function describe(g) {
  const e = g.events[0], n = g.events.length, k = kindOf(e);
  const size = g.events.reduce((a, x) => a + (x.size ?? 0), 0);
  const many = (unit) => (n > 1 ? `，${num(n)} ${unit}` : '');
  return {
    title: k === 'object' ? (e.plist ? `${e.plist.$class ?? '未命名对象'}${many('个')}` : '无法解析的对象') : `${KINDS[k]}${many(k === 'raw' ? '帧' : '个')}`,
    size: size ? bytes(size) : '',
    quiet: !!g.key || !e.plist,
  };
}
