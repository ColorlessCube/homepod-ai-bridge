// 一条说法：怎么叫、停不停用、换一句检验；还有从一句没对上的话写一条新的。
import * as api from './api.js';
import { WHO, did, isRule, judge, named, now, patch, recent, same } from './store.js';
import { $, app, enter, esc, extra, field, listening, main, on, pieces, row, said, seg, when } from './ui.js';

const ui = { id: null, test: null, tests: {}, seq: 0, voice: false };
let fresh = null; // 正在写的新说法
const SYMBOL = /[\\^$*+?.()[\]{}|]/;
const TOGGLES = new Set(['light', 'switch', 'fan', 'input_boolean', 'climate']);
const VERB = /^(打开|开启|点亮|关掉|关上|关闭|熄灭|灭掉|开|关|开开|关了)$/;
const EMPTY = /^(的|了|一下|把|将|吧|吗|呢|给|到|是|请|帮|帮我|我|这|那|个|\s+)$/;

const holder = (id, config = now.draft) => (id in config.devices ? config.devices : config.classifier.rules);
const verdict = (j) => {
  if (j.commands.length) return j.commands.map(did).join('，');
  return j.decided_by === 'rule' ? j.matched.map((id) => holder(id)[id]?.name ?? named(id)).join('、') : j.device_note ? '不动设备' : '没有对上';
};
const words = (pattern) => [...pattern.matchAll(/\(\?P<w\d+>(.*?)\)/g)].map((m) => m[1].replace(/\\(.)/g, '$1'));

function examples(id, device, rule) {
  if (rule) return [...rule.examples];
  const said_ = recent().filter((r) => device.aliases.some((a) => r.text.includes(a))).map((r) => r.text);
  const toggles = 'turn_on' in device.actions, tests = toggles ? [`帮我把${device.name}关掉吧`, `不要打开${device.name}`, `五分钟后打开${device.name}`, `${device.name}打开了吗`] : [`打开${device.name}`, `不要打开${device.name}`];
  return [...new Set([...said_.slice(0, 2), ...tests])];
}

export function draw(opt, id, test) {
  if (id === 'new' && fresh) return drawNew();
  if (!isRule(id)) return app.go('flow/fixed');
  const config = now.draft, device = config.devices[id], rule = device ? null : config.classifier.rules[id], it = device ?? rule;
  if (ui.id !== id) { ui.id = id; ui.test = null; }
  const tests = (ui.tests[id] ??= examples(id, device, rule));
  if (test) { if (!tests.includes(test)) tests.unshift(test); ui.test = test; }
  if (!tests.includes(ui.test)) [ui.test] = tests;
  const original = holder(id, now.defaults)[id];
  const use = `<span class="opts">${[['1', '在用'], ['', '停用']].map(([v, t]) => `<button data-use="${v}" aria-pressed="${!!v === it.enabled}">${t}</button>`).join('')}${original ? (same(original, it) ? '' : '<button data-reset>恢复默认</button>') : '<button data-delete>删掉</button>'}</span>`;
  extra();
  main.innerHTML = `<div class="two first"><div><h1>${esc(it.name)}</h1><div class="rows">${row('这条说法', use)}${device ? deviceRows(device) : ruleRows(rule)}</div></div>
  <div class="list"><h2>换一句检验</h2>${tests.map((t) => `<button class="no-time" data-test="${esc(t)}" aria-pressed="${t === ui.test}"><span>${esc(t)}</span><em></em></button>`).join('')}
  <div class="line"><input data-enter="test" maxlength="200" placeholder="写一句" aria-label="写一句检验"></div></div></div>`;
  check(tests, opt);
}
const chips = (kind, list, all, hint) => {
  const own = list.filter((x) => !SYMBOL.test(x)), builtIn = list.length - own.length;
  return `<span class="opts">${builtIn ? `<span>自带 ${builtIn} 种写法</span>` : ''}${own.map((x) => `<button class="chip is" data-drop="${esc(x)}" data-of="${kind}" aria-label="去掉 ${esc(x)}" title="去掉"${all.length < 2 ? ' disabled' : ''}>${esc(x)}</button>`).join('')}<input data-enter="${kind}" maxlength="40" placeholder="${hint}" aria-label="${hint}"></span>`;
};
function deviceRows(device) {
  const actions = Object.entries(device.actions), whole = actions.find(([, a]) => a.sentences.length);
  return row('怎么叫它', chips('alias', device.aliases, device.aliases, '加一个叫法'))
    + (whole ? row('整句说法', chips('sentence', whole[1].sentences, whole[1].sentences, '加一句')) : '')
    + row('能做什么', said(...actions.map(([key]) => did({ action: key, device_name: '' })))) + row('控制哪个', said(device.entity_id))
    + actions.filter(([, a]) => a.say).map(([, a]) => row('做完说', said(a.say))).join('');
}
function ruleRows(rule) {
  const mine = rule.patterns.flatMap(words);
  return row(mine.length ? '都听到时' : '听到这些字', mine.length ? said(...mine) : chips('pattern', rule.patterns, rule.patterns, '加一个词')) + row('交给', seg('category', Object.entries(WHO), rule.category))
    + (rule.category === 'pass_to_siri' ? row('Apple 说完', listening('listen', rule.listen_after)) : '');
}

