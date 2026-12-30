// 流程：每一步的选项就是大字，点哪个，哪个变重。右边是最近的话会怎样变。
import * as api from './api.js';
import { STEPS, WHO, helps, judge, now, outcome, patch, recent, rules, setVoiceSource, share, sourceName, ttsProblem, voiceSample } from './store.js';
import { $, app, enter, esc, extra, field, listening, main, on, play, previewButtons, row, said, seg, spaced, voicePickers, when } from './ui.js';

const ui = { step: 'hear', type: 'simple_question', last: null, seq: 0, effect: '' };
const SEND = { simultaneous: '同时发送', after_decision: '判断后再发', never: '从不' };
const WHERE = { 'wechat-offline': '在家里运行，语音不出门', doubao: '语音发给字节' };
const RATES = [['-15%', '慢一点'], ['+0%', '正常'], ['+15%', '快一点']];
const names = (order, kind) => order.map((id) => sourceName(kind, id));
const maker = (d) => d.tts.backends[d.tts.order[0]];
const voices = (d) => Object.entries(maker(d)?.choices ?? {}).map(([id, name]) => [id, ...name.split('，')]);
const voiceNow = (d) => voices(d).find(([id]) => id === maker(d).voices.zh)?.[1];
const swaps = (d) => d.reply.modes.pass_to_siri === 'rewrite_text_own_tts';
const answerers = Object.entries(WHO);

function column(key) {
  const d = now.draft, { jev } = now.options;
  switch (key) {
    case 'hear': return d.asr.order.length ? [sourceName('asr', d.asr.order[0]), d.asr.order[1] ? `备用${spaced(sourceName('asr', d.asr.order[1]))}`.trimEnd() : '没有备用'] : ['没有选', '都交给 Apple'];
    case 'apple': return [SEND[d.apple.send], '一开始就发'];
    case 'fixed': {
      const devices = Object.values(d.devices).filter((x) => x.enabled), others = rules(d).map(([, r]) => r).filter((r) => r.enabled);
      return [`${devices.length + others.length} 条`, `${devices.length + others.filter((r) => r.category !== 'pass_to_siri').length} 条自己处理`];
    }
    case 'jev': return jev.unavailable ? ['没有配置', jev.unavailable] : [`把握 ${percent()}%`, `不足时用 ${WHO[d.jev.unsure]}`];
    case 'who': {
      const options = Object.values(d.jev.options), own = options.filter((o) => o.then !== 'pass_to_siri').length;
      return [`${own} 类自己回答`, `${options.length - own} 类用 Apple`];
    }
    default: {
      const [first] = d.tts.order;
      return first ? [voiceNow(d) ?? sourceName('tts', first), swaps(d) ? '也替 Apple 说' : '只说自己的'] : ['没有选', '没有声音'];
    }
  }
}
const percent = () => Math.round(now.draft.jev.min_probability * 100);
const pickFrom = (list, chosen, set) => list.map(([id, name, note, off]) => ({ t: name, id, w: id === chosen ? 1 : 0, note, off, pick: () => { set(id); app.render(); } }));
const fromSources = (kind) => now.options[kind].map((x) => [x.value, x.name, x.unavailable ?? (x.missing_token ? `没有设置 ${x.missing_token}` : undefined), !!x.unavailable]);

function voiceOrder(d) {
  const [primary, ...rest] = d.tts.order;
  if (!primary) return '';
  const controls = rest.map((key, i) => {
    const name = sourceName('tts', key), reason = ttsProblem(key);
    return `<span class="opts"><span class="is">${i + 1}. ${esc(name)}</span>${reason ? `<small>${esc(reason)}</small>` : ''}
      ${i ? `<button data-voice-up="${esc(key)}" aria-label="上移 ${esc(name)}">上移</button>` : ''}
      <button data-voice-drop="${esc(key)}" aria-label="移除 ${esc(name)}">移除</button></span>`;
  });
  const more = now.options.tts.filter(x => !d.tts.order.includes(x.value) && !ttsProblem(x.value));
  return row('备用顺序', controls.length ? `<div>${controls.join('')}</div>` : said('不切换'))
    + (more.length ? row('添加备用', seg('voice-more', more.map(x => [x.value, x.name]), '')) : '');
}

