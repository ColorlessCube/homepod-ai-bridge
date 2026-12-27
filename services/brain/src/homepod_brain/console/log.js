// 记录：每句话的六步，点哪一步，大字就换成那一步的内容。
import * as api from './api.js';
import { startWriting } from './rule.js';
import { STEPS, isRule, log, older, patch } from './store.js';
import { $, $$, app, clock, date, esc, extra, field, loudness, main, on, play } from './ui.js';
import { fromRecord, fromTrial } from './view.js';

const ui = { id: null, step: 'fixed', filter: 'all', trial: null, raw: null, seq: 0 };
const details = new Map(); // 每条记录有哪几段声音、Apple 这次的结果
const done = (r) => r.outcome !== 'working';
const FILTER = {
  all: ['全部', () => true],
  miss: ['没有对上', (r) => done(r) && !!r.plan.debug.own_text && r.plan.debug.decided_by !== 'rule'],
  ours: ['自己处理', (r) => done(r) && r.plan.apple_reply === 'discard'],
  apple: ['用 Apple 的', (r) => done(r) && r.plan.apple_reply !== 'discard'],
  failed: ['没做好', (r) => r.outcome === 'failed'],
};
const SOUNDS = [['heard', '听原话'], ['siri', '听 Apple 的'], ['reply', '听回复']];
const chosen = () => log.list.find((r) => r.id === ui.id) ?? log.list[0];

function detail(id) {
  if (!details.has(id)) {
    const asking = api.request(id);
    asking.catch(() => details.delete(id));
    details.set(id, asking);
  }
  return details.get(id);
}
/** 有录音就用真实的起伏；没有录音，或者一时取不到，就直接换字。 */
function voiceOf(id) {
  const load = async () => ((await detail(id)).audio.heard ? loudness(await api.sound(id, 'heard')) : null);
  return Promise.race([load().catch(() => null), new Promise((r) => { setTimeout(r, 400, null); })]);
}

function rows() {
  let last = '今天';
  return log.list.filter(FILTER[ui.filter][1]).map((r) => {
    const v = fromRecord(r), d = date(v.at), split = d === last ? '' : `<p class="day">${d}</p>`;
    last = d;
    return `${split}<button data-rec="${r.id}" aria-pressed="${!ui.trial && r === chosen()}"><time>${clock(v.at)}</time><span>${esc(v.text || v.silence)}</span><em>${esc(v.short)}</em></button>`;
  }).join('') || '<p class="empty">没有</p>';
}
function column(v, key) {
  const [value, sub] = v.columns[key], span = v.spans[key];
  const bar = span ? `<i style="--l:${(span[0] / v.total) * 100}%;--w:${(span[1] / v.total) * 100}%"></i>` : '';
  return `<button class="col" data-step="${key}" aria-pressed="${key === ui.step}">${bar}<span>${STEPS[key]}</span><b title="${esc(value)}">${esc(value)}</b><em title="${esc(sub)}">${esc(sub)}</em></button>`;
}

