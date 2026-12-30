// 把服务给的记录和“试一句”的结果，变成记录页要显示的样子。
import { WHO, actionNote, asked, did, named, now, sourceName } from './store.js';
import { fmt, pieces, spaced } from './ui.js';

const HEARD = { timeout: '超时', failed: '识别失败', no_speech: '没有人说话', low_confidence: '没有听清', unavailable: '没有可用的识别' };
const JUDGED = { timeout: '超时', failed: '没有回应' };
const PROBLEM = {
  asr_timeout: '识别超时', asr_failed: '识别失败', asr_low_confidence: '没有听清', asr_unavailable: '没有可用的识别',
  jev_timeout: 'JEV 超时', jev_failed: 'JEV 没有回应', home_assistant_not_configured: '没有配置 Home Assistant', action_failed: '设备没有执行成功',
  assistant_not_configured: '助手用不了，交给了 Apple', assistant_failed: '助手没有答完', interrupted: '说到一半，被同一台设备的下一句打断', tts_unavailable: '合成失败', tts_cut: '话没有说完，合成中途断了', internal_error: '服务内部出错', sent_again: '同一段录音又送来一次，设备没有再动',
};
const problems = (list) => list.filter((x) => x !== 'asr_no_speech').map((x) => PROBLEM[x] ?? x).join('，');

/** 两边听到的不一样时，只标出不同的那一段。 */
function heardWords(text, other) {
  const a = [...text], b = [...(other ?? '')], plain = (s) => s.replace(/[\p{P}\s]/gu, '').toLowerCase();
  if (!other || plain(text) === plain(other)) return [{ t: text, w: 1 }];
  const most = Math.min(a.length, b.length);
  let l = 0, r = 0;
  while (l < most && a[l] === b[l]) l++;
  while (r < most - l && a.at(-1 - r) === b.at(-1 - r)) r++;
  const mine = a.slice(l, a.length - r).join(''), theirs = b.slice(l, b.length - r).join('');
  if (!mine) return [{ t: text, w: 1, note: `Apple 听成“${other}”` }];
  return [
    { t: a.slice(0, l).join(''), w: 0.3 },
    { t: mine, w: 1, note: theirs ? `Apple 听成“${theirs}”` : 'Apple 没有听到' },
    { t: a.slice(a.length - r).join(''), w: 0.3 },
  ].filter((x) => x.t);
}

/** 大字一次只放一种内容：每一步对应一组字和它们的轻重。 */
function words(v, d) {
  const who = ['家里', 'Apple', '助手', v.who];
  const chances = d.jev?.probabilities ?? {}, silence = [{ t: v.silence, w: 0 }];
  return {
    hear: [v.text ? heardWords(v.text, v.siriHeard) : silence],
    apple: [[{ t: v.apple.reply ?? v.apple.none, w: v.apple.used && v.apple.reply ? 1 : 0, note: v.apple.reply && !v.apple.used ? '没有用它的回复' : undefined }]],
    fixed: [v.text ? pieces(v.text, d) : silence],
    jev: [Object.entries(now.config.jev.options).map(([id, o]) => ({ t: o.name, w: chances[id] ?? 0, note: id in chances ? `${Math.round(chances[id] * 100)}%` : undefined })), { gap: 0.5, max: 112 }],
    who: [[...new Set(who)].map((t) => ({ t, w: t === v.who ? 1 : 0 })), { gap: 0.5, max: 120 }],
    voice: [[...new Set([v.voice, 'Apple 原声'])].map((t) => ({ t, w: t === v.voice ? 1 : 0 })), { gap: 0.5, max: 140 }],
  };
}

function fixedColumn(d) {
  if (d.decided_by === 'rule') return [d.matched.map(named).join('、'), '即刻'];
  return d.device_note ? ['不动设备', d.device_note.replace(/^提到了设备，但/, '')] : ['没有对上', '即刻'];
}
function jevColumn(d, ms) {
  const { jev } = d;
  if (!jev) return [d.decided_by === 'default' ? (now.options.jev.unavailable ? '没有配置' : '没有判断') : '不用判断', ''];
  if (!jev.choice) return [JUDGED[jev.status] ?? '没有结果', fmt(ms)];
  // 合计以前的记录没有 share，那时比的就是这一项
  return [now.config.jev.options[jev.choice]?.name ?? jev.choice, `${Math.round((jev.share ?? jev.probabilities[jev.choice]) * 100)}%，${fmt(ms)}`];
}

