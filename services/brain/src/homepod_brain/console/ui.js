// 各页共用的零件：点阵大字、常用的几种行、轻重怎么分、播放声音。
import { createField } from './field.js';
import { does, ttsProblem, voiceSample } from './store.js';

export const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
export const esc = (t) => String(t ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);
export const main = $('main'), host = $('.field');

/** 换页和重画由 app.js 填上；按钮上的 data-名字 对应 on 里的同名动作，enter 里是输入框按回车时的动作。 */
export const app = { page: 'log', render() {}, go() {}, fail() {} };
export const on = {}, enter = {};

export const seg = (key, list, chosen) => `<span class="opts">${list.map(([value, name, off]) => `<button data-${key}="${esc(value)}" aria-pressed="${value === chosen}"${off ? ` disabled title="${esc(off)}"` : ''}>${esc(name)}</button>`).join('')}</span>`;
export const row = (name, body) => `<div><span>${esc(name)}</span>${body}</div>`;
/** 交给 Apple 时，它说完 HomePod 接不接着听。 */
export const listening = (key, on) => seg(key, [['1', '接着听'], ['', '不听']], on ? '1' : '');
export const said = (...list) => `<span class="opts">${list.map((t) => `<span class="is">${esc(t)}</span>`).join('')}</span>`;

/** 英文名字放进中文句子里，两侧要空开。 */
export const spaced = (name) => name.replace(/^(?=[\x21-\x7e])/, ' ').replace(/(?<=[\x21-\x7e])$/, ' ');

export const fmt = (ms) => (ms >= 995 ? `${(ms / 1000).toFixed(1)} 秒` : ms < 1 ? '不到 1 毫秒' : `${Math.round(ms)} 毫秒`);
const sameDay = (a, b) => new Date(a).toDateString() === new Date(b).toDateString();
export const isToday = (ms) => sameDay(ms, Date.now());
export const clock = (ms) => new Date(ms).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
export function date(ms) {
  const d = new Date(ms);
  return isToday(ms) ? '今天' : sameDay(ms, Date.now() - 864e5) ? '昨天' : `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
}
export const when = (ms) => (isToday(ms) ? clock(ms) : `${date(ms)} ${clock(ms)}`);

// ———— 点阵大字 ————
export const field = createField(host, {
  onPick(b, w) {
    if (w.off) return;
    if (w.hold) w.hold(b, w); else b.onclick = () => w.pick?.(w);
  },
});
/** 盖在点阵上的东西，换页时要清掉。 */
export const extra = (...nodes) => { $$('.range,.mark,.edge', host).forEach((n) => n.remove()); host.append(...nodes); };

/** 把一句话按起作用的字切开：起作用的是 1，其余是 0；什么都没命中时整句不轻不重。 */
export function pieces(text, { decided_by: by, matched, highlights }) {
  // 没有执行的，只有拦下它的字起了作用；对上了的，只算生效的那一条
  const works = ({ kind, id }) => (by !== 'rule' ? kind === 'blocker' : kind === 'rule' ? matched.includes(id) : kind !== 'blocker' && !highlights.some((h) => h.kind === 'rule' && matched.includes(h.id)));
  const marks = highlights.filter(works);
  if (!marks.length) return [{ t: text, w: 0.42 }];
  const out = [], noted = new Set();
  let last;
  [...text].forEach((c, i) => {
    const mark = marks.find((h) => i >= h.start && i < h.end);
    if (i && mark === last) { out.at(-1).t += c; return; }
    last = mark;
    const note = mark && ({ blocker: `${mark.name}，不动设备`, action: does(mark.id) }[mark.kind] ?? mark.name);
    out.push({ t: c, w: mark ? 1 : 0, note: note && !noted.has(note) ? note : undefined });
    noted.add(note);
  });
  return out;
}

// ———— 声音 ————
export function voicePickers(key, voice) {
  const pick = (lang, label) => {
    const selected = voice.voices[lang];
    const options = new Map(Object.entries(voice.choices).map(([value, name]) =>
      [lang === 'en' && key === 'google' ? value.replace(/^cmn-CN-/, 'en-US-') : value, name]));
    if (!options.has(selected)) options.set(selected, selected);
    const items = [...options].map(([value, name]) => `<option value="${esc(value)}"${selected === value ? ' selected' : ''}>${esc(name)}</option>`);
    return row(label, `<span class="opts"><select aria-label="${label}" data-cfg-path="tts.backends.${key}.voices.${lang}">${items.join('')}</select></span>`);
  };
  return pick('zh', '中文声音') + pick('en', '英文声音');
}

export function previewButtons(key, english = false) {
  const reason = ttsProblem(key);
  const button = (lang, label) => `<button data-preview-voice="${esc(key)}" data-lang="${lang}"${reason ? ' disabled' : ''}>${label}</button>`;
  return `<span class="opts">${button('zh', '试听中文')}${english ? button('en', '试听英文') : ''}${reason ? `<small>${esc(reason)}</small>` : ''}</span>`;
}
on.previewVoice = async (key, button) => {
  button.disabled = true;
  const label = button.textContent;
  button.textContent = '正在合成…';
  try { await play(() => voiceSample(key, button.dataset.lang), button); }
  finally { button.textContent = label; button.disabled = !!ttsProblem(key); }
};
let playing = null;
/** load 去取声音；取的时候和播放的时候，按钮都是按下的样子。 */
export async function play(load, button) {
  const done = () => button?.classList.remove('on');
  button?.classList.add('on');
  playing?.pause();
  try {
    const url = URL.createObjectURL(await load()), a = new Audio(url);
    a.onpause = a.onended = () => { a.onpause = a.onended = null; URL.revokeObjectURL(url); if (playing === a) playing = null; done(); };
    playing?.pause(); playing = a;
    await a.play().catch(() => a.onpause?.());
  } catch (e) { done(); throw e; }
}
/** 录音的起伏，256 个 0 到 1 的值。录音是没有压缩的 16 位采样，前面 44 字节是文件头。 */
export async function loudness(wav) {
  const pcm = new Int16Array((await wav.arrayBuffer()).slice(44)), step = pcm.length / 256, raw = [];
  for (let i = 0; i < 256; i++) {
    let sum = 0, n = 0;
    for (let k = Math.floor(i * step); k < (i + 1) * step; k += 4) { sum += pcm[k] ** 2; n++; }
    raw.push(Math.sqrt(sum / Math.max(1, n)));
  }
  const smooth = raw.map((_, i) => {
    let s = 0, w = 0;
    for (let k = -4; k <= 4; k++) { const g = 5 - Math.abs(k); s += (raw[i + k] ?? 0) * g; w += g; }
    return s / w;
  });
  const top = Math.max(...smooth);
  return top > 0 ? smooth.map((v) => (v / top) ** 0.7) : null;
}
