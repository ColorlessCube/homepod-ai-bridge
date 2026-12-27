import { app } from '../app.js';
import { ACTIONS, testHost, validatePolicy, canonicalPolicy, printPolicy, parseJson, withIds, stripId, diffPolicy, newId } from '../policy.js';
import { h, choices, toast, confirm, failure, loading, problem, reduced } from '../ui.js';
import { ruleRow } from './rule-row.js';
import { jsonEditor } from './json-editor.js';

const SAMPLES = ['guzzoni.apple.com', 'gdmf.apple.com', '7-courier.push.apple.com', 'www.example.com'];

// 草稿留在模块里：切到别的页面或重新解锁后仍在；换了数据来源才丢弃
const state = { source: null, saved: null, draft: null, text: null, host: '' };
const tidy = ({ id, name, description, tls, protocol, ...r }) => ({ name, ...(description ? { description } : {}), ...r, ...(tls ? { tls } : {}), ...(protocol ? { protocol } : {}) });
const plain = (d) => ({ version: 1, default: d.default, rules: d.rules.map(tidy) });
const isDirty = () => state.saved && (state.text !== null || diffPolicy(state.saved, state.draft).length > 0);
addEventListener('beforeunload', (e) => { if (isDirty()) e.preventDefault(); });

export function mount(el, at) {
  let alive = true, busy = false, serverError = null, openId = null, frozen = false, started = false;
  const rows = new Map();
  if (state.source !== app.raw) Object.assign(state, { source: app.raw, saved: null, draft: null, text: null });

  const input = h('input', { id: 'probe', type: 'text', inputmode: 'url', enterkeyhint: 'done', autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', value: state.host, placeholder: '测试域名', 'aria-label': '测试域名', oninput: () => { state.host = input.value; refresh('test'); }, onkeydown: (e) => { if (e.key === 'Enter') input.blur(); if (e.key === 'Escape') setHost(''); } });
  const setHost = (v) => { input.value = state.host = v; refresh('test'); };
  const verdict = h('div', { class: 'verdict', role: 'status' });
  const list = h('ol', { 'aria-label': '规则，按匹配顺序排列' });
  const rest = h('div', { class: 'rule rest' });
  const btn = (t, fn, soft = true) => h('button', { class: `btn${soft ? ' soft' : ''}`, type: 'button', onclick: fn }, t);
  const addBtn = btn('新增规则', add, false), reloadBtn = btn('从磁盘重新加载', reload), jsonBtn = btn('原始 JSON', () => showJson(!editor.el.classList.contains('on')));
  jsonBtn.setAttribute('aria-expanded', 'false');
  const save = h('div', { class: 'save', role: 'group', 'aria-label': '未保存的更改' });
  const editor = jsonEditor({ onInput: fromJson, onClose: () => { showJson(false); jsonBtn.focus(); } });
  editor.el.inert = true;
  const body = [h('h1', { class: 'skip' }, '路由策略'), h('div', { class: 'test grid' }, input, verdict), list, rest, h('div', { class: 'dock grid' }, h('div', { class: 'tools' }, addBtn, reloadBtn, jsonBtn), save), editor.el];

  function showJson(on) {
    editor.el.classList.toggle('on', on); editor.el.inert = !on; el.classList.toggle('with-json', on);
    jsonBtn.setAttribute('aria-expanded', String(on)); jsonBtn.classList.toggle('soft', !on);
    if (on) refresh('view');
  }

  async function load() {
    try {
      const p = await app.api.getPolicy();
      if (!alive) return;
      const changed = JSON.stringify(p) !== JSON.stringify(app.policy);
      app.policy = p;
      if (!started) { if (!isDirty()) adopt(p); start(); } else if (changed && !isDirty() && openId === null) { adopt(p); editor.text = printPolicy(p); drawRules(); refresh('load'); }
    } catch (e) { if (alive && e.status !== 401 && !started) el.replaceChildren(failure(e, () => { el.replaceChildren(loading('正在读取策略')); load(); })); }
  }
  function adopt(p) {
    const rules = withIds(p.rules, state.draft?.rules);
    state.saved = { default: p.default, rules };
    state.draft = { default: { ...p.default }, rules: rules.map((r) => ({ ...r })) };
    state.text = null;
  }
  function start() {
    started = true;
    el.replaceChildren(...body);
    editor.text = state.text ?? printPolicy(canonicalPolicy(plain(state.draft)));
    drawRules(); refresh('load');
    if (state.text !== null) { fromJson(state.text); showJson(true); }
    focusRule(at.query.get('rule'), true);
  }
  function focusRule(n, instant) {
    const r = n && state.draft?.rules[n - 1];
    if (!r) return;
    toggle(r.id, true, instant);
    rows.get(r.id).el.scrollIntoView({ block: 'nearest', behavior: 'instant' });
  }

  // —— 规则 ——
  const at2 = (id) => state.draft.rules.findIndex((r) => r.id === id);
  const get = (id) => state.draft.rules[at2(id)];
  const set = (id, patch) => { const r = get(id); Object.assign(r, patch); for (const k in r) if (r[k] === undefined) delete r[k]; refresh('rule'); };
  const act = { toggle, move, remove, drag };

  function drawRules() {
    const ids = new Set(state.draft.rules.map((r) => r.id));
    const before = new Map([...rows].map(([id, r]) => [id, r.el.getBoundingClientRect().top]));
    for (const [id, r] of rows) if (!ids.has(id)) { r.el.remove(); rows.delete(id); }
    state.draft.rules.forEach((r, i) => {
      const { id } = r;
      if (!rows.has(id)) rows.set(id, ruleRow({ id, get: () => get(id), set, act }));
      const node = rows.get(id).el;
      if (list.children[i] !== node) list.insertBefore(node, list.children[i] ?? null);
    });
    if (!reduced()) for (const [id, r] of rows) {
      const top = before.get(id);
      if (top === undefined) { if (before.size) r.el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 400 }); continue; }
      const dy = top - r.el.getBoundingClientRect().top;
      if (Math.abs(dy) > 1) r.el.animate([{ transform: `translateY(${dy}px)` }, { transform: 'none' }], { duration: 450, easing: 'cubic-bezier(.22,.8,.2,1)' });
    }
    const a = state.draft.default.action;
    rest.replaceChildren(h('div', { class: 'sum grid', 'data-action': a }, h('div', { class: 'name zh' }, h('span', null, '其余主机')), h('span', { class: 'host soft' }, '以上都不匹配'),
      choices({ name: 'default', label: '默认动作', value: a, disabled: frozen, options: Object.entries(ACTIONS).filter(([v]) => v !== 'intercept'), onChange: (v) => { state.draft.default = { action: v }; rest.firstChild.dataset.action = v; refresh('rule'); } })));
  }

  function toggle(id, on = openId !== id, instant = false) {
    if (openId !== null && (openId !== id || !on)) rows.get(openId)?.open(false);
    openId = on ? id : null;
    if (on) rows.get(id)?.open(true, instant);
    refresh('view');
  }
  function move(id, step) {
    const a = state.draft.rules, i = at2(id), j = i + step;
    if (frozen || j < 0 || j >= a.length) return;
    const back = document.activeElement;
    a.splice(j, 0, ...a.splice(i, 1));
    drawRules(); refresh('rule');
    if (back?.isConnected && !back.disabled) back.focus({ preventScroll: true });
  }
  function remove(id) {
    const a = state.draft.rules, i = at2(id), [gone] = a.splice(i, 1);
    if (openId === id) openId = null;
    drawRules(); refresh('rule');
    (rows.get(a[Math.min(i, a.length - 1)]?.id)?.pick ?? addBtn).focus({ preventScroll: true });
    toast(`已删除 ${gone.name || '未命名规则'}，保存后生效`, { action: '撤销', onAction: () => { if (!alive || a !== state.draft.rules) return; a.splice(i, 0, gone); drawRules(); refresh('rule'); } });
  }
  function add() {
    const used = new Set(state.draft.rules.map((r) => r.name));
    let n = state.draft.rules.length + 1;
    while (used.has(`rule-${n}`)) n++;
    const r = { id: newId(), name: `rule-${n}`, host: '', action: 'passthrough' };
    state.draft.rules.unshift(r);
    drawRules(); toggle(r.id, true); refresh('rule');
    scrollTo({ top: 0, behavior: reduced() ? 'instant' : 'smooth' });
    rows.get(r.id).form().focus();
  }

  function drag(e, id) {
    if (e.button || frozen) return;
    e.preventDefault();
    const { el: me, grip } = rows.get(id);
    grip.setPointerCapture(e.pointerId);
    let y = e.clientY, raf = 0, from, to, y0, boxes = null;
    const a = state.draft.rules;
    // 展开的编辑区先收起，等高度动画结束再量各行的位置
    const wait = openId !== null ? 580 : 0;
    if (wait) toggle(openId, false);
    const timer = setTimeout(() => {
      const r = me.getBoundingClientRect();
      from = to = at2(id);
      boxes = a.map((x) => { const n = rows.get(x.id).el; return { n, top: n.offsetTop, h: n.offsetHeight }; });
      y0 = wait ? r.top + r.height / 2 + scrollY : y + scrollY;
      me.classList.add('dragging'); list.classList.add('sorting');
      raf = requestAnimationFrame(step);
    }, wait);
    const step = () => {
      const edge = y < 110 ? -9 : y > innerHeight - 110 ? 9 : 0;
      if (edge) scrollBy({ top: edge, behavior: 'instant' });
      const dy = y + scrollY - y0, b0 = boxes[from], mid = b0.top + dy + b0.h / 2;
      to = boxes.filter((b, i) => i !== from && b.top + b.h / 2 < mid).length;
      boxes.forEach((b, i) => { b.n.style.transform = i === from ? `translateY(${dy}px)` : i > from && i <= to ? `translateY(${-b0.h}px)` : i < from && i >= to ? `translateY(${b0.h}px)` : ''; });
      raf = requestAnimationFrame(step);
    };
    const onMove = (ev) => { y = ev.clientY; };
    const end = (ev) => {
      clearTimeout(timer); cancelAnimationFrame(raf);
      for (const t of ['pointerup', 'pointercancel']) grip.removeEventListener(t, end);
      grip.removeEventListener('pointermove', onMove);
      if (!boxes) return;
      const moved = ev.type === 'pointerup' && to !== from;
      if (moved) { a.splice(to, 0, ...a.splice(from, 1)); }
      const top = me.getBoundingClientRect().top;
      me.classList.remove('dragging'); list.classList.remove('sorting');
      for (const b of boxes) b.n.style.transform = '';
      // 其余行已经在新位置上，只让手里这一行落下去
      a.forEach((r, i) => { const n = rows.get(r.id).el; if (list.children[i] !== n) list.insertBefore(n, list.children[i] ?? null); });
      if (!reduced()) me.animate([{ transform: `translateY(${top - me.getBoundingClientRect().top}px)` }, { transform: 'none' }], { duration: 300, easing: 'cubic-bezier(.22,.8,.2,1)' });
      grip.focus({ preventScroll: true });
      refresh(moved ? 'rule' : 'view');
    };
    grip.addEventListener('pointermove', onMove);
    for (const t of ['pointerup', 'pointercancel']) grip.addEventListener(t, end);
  }

  // —— 同步：草稿是唯一来源，JSON 与规则列表都从它更新 ——
  const lineOf = (lines, path) => { for (let p = [...path]; p.length; p.pop()) { const l = lines.get(p.join('/')); if (l) return l[0]; } return 1; };
  function fromJson(text) {
    const parsed = parseJson(text);
    const errors = parsed.error ? [parsed.error] : validatePolicy(parsed.value).map((e) => ({ line: lineOf(parsed.lines, e.path), message: e.message }));
    if (errors.length) { state.text = text; setFrozen(true); refresh('json', errors); return; }
    state.text = null; setFrozen(false);
    const p = canonicalPolicy(parsed.value);
    if (openId !== null) { rows.get(openId)?.open(false); openId = null; }
    state.draft = { default: p.default, rules: withIds(p.rules, state.draft.rules) };
    drawRules(); refresh('json');
  }
  function setFrozen(v) { if (frozen === v) return; frozen = v; addBtn.disabled = v; if (v && openId !== null) { rows.get(openId)?.open(false); openId = null; } drawRules(); }

  let lastHost = null;
  function refresh(from, jsonErrors) {
    if (!alive || !state.draft) return;
    input.style.setProperty('--len', Math.max(1, state.host.length));
    const hit = testHost(state.draft, state.host), n = state.draft.rules.length;
    const own = frozen ? [] : validatePolicy(plain(state.draft));
    state.draft.rules.forEach((r, i) => rows.get(r.id)?.refresh(i, { hit, frozen, count: n, scan: from === 'test' && hit?.host !== lastHost, errors: own.filter((e) => e.path[0] === 'rules' && e.path[1] === i) }));
    lastHost = hit?.host;
    rest.dataset.test = !hit ? '' : hit.index === -1 ? 'hit' : 'skip';
    rest.style.setProperty('--d', from === 'test' ? `${n * 38}ms` : '0ms');
    if (from === 'rule') { serverError = null; editor.text = printPolicy(plain(state.draft)); }
    if (from === 'json') serverError = null;
    const parsed = parseJson(editor.text);
    const errors = jsonErrors ?? (frozen ? validateText(parsed) : own.map((e) => ({ line: lineOf(parsed.lines, e.path), message: e.message })));
    if (serverError?.line) errors.push(serverError);
    const focus = openId !== null ? at2(openId) : hit?.index ?? -1;
    const range = frozen ? null : focus >= 0 ? parsed.lines.get(`rules/${focus}`) : hit ? parsed.lines.get('default') : null;
    editor.mark({ errors, range });
    if (range && from !== 'json' && from !== 'rule') editor.reveal(range[0]);
    drawVerdict(hit, n);
    drawSave(errors.length);
  }
  const validateText = (parsed) => (parsed.error ? [parsed.error] : validatePolicy(parsed.value).map((e) => ({ line: lineOf(parsed.lines, e.path), message: e.message })));

  function drawVerdict(hit, n) {
    const key = hit ? `${hit.index}/${hit.action}/${n}` : '';
    if (verdict.dataset.key === key) return;
    verdict.dataset.key = key;
    if (!hit) { verdict.replaceChildren(h('div', { class: 'samples' }, SAMPLES.map((s) => btn(s, () => setHost(s))))); return; }
    const left = n - hit.index - 1;
    verdict.replaceChildren(h('p', null, hit.index < 0 ? `都不匹配，按默认动作${ACTIONS[hit.action]}。` : `第 ${hit.index + 1} 条命中，${ACTIONS[hit.action]}。`,
      hit.index >= 0 && left > 0 && h('span', { class: 'soft' }, `后面 ${left} 条不再检查。`), ' ', btn('清除', () => { setHost(''); input.focus(); })));
  }

  function drawSave(bad) {
    const dirty = isDirty();
    save.classList.toggle('on', !!dirty); save.inert = !dirty;
    if (!dirty) return;
    const changes = frozen ? [] : diffPolicy(state.saved, state.draft);
    save.classList.toggle('bad', !!serverError || bad > 0);
    save.replaceChildren(
      h('div', { class: 'changes' }, h('b', null, serverError ? '保存失败' : bad ? `${bad} 处需要修正` : `${changes.length} 处更改未保存`), h('span', { class: serverError ? '' : 'soft' }, serverError ? serverError.message : changes.join('，'))),
      h('div', { class: 'do' }, h('button', { class: 'btn commit', type: 'button', disabled: busy || bad > (serverError?.line ? 1 : 0), onclick: commit }, busy ? '正在保存' : '保存并生效'), h('button', { class: 'btn soft', type: 'button', disabled: busy, onclick: discard }, '放弃')));
  }
  function reset(p) {
    if (openId !== null) { rows.get(openId)?.open(false); openId = null; }
    adopt(p); serverError = null; editor.text = printPolicy(canonicalPolicy(p));
    setFrozen(false); drawRules(); refresh('load');
  }
  function discard() { reset({ version: 1, default: state.saved.default, rules: state.saved.rules.map(stripId) }); toast('已放弃更改'); }
  async function commit() {
    busy = true; serverError = null; refresh('view');
    try {
      const p = await app.api.putPolicy(plain(state.draft));
      app.policy = p;
      if (!alive) return;
      busy = false; reset(p);
      toast('已保存，新策略已生效');
    } catch (e) {
      busy = false;
      if (!alive || e.status === 401) return;
      const text = problem(e), m = /rules\[(\d+)\](?:\.(\w+))?/.exec(text), lc = /line (\d+) column (\d+)/.exec(text);
      const lines = parseJson(editor.text).lines;
      serverError = { message: text, line: m ? lineOf(lines, ['rules', +m[1], ...(m[2] ? [m[2]] : [])]) : lc ? +lc[1] : 0 };
      if (m && state.draft.rules[+m[1]]) toggle(state.draft.rules[+m[1]].id, true); else refresh('view');
    }
  }
  async function reload() {
    if (isDirty() && !(await confirm({ title: '放弃未保存的更改？', text: '重新加载会用磁盘上的策略替换当前内容。', yes: '放弃并重新加载', no: '继续编辑' }))) return;
    reloadBtn.disabled = true;
    try {
      const p = await app.api.reloadPolicy();
      app.policy = p;
      if (!alive) return;
      reset(p);
      toast('已从磁盘重新加载');
    } catch (e) { if (alive && e.status !== 401) toast(`重新加载失败：${problem(e)}`, { bad: true, ms: 7000 }); } finally { reloadBtn.disabled = false; }
  }

  // 有草稿或刚在概览读过策略时立即画出来，换页动画才接得上
  if (state.draft && isDirty()) start();
  else if (app.policy) { adopt(app.policy); start(); } else el.append(loading('正在读取策略'));
  load();
  return { update(next) { focusRule(next.query.get('rule')); }, destroy() { alive = false; } };
}
