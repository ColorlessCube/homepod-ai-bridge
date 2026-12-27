// 页面共用的小工具：建节点、格式、控件、动效、提示、复制与下载。

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'class') el.className = v;
    else if (k === 'value') el.value = v;
    else if (k === 'html') el.innerHTML = v;
    else if (k === 'style' && typeof v === 'object') for (const [p, x] of Object.entries(v)) el.style.setProperty(p, x);
    else if (k in el && typeof v === 'boolean') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  el.append(...kids.flat(3).filter((c) => c != null && c !== false));
  return el;
}

export const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

export const clock = (t, ms) => {
  const d = new Date(t * 1000);
  const s = d.toLocaleTimeString('zh-CN', { hour12: false });
  return ms ? `${s}.${String(d.getMilliseconds()).padStart(3, '0')}` : s;
};
export const when = (t) => {
  const d = new Date(t * 1000), today = new Date();
  const days = Math.round((new Date(today).setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
  return `${days === 0 ? '今天' : days === 1 ? '昨天' : `${d.getMonth() + 1} 月 ${d.getDate()} 日`} ${clock(t)}`;
};
export const span = (s) => {
  s = Math.max(0, Math.floor(s));
  const d = (s / 86400) | 0, hr = ((s % 86400) / 3600) | 0, m = ((s % 3600) / 60) | 0;
  if (d) return `${d} 天 ${hr} 小时`;
  if (hr) return `${hr} 小时 ${m} 分`;
  return m ? `${m} 分 ${s % 60} 秒` : `${s} 秒`;
};
export const bytes = (n) => (n < 1024 ? `${n} 字节` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);
export const num = (n) => n.toLocaleString('zh-CN');
export const b64size = (s) => Math.max(0, (s.length * 3) / 4 - (s.endsWith('==') ? 2 : s.endsWith('=') ? 1 : 0)) | 0;
export const b64bytes = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

export function toast(text, { bad, action, onAction, ms = 4200 } = {}) {
  const el = h('div', { class: `toast${bad ? ' bad' : ''}` }, h('span', null, text),
    action && h('button', { type: 'button', onclick: () => { el.remove(); onAction(); } }, action));
  const box = document.getElementById('toasts');
  while (box.children.length > 2) box.firstChild.remove();
  box.append(el);
  setTimeout(() => el.remove(), bad || action ? ms * 1.8 : ms);
}

export async function copy(text, what = '内容') {
  try {
    if (navigator.clipboard && isSecureContext) await navigator.clipboard.writeText(text);
    else {
      // 局域网里用 http 打开时浏览器不提供剪贴板接口，只能走选中复制
      const t = h('textarea', { style: { position: 'fixed', opacity: '0' } });
      t.value = text; document.body.append(t); t.select();
      const ok = document.execCommand('copy'); t.remove();
      if (!ok) throw 0;
    }
    toast(`已复制${what}`);
  } catch { toast('浏览器不允许写入剪贴板', { bad: true }); }
}

export function download(name, data, type = 'application/json') {
  const url = URL.createObjectURL(new Blob([data], { type }));
  const a = h('a', { href: url, download: name });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// 单选：一排文字，选中的一项带下划线
export function choices({ name, value, options, onChange, label, disabled }) {
  return h('div', { class: 'choices', role: 'radiogroup', 'aria-label': label }, options.map(([v, text]) =>
    h('label', null, h('input', { type: 'radio', name, value: v, checked: v === value, disabled: !!disabled, onchange: () => onChange(v) }), h('span', null, text))));
}

// 就地展开的区域。内容在第一次展开时才生成；keep 为假时收起后清空
export function drawer(build, { keep = true } = {}) {
  const inner = h('div'), el = h('div', { class: 'drawer', inert: true }, inner);
  let timer;
  el.set = (on, instant) => {
    clearTimeout(timer);
    if (on && !inner.firstChild) inner.append(build());
    el.inert = !on;
    if (on && !instant) void el.offsetHeight;
    el.classList.toggle('on', on);
    if (!on && !keep) timer = setTimeout(() => inner.replaceChildren(), 500);
  };
  return el;
}

// 数字或文字变化时轻轻亮一下
export function setText(el, text) {
  if (el.textContent === text) return;
  const had = el.textContent;
  el.textContent = text;
  if (had && !reduced()) el.animate([{ opacity: 0.25 }, { opacity: 1 }], { duration: 500, easing: 'ease-out' });
}

// 页面切换：两页共有的规则名连续变化，其余部分淡入淡出
const ids = new Map();
function tag(on) {
  const seen = new Set();
  for (const el of document.querySelectorAll('.name > span')) {
    const k = el.textContent;
    if (!ids.has(k)) ids.set(k, `rule-${ids.size}`);
    el.style.viewTransitionName = on && !seen.has(k) ? ids.get(k) : '';
    seen.add(k);
  }
}
export function morph(update) {
  if (!document.startViewTransition || reduced()) { update(); return; }
  tag(true);
  const t = document.startViewTransition(() => { update(); tag(true); });
  t.ready.catch(() => {});
  t.finished.finally(() => tag(false));
}

export const problem = (e) => (e.status === 0 ? '无法连接到服务' : e.message);
export function failure(e, retry) {
  return h('div', { class: 'state', role: 'alert' },
    h('h3', null, e.status === 0 ? '没有连上服务' : '读取失败'),
    h('p', null, e.status ? `服务返回 ${e.status}：${e.message}` : '请确认服务正在运行，并且这台设备能访问它。'),
    h('button', { class: 'btn', type: 'button', onclick: retry }, '重新读取'));
}
export const loading = (text = '正在读取') => h('div', { class: 'state wait', role: 'status' }, h('p', null, text));

export function confirm({ title, text, yes, no = '取消' }) {
  return new Promise((resolve) => {
    const d = h('dialog', { class: 'ask', 'aria-label': title }, h('h2', null, title), text && h('p', null, text),
      h('div', { class: 'row' }, h('button', { class: 'btn', type: 'button', onclick: () => d.close('yes') }, yes), h('button', { class: 'btn soft', type: 'button', onclick: () => d.close() }, no)));
    d.addEventListener('close', () => { resolve(d.returnValue === 'yes'); d.remove(); });
    document.body.append(d); d.showModal();
  });
}