const PAGES = {
  hear() {
    const d = now.draft, [first, second] = d.asr.order, others = now.options.asr.filter((x) => x.value !== first);
    // 换来源时不自动带上备用：从云端换到离线，语音就不该再出门，要备用得自己选
    const words = pickFrom(fromSources('asr').map(([id, name, note, off]) => [id, name, note ?? WHERE[id], off]), first, (id) => { d.asr.order = [id]; });
    return [words, { gap: 0.55, max: 132 },
      row('没有结果时', seg('backup', [...others.map((x) => [x.value, `换成${spaced(x.name)}`.trimEnd(), x.unavailable]), ['', '不换']], second ?? ''))
      + row('都没有结果时', said(d.asr.on_failure === 'use_siri_text' ? '用 Apple 听到的文字' : '用 Apple 的回复'))];
  },
  apple() {
    const list = now.options.apple_send;
    return [pickFrom(list.map((x) => [x.value, SEND[x.value], x.unavailable ? '暂不可用' : '最快', !!x.unavailable]), now.draft.apple.send, (id) => { now.draft.apple.send = id; }), { gap: 0.55, max: 120 },
      row('自己处理时', said('不用它的回复')) + row('用它的回复时', seg('swap', [['1', '换声音，文字不变'], ['', '保留原声']], swaps(now.draft) ? '1' : ''))
      + list.filter((x) => x.unavailable).map((x) => row(SEND[x.value], `<p>${esc(x.unavailable)}</p>`)).join('')];
  },
  fixed() {
    const d = now.draft, open = (id) => () => app.go(`rule/${id}`);
    const word = (id, x, w) => ({ t: x.name, id, w: x.enabled ? w : 0, note: x.enabled ? undefined : '停用', pick: open(id) });
    return [[...Object.entries(d.devices).map(([id, x]) => word(id, x, 1)), ...rules(d).map(([id, r]) => word(id, r, r.category === 'pass_to_siri' ? 0.34 : 1))], { gap: 0.5, max: 100 },
      row('只听懂一部分', said('不动设备')) + row('从不动设备', said(...Object.keys(d.classifier.blockers)))
      + row('都没有对上', said(now.options.jev.unavailable ? '用 Apple 的回复' : '问 JEV'))];
  },
  jev() {
    const d = now.draft, off = now.options.jev.unavailable;
    return [[{ t: `${percent()}%`, w: off ? 0 : 1 }], { max: 190, split: d.jev.min_probability },
      (off ? row('现在', `<p>${esc(off)}，这一步会跳过</p>`) : '') + row('把握不足时', seg('unsure', answerers, d.jev.unsure)) + row(`超过 ${d.jev.timeout_s} 秒时`, said(WHO[d.jev.unsure]))];
  },
  who() {
    const d = now.draft, options = d.jev.options, chain = (id) => (id === 'pass_to_siri' ? undefined : helps(d) ? '助手' : '助手用不了，交给 Apple');
    return [pickFrom(answerers.map(([id, name]) => [id, name, chain(id)]), options[ui.type].then, (id) => { options[ui.type].then = id; }), { gap: 0.55, max: 124 },
      Object.entries(options).map(([id, o]) => `<button class="row" data-type="${id}" aria-pressed="${id === ui.type}"><span>${esc(o.name)}</span>${WHO[o.then]}</button>`).join('')
      + row(options[ui.type].then === 'pass_to_siri' ? 'Apple 说完' : '助手说完', listening('keep', options[ui.type].listen_after))];
  },
  voice() {
    const d = now.draft, it = maker(d), { edge } = d.tts.backends;
    const first = d.tts.order[0], cloud = ['google', 'openai'].includes(first);
    const sources = now.options.tts.map(x => [x.value, x.name, ttsProblem(x.value), !!ttsProblem(x.value)]);
    const list = voices(d);
    // 多达 30 种音色时，完整清单放在选择框，避免手机上挤成小字。
    const words = cloud && list.length > 12
      ? [{ t: voiceNow(d) ?? it.voices.zh, w: 1 }]
      : list.length ? pickFrom(list, it.voices.zh, (id) => { it.voices.zh = id; if (!cloud) sample(); })
        : pickFrom(sources, first, setVoiceSource);
    const rates = RATES.some(([id]) => id === edge.rate) ? RATES : [...RATES, [edge.rate, edge.rate]];
    return [words, { gap: 0.55, max: 118 },
      row('用谁合成', seg('maker', sources, first))
      + sources.filter(([id, , reason]) => ['openai', 'google'].includes(id) && reason && id !== first)
        .map(([, name, reason]) => row(name, `<p>${esc(reason)}</p>`)).join('')
      + (cloud ? voicePickers(first, it) : '')
      + (first ? row('试听', previewButtons(first, cloud)) : '')
      + voiceOrder(d)
      + (it === edge ? row('语速', seg('rate', rates, edge.rate)) : '') + (it?.voice_url ? row('加声音', adding(d)) : '')
      + row('Apple 的回复', seg('swap', [['1', '也换成这个声音'], ['', '保留原声']], swaps(d) ? '1' : '')) + row('设备的回复', said('提示音或指定的话'))];
  },
};
/** 自己加的声音选中以后可以去掉，去掉就换回配置文件里的那个。 */
const adding = (d) => {
  const id = maker(d).voices.zh, own = voiceNow(d) && !(id in now.defaults.tts.backends[d.tts.order[0]].choices);
  return `<span class="opts"><input data-enter="voice" maxlength="200" placeholder="粘贴声音编号" aria-label="粘贴声音编号">${own ? `<button data-forget="${esc(id)}">去掉${esc(spaced(voiceNow(d)))}</button>` : ''}</span>`;
};
main.addEventListener('change', ({ target }) => {
  if (app.page !== 'flow') return;
  const match = /^tts\.backends\.(google|openai)\.voices\.(zh|en)$/.exec(target.dataset.cfgPath ?? '');
  if (!match || match[1] !== now.draft.tts.order[0]) return;
  maker(now.draft).voices[match[2]] = target.value;
  app.render();
});
/** 云端服务只在明确点击试听后合成固定测试句。 */
function sample() {
  play(() => voiceSample(now.draft.tts.order[0], 'zh')).catch(app.fail);
}