export function draw(opt = {}) {
  const v = ui.trial ?? (log.list.length ? fromRecord(chosen()) : null);
  extra();
  if (!v) {
    field.show([{ t: log.enabled ? '还没有人说话' : '没有留记录', w: 0.42 }]);
    main.innerHTML = `<p class="empty">${log.enabled ? '对 HomePod 说一句，或者在上面试一句。' : '服务里设置的留存条数是 0。'}</p>`;
    return;
  }
  const [words, how] = v.words[ui.step], sweep = field.show(words, { ...how, voice: opt.voice, ms: opt.ms });
  const next = v.writable ? '<button data-write>写成固定说法</button>' : v.byRule && isRule(v.matched[0]) ? '<button data-rule>看这条说法</button>' : '';
  main.innerHTML = `<div class="cols">${Object.keys(STEPS).map((key) => column(v, key)).join('')}</div>
  <div class="two"><div class="result"><h1>${esc(v.reply)}</h1><p>${esc(v.about)}</p>${v.trouble ? `<p>${esc(v.trouble)}。</p>` : ''}
    <div class="do"><span class="sounds">${v.say ? '<button data-speak>听回复</button>' : ''}</span>${next}${v.trial ? '' : `<button data-raw aria-expanded="${!!ui.raw}">看原文</button>`}</div></div>
  <div class="list"><h2>${Object.entries(FILTER).map(([key, [name]]) => `<button data-filter="${key}" aria-pressed="${key === ui.filter}">${name}</button>`).join('')}</h2>
    <div class="scroll">${v.trial ? `<button aria-pressed="true"><time>试</time><span>${esc(v.text)}</span><em>${esc(v.short)}</em></button>` : ''}${rows()}${log.more ? '<button data-older class="no-time">更早的</button>' : ''}</div></div></div>
  ${ui.raw && !v.trial ? `<div class="raw">${ui.raw.map(([name, body]) => `<div><h2>${name}</h2><pre tabindex="0">${esc(body)}</pre></div>`).join('')}</div>` : ''}`;
  if (!v.trial) {
    detail(v.id).then((d) => {
      const box = $('.sounds', main);
      if (box && !ui.trial && chosen()?.id === v.id) box.innerHTML = SOUNDS.filter(([key]) => d.audio[key]).map(([key, name]) => `<button data-hear="${key}">${name}</button>`).join('');
    }, () => {});
  }
  if (opt.reveal) { // 试一句：每一步按先后出现
    const seq = ++ui.seq, result = $('.result', main), columns = $$('.col', main);
    [...columns, result].forEach((c) => c.classList.add('wait'));
    columns.forEach((c, i) => setTimeout(() => c.classList.remove('wait'), 260 + i * 110));
    sweep.then(() => seq === ui.seq && result.classList.remove('wait'));
  }
}

async function select(id, step) {
  Object.assign(ui, { id, step, trial: null, raw: null, seq: ui.seq + 1 });
  const { seq } = ui, voice = await voiceOf(id);
  if (seq === ui.seq && app.page === 'log') app.render({ voice, ms: 1100 });
}
/** 有新的话时：停在最新一句上的就跟着换过去，在看以前的就只更新列表。 */
export function arrived(before) {
  const newest = log.list[0].id;
  details.clear(); // 回复、合成完的声音、补报的 Apple 结果可能刚到
  if (newest !== before && !ui.trial && (ui.id === null || ui.id === before)) select(newest, 'fixed');
  else app.render();
}
export function jump(id) { ui.filter = 'all'; app.go('log'); select(id, 'fixed'); }
export function leave() { Object.assign(ui, { trial: null, raw: null, seq: ui.seq + 1 }); }

export async function tryOut(text) {
  const [result] = await api.judge([text], patch(), true);
  app.go('log');
  Object.assign(ui, { trial: fromTrial(result), step: 'fixed', filter: 'all', raw: null });
  scrollTo(0, 0); app.render({ reveal: true });
}

/** 原文里的录音太长，只写有多大。 */
const brief = (value) => JSON.stringify(value, (key, x) => {
  if (key === 'packets_base64' && x) return `${x.length} 包`;
  return key === 'data_base64' && x ? `约 ${Math.ceil((x.length * 3) / 4096)} KB` : x;
}, 2);

Object.assign(on, {
  step(key) { ui.step = key; app.render(); },
  rec(id) { return select(+id, 'fixed'); },
  filter(key) { ui.filter = key; app.render(); },
  async older() { await older(); app.render(); },
  hear(which, b) { const { id } = chosen(); return play(() => api.sound(id, which), b); },
  speak(_, b) { const { say } = ui.trial; return play(() => api.speak(say, patch()), b); },
  write() { return startWriting(ui.trial?.text ?? fromRecord(chosen()).text); },
  rule() { const v = ui.trial ?? fromRecord(chosen()); app.go(`rule/${v.matched[0]}`, v.text); },
  async raw() {
    if (ui.raw) ui.raw = null;
    else {
      const { id } = chosen(), [request, d] = await Promise.all([api.original(id), detail(id)]);
      ui.raw = [['HomePod 发来的', brief(request)], ['Apple 的结果', brief(d.siri)], ['我们的决定', brief(d.plan)]];
    }
    app.render();
    if (ui.raw) $('.raw', main).scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  },
});