/** 每一句都用现在的设置和改过的设置各判断一次；大字显示选中那一句里起作用的字。 */
async function check(texts, opt = {}) {
  const seq = ++ui.seq;
  try {
    const [before, after] = await Promise.all([judge(texts), judge(texts, patch())]);
    if (seq !== ui.seq || app.page !== 'rule') return;
    const i = texts.indexOf(ui.test);
    field.show(pieces(ui.test, after[i]), { live: opt.live });
    main.querySelectorAll('[data-test] em').forEach((box, k) => { const a = verdict(before[k]), b = verdict(after[k]); box.textContent = a === b ? b : `${a}，改为 ${b}`; });
  } catch (e) { if (seq === ui.seq) app.fail(e); }
}

// ———— 写一条新的 ————
export async function startWriting(text) {
  const parts = [...new Intl.Segmenter('zh', { granularity: 'word' }).segment(text)].filter((s) => /[\p{L}\p{N}]/u.test(s.segment))
    .map((s) => ({ t: s.segment, verb: VERB.test(s.segment), on: !EMPTY.test(s.segment) && !VERB.test(s.segment) }));
  fresh = { text, parts, then: 'home', entity: '', entities: [], trouble: now.options.home_assistant.unavailable };
  if (!fresh.trouble) {
    try { fresh.entities = (await api.entities()).entities; } catch (e) { fresh.trouble = e.message; }
  }
  if (fresh.trouble) fresh.then = 'pass_to_siri';
  // 先选名字里和这句话相同的字最多的那个
  const chars = [...parts.filter((p) => p.on).map((p) => p.t).join('')], score = (e) => chars.filter((c) => e.name.includes(c)).length;
  const best = fresh.entities.reduce((a, b) => (score(b) > (a ? score(a) : 1) ? b : a), null);
  fresh.entity = best?.entity_id ?? '';
  app.go('rule/new');
}
const domain = () => fresh.entity.split('.')[0];
const counts = (p) => p.on && !(p.verb && fresh.then === 'home' && TOGGLES.has(domain()));
/** 起作用的字，连着的合成一段。 */
function chosen() {
  const out = [];
  fresh.parts.forEach((p, i, all) => { if (!counts(p)) return; if (i && counts(all[i - 1])) out.push(out.pop() + p.t); else out.push(p.t); });
  return out;
}

/** 把正在写的加进一份设置里，返回它的编号；还不完整时返回空。 */
function addTo(config) {
  const heard = chosen(), id = (fresh.id ??= `c${Date.now().toString(36)}`), name = heard.join('');
  if (!name) return null;
  if (fresh.then !== 'home') {
    const escape = (t) => t.normalize('NFKC').toLowerCase().replace(/[\\^$*+?.()[\]{}|]/g, '\\$&');
    config.classifier.rules[id] = { name, category: fresh.then, patterns: [heard.map((t, i) => `(?=.*(?P<w${i + 1}>${escape(t)}))`).join('')] };
    return id;
  }
  const entity = fresh.entities.find((e) => e.entity_id === fresh.entity);
  if (!entity) return null;
  // “客厅的灯”和“客厅灯”都算叫法；中间夹着动作的，只用连起来的那个
  const between = fresh.parts.slice(fresh.parts.findIndex(counts), fresh.parts.findLastIndex(counts) + 1);
  const called = [...new Set([between.some((p) => p.verb) ? name : between.map((p) => p.t).join(''), name])];
  const [known, device] = Object.entries(config.devices).find(([, d]) => d.entity_id === entity.entity_id) ?? [];
  const whole = [...new Set([fresh.text, name])], add = (list, more) => { list.push(...more.filter((x) => !list.includes(x))); };
  if (known) {
    if (TOGGLES.has(domain())) add(device.aliases, called); else add(Object.values(device.actions)[0].sentences, whole);
    return known;
  }
  const actions = TOGGLES.has(domain()) ? { turn_on: {}, turn_off: {} } : { [/button$/.test(domain()) ? 'press' : 'activate']: { sentences: whole } };
  config.devices[id] = { name: entity.name || name, aliases: called, entity_id: entity.entity_id, actions };
  return id;
}