/** 设置改了以后，最近的话里哪些会换一种处理。 */
async function showEffect() {
  const seq = ++ui.seq, list = recent(), texts = list.map((r) => r.text), box = () => $('.effect', main);
  if (box()) box().innerHTML = ui.effect;
  let html;
  try {
    const [before, after] = await Promise.all([judge(texts), judge(texts, patch())]);
    const lines = list.map((r, i) => [r, outcome(before[i], r.chances, now.config), outcome(after[i], r.chances, now.draft)]).filter(([, a, b]) => a !== b);
    html = lines.map(([r, a, b]) => `<div class="line"><time>${when(r.at)}</time><span>${esc(r.text)}</span><em>${esc(a)}，改为 <b>${esc(b)}</b></em></div>`).join('')
      || `<p class="empty">${list.length ? `${list.length} 句的处理都不变` : '还没有人说话'}</p>`;
  } catch (e) { html = `<p class="empty">${esc(e.message)}</p>`; }
  if (seq !== ui.seq) return;
  ui.effect = html;
  if (box()) box().innerHTML = html;
}

/** 门槛：横向就是把握，问过 JEV 的话停在各自的位置，拖动时看得见谁会落到另一边。 */
function threshold() {
  const input = Object.assign(document.createElement('input'), { type: 'range', min: 0, max: 100, value: percent(), className: 'range', ariaLabel: '把握门槛' });
  const edge = Object.assign(document.createElement('div'), { className: 'edge' });
  const tops = recent().filter((r) => r.chances).slice(0, 7).map((r) => [r.text, Math.round(share(r.chances, now.draft.jev.options).total * 100)]).sort((a, b) => a[1] - b[1]);
  const marks = tops.map(([text, chance], i) => {
    const mark = Object.assign(document.createElement('div'), { className: 'mark', innerHTML: `<span>${esc(text)}</span><i>${chance}%</i>` });
    mark.style.cssText = `left:${chance}%;top:${14 + (i * 72) / Math.max(1, tops.length - 1)}%`;
    return [mark, chance];
  });
  const paint = () => { edge.style.left = `${percent()}%`; marks.forEach(([mark, chance]) => mark.classList.toggle('low', chance < percent())); };
  input.oninput = () => {
    now.draft.jev.min_probability = Math.max(30, Math.min(95, +input.value)) / 100;
    paint();
    const { min_probability: split } = now.draft.jev;
    field.show([{ t: `${percent()}%`, w: 1 }], { max: 190, split, live: true }); field.split(split);
    if (!now.options.jev.unavailable) $('[data-flow=jev] b', main).textContent = column('jev')[0];
    showEffect(); app.changed();
  };
  paint();
  return [edge, ...marks.map(([mark]) => mark), input];
}

