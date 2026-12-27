// 事件流里的一行：对象类别或合并后的一段，点开后是字段、JSON、复制与下载。内容在展开时才生成。
import { h, bytes, clock, copy, download, drawer, b64size, b64bytes } from '../ui.js';
import { describe, special, kindOf, DIRECTION } from '../events.js';

const LONG = 240;

function binary(b64, name) {
  const size = b64size(b64);
  const box = drawer(() => {
    const head = b64bytes(b64.slice(0, 344)).subarray(0, 256), lines = [];
    for (let i = 0; i < head.length; i += 16) {
      const row = [...head.subarray(i, i + 16)];
      lines.push(`${i.toString(16).padStart(4, '0')}  ${row.map((b) => b.toString(16).padStart(2, '0')).join(' ').padEnd(47)}  ${row.map((b) => (b > 31 && b < 127 ? String.fromCharCode(b) : '.')).join('')}`);
    }
    return h('pre', { class: 'code', tabindex: '0', 'aria-label': '十六进制内容' }, lines.join('\n') + (size > 256 ? `\n前 256 字节，共 ${bytes(size)}` : ''));
  });
  const see = h('button', { class: 'btn soft', type: 'button', 'aria-expanded': 'false', onclick: () => { const on = !box.classList.contains('on'); box.set(on); see.setAttribute('aria-expanded', String(on)); } }, '查看');
  return h('div', { class: 'bin' }, h('div', { class: 'ops' }, h('span', null, `二进制，${bytes(size)}`), see,
    h('button', { class: 'btn soft', type: 'button', onclick: () => copy(b64, ' base64 内容') }, '复制'),
    h('button', { class: 'btn soft', type: 'button', onclick: () => download(name, b64bytes(b64), 'application/octet-stream') }, '下载')), box);
}

function leaf(v, name) {
  const s = special(v);
  if (s === '$base64') return binary(v.$base64, `${name}.bin`);
  if (s === '$datetime') return h('span', null, new Date(v.$datetime).toLocaleString('zh-CN', { hour12: false }));
  if (s === '$uid') return h('span', null, `UID ${v.$uid}`);
  if (typeof v === 'string' && v.length > LONG) {
    const el = h('span', null, `${v.slice(0, LONG)}… `, h('button', { class: 'btn soft', type: 'button', onclick: () => el.replaceChildren(v) }, `显示全部 ${v.length} 个字符`));
    return el;
  }
  return h('span', null, v === '' ? '空' : String(v));
}
function tree(obj, name, depth = 0) {
  const entries = Object.entries(obj), ul = h('ul', { class: 'tree' });
  const put = (from) => {
    for (const [k, v] of entries.slice(from, from + 100)) {
      if (depth === 0 && k === '$class') continue;
      if (v && typeof v === 'object' && !special(v) && Object.keys(v).length) {
        const n = Object.keys(v).length, box = drawer(() => tree(v, `${name}-${k}`, depth + 1));
        const see = h('button', { class: 'btn', type: 'button', 'aria-expanded': 'false', onclick: () => { const on = !box.classList.contains('on'); box.set(on); see.setAttribute('aria-expanded', String(on)); } }, Array.isArray(v) ? `${n} 项` : `${n} 个字段`);
        if (depth < 1 && n <= 8) { box.set(true, true); see.setAttribute('aria-expanded', 'true'); }
        ul.append(h('li', null, h('span', { class: 'k' }, k), h('div', null, see, box)));
      } else ul.append(h('li', null, h('span', { class: 'k' }, k), v && typeof v === 'object' && !special(v) ? h('span', null, Array.isArray(v) ? '空数组' : '空对象') : leaf(v, `${name}-${k}`)));
    }
    if (from + 100 < entries.length) ul.append(h('li', null, h('button', { class: 'btn', type: 'button', onclick: (e) => { e.target.closest('li').remove(); put(from + 100); } }, `继续显示，还有 ${entries.length - from - 100} 项`)));
  };
  put(0);
  return ul;
}
// 展示用的 JSON 缩短超长字符串；复制和下载始终是完整内容
const brief = (v) => JSON.stringify(v, (k, x) => (typeof x === 'string' && x.length > 160 ? `${x.slice(0, 120)}…（共 ${x.length} 个字符）` : x), 2);

function detail(e) {
  const name = `event-${e.seq}`, pane = h('div', { class: 'pane' }), full = () => JSON.stringify(e, null, 2);
  let json = false;
  const show = () => {
    flip.textContent = json ? '查看字段' : '查看 JSON';
    if (json) pane.replaceChildren(h('pre', { class: 'code', tabindex: '0', 'aria-label': '事件 JSON' }, brief(e)));
    else if (e.plist) pane.replaceChildren(tree(e.plist, name));
    else if (e.payload_b64 !== undefined) pane.replaceChildren(...[e.plist_error && h('p', { class: 'fault' }, e.plist_error), binary(e.payload_b64, `${name}.bin`)].filter(Boolean));
    else pane.replaceChildren(tree({ 序号: e.value }, name));
  };
  const btn = (t, fn) => h('button', { class: 'btn soft', type: 'button', onclick: fn }, t);
  const flip = btn('', () => { json = !json; show(); });
  show();
  return h('div', { class: 'detail' }, pane, h('div', { class: 'ops' }, btn('复制', () => copy(full(), '事件 JSON')), btn('下载', () => download(`${name}.json`, full())), flip));
}

const stamp = (t) => { const s = clock(t, true); return [h('span', { class: 'hm' }, s.slice(0, 6)), s.slice(6)]; };

function shell({ cls, title, time, size, label, build }) {
  const box = drawer(build);
  const text = h('span', { class: 'cls' }, h('span', null, title));
  const head = h('button', { class: 'head', type: 'button', 'aria-expanded': 'false', 'aria-label': label, onclick: () => set(!box.classList.contains('on')) }, text, h('span', { class: 'at soft' }, time), h('span', { class: 'size soft' }, size));
  const li = h('li', { class: `ev ${cls}` }, head, box);
  function set(on) { box.set(on); head.setAttribute('aria-expanded', String(on)); li.classList.toggle('open', on); }
  return li;
}

export function eventRow(g) {
  const e = g.events[0], d = describe(g);
  return shell({
    cls: `${e.direction} ${kindOf(e)}${d.quiet ? ' quiet' : ''}`, title: d.title, time: stamp(e.ts), size: d.size,
    label: `${DIRECTION[e.direction]}，${d.title}，${clock(e.ts, true)}${d.size ? `，${d.size}` : ''}`,
    build: () => (g.events.length === 1 ? detail(e) : run(g)),
  });
}
// 合并的一段：展开后逐个列出，每个还能再展开
function run(g) {
  const ol = h('ol', { class: 'inner' });
  const put = (n) => {
    ol.append(...g.events.slice(n, n + 50).map((e) => shell({
      cls: `${e.direction} quiet`, title: kindOf(e) === 'beat' ? `${DIRECTION[e.direction]}，序号 ${e.value}` : `第 ${e.seq} 个`, time: stamp(e.ts), size: e.size ? bytes(e.size) : '',
      label: `事件 ${e.seq}`, build: () => detail(e),
    })));
    if (n + 50 < g.events.length) { const li = h('li', null, h('button', { class: 'btn soft', type: 'button', onclick: () => { li.remove(); put(n + 50); } }, `继续显示，还有 ${g.events.length - n - 50} 个`)); ol.append(li); }
  };
  put(0);
  return ol;
}
