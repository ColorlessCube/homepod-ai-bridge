// 策略 JSON 编辑器：行号、着色、规则对应行标记、错误行标记。
import { h, copy } from '../ui.js';

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;');
const paint = (line) => esc(line).replace(/("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null|-?\d[\d.eE+-]*)\b/g, (m, str, colon, lit) => (lit ? `<i class="n">${lit}</i>` : colon ? `<i class="k">${str}</i>${colon}` : `<i class="s${/^"(intercept|passthrough|block)"$/.test(str) ? ` ${str.slice(1, -1)}` : ''}">${str}</i>`));

export function jsonEditor({ onInput, onClose }) {
  const pre = h('pre', { 'aria-hidden': 'true' });
  const area = h('textarea', { 'aria-label': '策略 JSON', spellcheck: 'false', autocapitalize: 'off', autocomplete: 'off', wrap: 'off' });
  const problems = h('ul', { class: 'problems', role: 'alert' });
  const scroll = h('div', { class: 'scroll' }, h('div', { class: 'sheet' }, pre, area));
  const el = h('section', { class: 'json', 'aria-label': '策略 JSON' },
    h('header', null, h('h2', null, '原始 JSON'), h('button', { class: 'btn soft', type: 'button', onclick: () => copy(area.value, '策略 JSON') }, '复制'), h('button', { class: 'btn soft', type: 'button', onclick: onClose }, '关闭')),
    scroll, problems);
  let marks = {};
  const draw = () => {
    const rows = area.value.split('\n');
    pre.innerHTML = rows.map((l, i) => {
      const n = i + 1, bad = marks.bad?.has(n), on = marks.range && n >= marks.range[0] && n <= marks.range[1];
      return `<span class="ln${bad ? ' bad' : ''}${on ? ` on ${marks.action}` : ''}">${paint(l) || ' '}</span>`;
    }).join('');
  };
  area.addEventListener('input', () => { onInput(area.value); });
  area.addEventListener('keydown', (e) => {
    // Tab 缩进；先按 Esc 再按 Tab 可以离开编辑框
    if (e.key === 'Escape') { area.dataset.leave = '1'; return; }
    if (e.key === 'Tab' && !e.shiftKey && !area.dataset.leave) { e.preventDefault(); area.setRangeText('  ', area.selectionStart, area.selectionEnd, 'end'); onInput(area.value); }
    if (e.key !== 'Tab') delete area.dataset.leave;
  });
  const goto = (line, col = 1) => {
    const at = area.value.split('\n').slice(0, line - 1).reduce((a, l) => a + l.length + 1, 0) + col - 1;
    area.focus({ preventScroll: true }); area.setSelectionRange(at, at);
    const row = pre.children[line - 1];
    if (row) scroll.scrollTo({ top: row.offsetTop - scroll.clientHeight / 2, behavior: 'smooth' });
  };
  return {
    el, goto,
    get text() { return area.value; },
    set text(v) { area.value = v; },
    // errors: [{ line, col, message }]；range 为当前命中或正在编辑的规则所在行
    mark({ errors = [], range, action }) {
      marks = { bad: new Set(errors.map((e) => e.line)), range, action };
      draw();
      problems.replaceChildren(...errors.slice(0, 5).map((e) => h('li', null, h('button', { type: 'button', onclick: () => goto(e.line, e.col) }, h('b', null, `第 ${e.line} 行${e.col ? `第 ${e.col} 列` : ''}`), e.message))));
      area.setAttribute('aria-invalid', String(errors.length > 0));
    },
    reveal(line) { const row = pre.children[line - 1]; if (row) scroll.scrollTo({ top: row.offsetTop - 60, behavior: 'smooth' }); },
  };
}