function drawNew() {
  const f = fresh, heard = chosen();
  field.show(f.parts.map((p, i) => ({ t: p.t, id: i, w: counts(p) ? 1 : 0, note: p.on && !counts(p) ? '动作' : undefined, pick: () => { p.on = !p.on; app.render(); } })));
  extra();
  const list = f.entities.map((e) => `<option value="${esc(e.entity_id)}"${e.entity_id === f.entity ? ' selected' : ''}>${esc(e.name || e.entity_id)}</option>`).join('');
  const ready = heard.length && (f.then !== 'home' || f.entity);
  main.innerHTML = `<div class="two first"><div><h1>${heard.length ? esc(heard.join('、')) : '点一下起作用的字'}</h1><div class="rows">
    ${row('都听到时', seg('then', [['home', '控制设备', f.trouble], ...Object.entries(WHO)], f.then))}
    ${f.then === 'home' ? row('哪个设备', `<span class="opts"><select data-entity aria-label="哪个设备"><option value="">选一个</option>${list}</select></span>`) + row('从不动设备', said(...Object.keys(now.draft.classifier.blockers))) : ''}</div>
    <div class="do"><button class="solid" data-add${ready ? '' : ' disabled'}>加进固定说法</button><button data-cancel>不写了</button></div></div>
  <div class="list"><h2>加上以后</h2><div class="scroll effect"></div></div></div>`;
  if (ready) preview(); else ui.seq++;
}
async function preview() {
  const seq = ++ui.seq, draft = structuredClone(now.draft), id = addTo(draft), others = recent().filter((r) => r.text !== fresh.text), texts = [fresh.text, ...others.map((r) => r.text)].slice(0, 50);
  let html;
  try {
    const [first, ...rest] = await judge(texts, patch(draft)), hit = (j) => j.matched.includes(id);
    const result = (j) => (j.commands.length ? j.commands.map(did).join('，') : hit(j) ? WHO[j.category] : verdict(j));
    html = `<div class="line no-time"><span>${esc(fresh.text)}</span><em><b>${esc(result(first))}</b></em></div>${rest.map((j, i) => (hit(j) ? `<div class="line no-time"><span>${esc(others[i].text)}</span><em>${esc(result(j))}</em></div>` : '')).join('')}`;
  } catch (e) { html = `<p class="empty">${esc(e.message)}</p>`; }
  const box = $('.effect', main);
  if (seq === ui.seq && box) box.innerHTML = html;
}
main.addEventListener('change', (e) => { if ('entity' in e.target.dataset) { fresh.entity = e.target.value; app.render(); } });

// ———— 操作 ————
const it = () => holder(ui.id)[ui.id];
const LISTS = {
  alias: () => it().aliases, pattern: () => it().patterns,
  sentence: () => Object.values(it().actions).find((a) => a.sentences.length).sentences,
};
const addWord = (kind) => (value) => { const list = LISTS[kind](); if (!list.includes(value)) list.push(value); app.render(); };
Object.assign(enter, {
  alias: addWord('alias'), sentence: addWord('sentence'), pattern: addWord('pattern'),
  test(value) { const tests = ui.tests[ui.id]; if (!tests.includes(value)) tests.push(value); ui.test = value; app.render(); },
});
Object.assign(on, {
  use(yes) { it().enabled = !!yes; app.render(); },
  reset() { holder(ui.id)[ui.id] = structuredClone(holder(ui.id, now.defaults)[ui.id]); app.render(); },
  delete() { delete holder(ui.id)[ui.id]; app.go('flow/fixed'); },
  drop(value, b) { const list = LISTS[b.dataset.of](); list.splice(list.indexOf(value), 1); app.render(); },
  category(id) { it().category = id; app.render(); },
  listen(yes) { it().listen_after = !!yes; app.render(); },
  test(text) { ui.test = text; app.render(); },
  then(id) { fresh.then = id; app.render(); },
  add() { const { text } = fresh, id = addTo(now.draft); fresh = null; delete ui.tests[id]; app.go(`rule/${id}`, text); },
  cancel() { fresh = null; app.go('log'); },
});