export function fromRecord({ id, outcome, plan }) {
  const d = plan.debug, t = d.times, step = (...names) => d.steps.find((x) => names.includes(x.name));
  const homepod = plan.mode === 'homepod_control';
  const own = plan.apple_reply === 'discard', stop = d.tts_backend === 'blank', made = d.tts_backend !== null && !stop, waiting = plan.apple_reply === 'replace_voice' && !made;
  const start = Math.min(...[t.speech_end, d.steps[0]?.at].filter(Boolean));
  const span = (x) => (x ? [x.at - start, x.ms] : null), act = step('actions', 'assistant'), spoken = step('siri_tts') ?? step('tts');
  // 同时发送时，Apple 在话说完之前就开始听了；时间线从说完算起
  const sent = Math.max(t.apple_sent ?? 0, start), apple = t.apple_sent && t.apple_replied ? [sent - start, Math.max(0, t.apple_replied - sent)] : null;
  const spans = { hear: span(step('asr')), apple: own ? null : apple, jev: span(step('jev')), who: span(act), voice: made && spoken?.ms > 20 ? span(spoken) : null };
  const ends = Object.values(spans).filter(Boolean).map(([from, ms]) => from + ms);
  const v = {
    id, at: Math.floor(id / 1000), spans, total: Math.max(1, t.playback_start ? t.playback_start - start : 0, ...ends),
    text: d.text_source === 'siri' ? d.siri_transcript : d.own_text, silence: HEARD[d.asr_status] ?? '没有文字',
    siriHeard: d.text_source === 'siri' ? null : d.siri_transcript, apple: { reply: d.siri_reply_text, none: '没有收到', used: !own },
    who: homepod ? 'HomePod 本机' : stop ? '叫停' : plan.actions.length ? '家里' : d.connector ? named(d.connector) : own ? asked(d.category) : 'Apple',
    voice: homepod ? '本机提示音' : stop ? '安静' : d.tts_backend === 'chime' ? '短提示音' : d.tts_backend === 'silence' ? '没有语音' : made ? sourceName('tts', d.tts_backend) : own && plan.degraded.includes('tts_unavailable') ? '没有声音' : 'Apple 原声',
    reply: plan.text ?? d.siri_reply_text ?? '交给 Apple 回答', byRule: d.decided_by === 'rule', matched: d.matched, trouble: problems(plan.degraded),
  };
  v.writable = !!v.text && !v.byRule;
  v.short = outcome === 'failed' ? '没做好' : homepod ? v.who : plan.actions.length ? '自己' : v.who;
  const opened = d.voice_timing
    ? `说完后 ${fmt(d.voice_timing.ready_ms)}生成首段人声`
    : t.playback_start && t.speech_end
      ? `说完后 ${fmt(t.playback_start - t.speech_end)}开始发送音频`
      : `处理用了${spaced(fmt(step('total')?.ms ?? v.total)).trimEnd()}`;
  const changed = made ? `换成${spaced(v.voice)}的声音` : waiting ? '等它到了再换声音' : '没有换声音';
  v.about = `${own ? (made ? `${spaced(v.voice).trimStart()}的声音` : v.voice) : `Apple 的回复，${changed}`}，${opened}。`;
  if (d.tts_backend === 'chime') v.about = `短提示音，${opened}。`;
  if (homepod) v.about = '由 HomePod 本机执行，结果未回传。';
  if (stop) v.about = '停下了，不再接着听。';
  const done = plan.actions.map((a) => did(a) + actionNote(a)).join('，');
  v.columns = {
    hear: [d.text_source === 'provided' ? '直接给的文字' : d.asr_backend ? sourceName('asr', d.asr_backend) : '没有识别', HEARD[d.asr_status] ?? (spans.hear ? fmt(spans.hear[1]) : '')],
    apple: [d.siri_reply_text ?? '没有收到', !d.siri_reply_text ? '' : own ? '没有用' : apple ? `用了，${fmt(apple[1])}` : '用了'],
    fixed: v.text ? fixedColumn(d) : ['没有文字', ''],
    jev: jevColumn(d, spans.jev?.[1] ?? 0),
    who: [v.who, done || (d.connector ? fmt(act.ms) : d.jev?.status === 'unsure' ? '把握不足' : d.category === 'pass_to_siri' ? '放行' : '')],
    voice: [v.voice, homepod ? '由本机播放' : made ? (spans.voice ? fmt(spans.voice[1]) : '提前备好') : waiting ? '等它的回复' : v.voice === '没有声音' ? '合成失败' : '没有换'],
  };
  v.words = words(v, d);
  if (outcome === 'working') { // 听清了，回复还没有：只有听到的话是真的
    Object.assign(v, { reply: '还在处理', short: '处理中', about: '', trouble: '', writable: false });
    for (const key of ['fixed', 'jev', 'who', 'voice']) v.columns[key] = ['', ''];
    for (const key of ['jev', 'who', 'voice']) v.words[key] = [[{ t: '还在处理', w: 0 }]];
  }
  return v;
}

/** 试一句只判断：没有录音，不动设备，也不去问回答的服务。 */
export function fromTrial(t) {
  const home = t.commands.length > 0, [first] = t.handled_by, jev = t.steps.find((x) => x.name === 'jev');
  const who = first === 'homepod' ? 'HomePod 本机' : home ? '家里' : first === 'siri' ? 'Apple' : asked(t.category, now.draft);
  const reply = home ? [...new Set(t.commands.map((c) => c.reply_text))].join('') : `交给 ${who} 回答`;
  const v = {
    trial: true, text: t.text, siriHeard: null, silence: '', apple: { reply: null, none: '没有发送', used: false }, who, voice: '没有合成', reply, say: home && first !== 'homepod' ? reply : null,
    byRule: t.decided_by === 'rule', matched: t.matched, writable: t.decided_by !== 'rule', short: home ? '自己' : who, about: '只试判断，没有动设备。', trouble: problems(t.degraded),
    total: Math.max(1, jev?.ms ?? 0), spans: { jev: jev ? [0, jev.ms] : null },
    columns: {
      hear: ['直接打的字', ''], apple: ['没有发送', '只是试一句'], fixed: fixedColumn(t), jev: jevColumn(t, jev?.ms ?? 0),
      who: [who, home ? t.commands.map(did).join('；') : t.jev?.status === 'unsure' ? '把握不足' : WHO[t.category] === who ? '放行' : ''], voice: ['没有合成', ''],
    },
  };
  v.words = words(v, t);
  return v;
}