export function draw(opt, step) {
  if (step in STEPS) ui.step = step;
  if (!(ui.type in now.draft.jev.options)) [ui.type] = Object.keys(now.draft.jev.options);
  const [words, how, rowsHtml] = PAGES[ui.step]();
  field.show(words, { ...how, live: ui.step === 'jev' && ui.last === 'jev' });
  ui.last = ui.step;
  extra(...(ui.step === 'jev' ? threshold() : []));
  main.innerHTML = `<div class="cols">${Object.keys(STEPS).map((key) => { const [a, b] = column(key); return `<button class="col" data-flow="${key}" aria-pressed="${key === ui.step}"><span>${STEPS[key]}</span><b title="${esc(a)}">${esc(a)}</b><em title="${esc(b)}">${esc(b)}</em></button>`; }).join('')}</div>
  <div class="two"><div class="rows">${rowsHtml}</div><div class="list"><h2>最近的话会怎样变</h2><div class="scroll effect"></div></div></div>`;
  showEffect();
}
export function leave() { ui.last = null; }

const setting = (change) => (value) => { change(value); app.render(); };
Object.assign(on, {
  flow(step) { ui.step = step; history.replaceState(null, '', `#flow/${step}`); app.render(); },
  type: setting((id) => { ui.type = id; }),
  keep: setting((yes) => { now.draft.jev.options[ui.type].listen_after = !!yes; }),
  backup: setting((id) => { const [first] = now.draft.asr.order; now.draft.asr.order = [first, id].filter(Boolean); }),
  swap: setting((yes) => { now.draft.reply.modes.pass_to_siri = yes ? 'rewrite_text_own_tts' : 'passthrough'; }),
  unsure: setting((id) => { now.draft.jev.unsure = id; }),
  maker: setting(setVoiceSource),
  voiceMore: setting((id) => setVoiceSource(id, true)),
  voiceDrop: setting((id) => {
    const { order } = now.draft.tts, i = order.indexOf(id);
    if (i > 0) order.splice(i, 1);
  }),
  voiceUp: setting((id) => {
    const { order } = now.draft.tts, i = order.indexOf(id);
    if (i > 1) [order[i - 1], order[i]] = [order[i], order[i - 1]];
  }),
  forget: setting((id) => {
    const it = maker(now.draft);
    delete it.choices[id];
    if (it.voices.zh === id) it.voices.zh = now.defaults.tts.backends[now.draft.tts.order[0]].voices.zh;
  }),
  rate(id) { now.draft.tts.backends.edge.rate = id; app.render(); sample(); },
});
/** 编号可以单独贴，也可以贴整个网页地址。 */
enter.voice = async (text) => {
  const id = text.match(/[0-9a-f]{32}/)?.[0] ?? text, it = maker(now.draft);
  it.choices[id] = await api.voiceName(now.draft.tts.order[0], id);
  it.voices.zh = id;
  app.render();
  sample();
};
