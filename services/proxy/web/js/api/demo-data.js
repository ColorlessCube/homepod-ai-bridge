// 演示数据：全部虚构，字段与真实服务一致。用固定种子生成，同一会话每次读到的内容相同。

export const DEMO_TOKEN = 'homepod-demo';

export const demoPolicy = {
  version: 1,
  default: { action: 'passthrough' },
  rules: [
    { name: 'siri-ace', description: 'Siri 语音主通道', host: '^guzzoni(?:\\.apple\\.com|-apple-com\\.v\\.aaplimg\\.com)$', action: 'intercept', tls: 'boringfail', protocol: 'ace' },
    { name: 'siri-search', description: 'Siri 搜索建议', host: '^api(?:-[a-z0-9]+)?\\.smoot\\.apple\\.com$', action: 'intercept', tls: 'mitmproxy', protocol: 'http' },
    { name: 'software-update', description: '停在当前系统版本', host: '^(?:mesu|gdmf|updates(?:-http)?)\\.apple\\.com$', action: 'block' },
    { name: 'push', description: '推送通知', host: '^\\d+-courier\\.push\\.apple\\.com$', action: 'passthrough' },
    { name: 'apple-music', description: '音乐播放与曲库', host: '(?:^|\\.)(?:itunes\\.apple|mzstatic)\\.com$', action: 'passthrough' },
    { name: 'telemetry', description: '诊断与用量上报', host: '^(?:xp|metrics|securemetrics)\\.apple\\.com$', action: 'block' },
    { name: 'icloud-home', description: '家庭与 iCloud', host: '\\.icloud\\.com$', action: 'passthrough' },
  ],
};

const rng = (seed) => () => {
  seed |= 0; seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
};

export function fakeB64(size, seed) {
  const r = rng(seed);
  const bytes = new Uint8Array(size);
  for (let i = 0; i < size; i++) bytes[i] = r() * 256;
  let s = '';
  for (let i = 0; i < size; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

const uuid = (r) => 'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g, () => ((r() * 16) | 0).toString(16));

class Script {
  constructor({ seed, start, host = 'guzzoni.apple.com', client }) {
    this.r = rng(seed); this.seed = seed; this.t = start;
    this.meta = { id: uuid(this.r), host, path: '/ace', client, started_at: start };
    this.events = []; this.ping = 0;
  }
  push(direction, type, extra, gap) {
    this.t += gap ?? 0.02 + this.r() * 0.09;
    this.events.push({ seq: this.events.length + 1, ts: +this.t.toFixed(3), direction, type, ...extra });
    return this;
  }
  obj(direction, $class, fields = {}, gap) {
    const plist = { $class, aceId: uuid(this.r), ...fields };
    const size = 90 + JSON.stringify(plist).length * 0.7 + sizeOfLazy(plist) | 0;
    return this.push(direction, 2, { size, plist }, gap);
  }
  beat(gap) {
    this.ping++;
    this.push('request', 3, { value: this.ping }, gap);
    return this.push('response', 4, { value: this.ping }, 0.06);
  }
  raw(direction, size, gap) {
    return this.push(direction, 7, { size, payload_b64: lazy(size, this.seed * 1000 + this.events.length) }, gap);
  }
  wait(s) { this.t += s; return this; }
}

// 二进制内容到读取事件时才真正生成
const lazy = (size, seed) => ({ __lazy: [size, seed] });
const sizeOfLazy = (v) => (v && typeof v === 'object' ? (v.__lazy ? v.__lazy[0] : Object.values(v).reduce((a, x) => a + sizeOfLazy(x), 0)) : 0);
export function materialise(v) {
  if (Array.isArray(v)) return v.map(materialise);
  if (v && typeof v === 'object') {
    if (v.__lazy) return fakeB64(...v.__lazy);
    return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, materialise(x)]));
  }
  return v;
}

const iso = (t) => ({ $datetime: new Date(t * 1000).toISOString().replace(/\.\d+Z$/, '+00:00') });

function open(s) {
  return s
    .obj('request', 'LoadAssistant', {
      language: 'zh-CN', region: 'CN', assistantId: `demo-assistant-${s.seed}`, speechId: `demo-speech-${s.seed}`,
      connectionType: 'WiFi',
      sessionValidationData: { $base64: lazy(148, s.seed) }, syncedAt: iso(s.t),
    }, 0.01)
    .obj('response', 'AssistantLoaded', { version: '20J5', requestSync: false, supportsStreamingTTS: true, dataAnchor: { $uid: 7 } }, 0.12);
}

// 一次语音请求：上行音频、识别结果、下行音频。音频只是二进制，演示数据里也不含任何说话内容
function ask(s, { partial = 0, packets = 18, chunks = 12, chunk = 960 }) {
  const requestId = uuid(s.r);
  s.obj('request', 'StartSpeechRequest', {
    requestId, codec: 'OPUS_Mono_16000Hz', audioSource: 'BuiltInMicrophoneArray', handsFree: true,
    noiseReduction: { enabled: true, beam: 3, snrDb: +(14 + s.r() * 9).toFixed(1) }, startedAt: iso(s.t),
  }, 0.4);
  const cut = partial ? Math.floor(packets / (partial + 1)) : packets;
  for (let i = 0, p = 0; i < packets; i++) {
    s.raw('request', 180 + (s.r() * 260 | 0), 0.06);
    if (i && i % cut === 0 && p < partial) { p++; s.obj('response', 'ResultCandidate', { requestId, final: false, confidence: +(0.5 + s.r() * 0.3).toFixed(2) }); }
  }
  s.obj('request', 'FinishSpeech', { requestId, packetCount: packets, endpointer: 'server' });
  s.obj('response', 'ResultCandidate', { requestId, final: true, confidence: +(0.93 + s.r() * 0.06).toFixed(2) }, 0.22);
  s.obj('response', 'PreSynthesizeTTS', { requestId, voice: { language: 'zh-CN', gender: 'neutral' } }, 0.05);
  s.obj('response', 'SpeechSynthesisStreamingBegin', { requestId, codec: 'OPUS_Mono_24000Hz', sampleRate: 24000, expectedChunks: chunks }, 0.08);
  for (let i = 0; i < chunks; i++) s.obj('response', 'SpeechSynthesisStreamingChunk', { requestId, index: i, audio: { $base64: lazy(chunk + (s.r() * 420 | 0), s.seed * 77 + i) } }, 0.05);
  return s.obj('response', 'SpeechSynthesisStreamingEnd', { requestId, durationMs: chunks * 260, chunkCount: chunks }, 0.03);
}

const ASKS = {
  a: { partial: 2 }, b: { partial: 1, packets: 15, chunks: 10 }, c: { partial: 1, packets: 16, chunks: 19 },
  d: { packets: 9, chunks: 7 }, e: { partial: 2, packets: 17, chunks: 11 }, f: { packets: 8, chunks: 8 },
};

export function buildSessions(now) {
  const list = [];
  const add = (opt, fn, end = {}) => {
    const s = new Script({ ...opt, start: now - opt.ago });
    fn(s);
    list.push({ ...s.meta, events: s.events, dropped: end.dropped ?? 0, error: end.error ?? null, closes: end.open ? null : +(s.t + 0.4).toFixed(3) });
  };

  // 进行中的会话：事件按时间安排到半小时以后，读取时只给出已经发生的部分
  add({ seed: 11, ago: 74, client: '192.168.1.21:51234' }, (s) => {
    open(s); ask(s, ASKS.b); s.wait(5); s.beat(); s.wait(12); ask(s, ASKS.a);
    const more = [ASKS.d, ASKS.c, ASKS.f, ASKS.e];
    for (let i = 0; i < 40; i++) { s.beat(16); s.beat(15); if (i % 2 === 1) ask(s.wait(4), more[(i >> 1) % 4]); }
  }, { open: true });
  add({ seed: 23, ago: 412, client: '192.168.1.34:50877' }, (s) => { ask(open(s), ASKS.d); s.beat(8); });
  add({ seed: 37, ago: 1260, client: '192.168.1.21:51102', host: 'guzzoni-apple-com.v.aaplimg.com' }, (s) => { ask(open(s), ASKS.c); s.beat(15); s.beat(15); ask(s.wait(3), ASKS.e); });
  add({ seed: 41, ago: 3340, client: '192.168.1.52:49820' }, (s) => {
    open(s);
    s.obj('request', 'StartSpeechRequest', { codec: 'OPUS_Mono_16000Hz', audioSource: 'BuiltInMicrophoneArray', handsFree: true });
    for (let i = 0; i < 11; i++) s.raw('request', 200 + i * 9, 0.06);
  }, { error: 'upstream connection reset while reading response' });
  add({ seed: 58, ago: 7215, client: '192.168.1.34:50411' }, (s) => {
    ask(open(s), ASKS.f);
    s.push('response', 2, { size: 1284, payload_b64: lazy(1284, 580), plist_error: 'invalid binary plist payload: offset table is out of range' });
    s.beat(15); ask(s, ASKS.d);
  });
  add({ seed: 63, ago: 15480, client: '192.168.1.21:50019' }, (s) => {
    open(s);
    const all = Object.values(ASKS);
    for (let i = 0; i < 26; i++) { ask(s, { ...all[i % 6], packets: 30, chunks: 26 }); s.beat(15); }
    s.raw('response', 262144);
  }, { dropped: 1318 });
  add({ seed: 71, ago: 29110, client: '192.168.1.52:49133', host: 'guzzoni-apple-com.v.aaplimg.com' }, (s) => { open(s); for (let i = 0; i < 17; i++) s.beat(15); });
  add({ seed: 86, ago: 41200, client: '192.168.1.21:49876' }, (s) => { ask(open(s), ASKS.e); s.beat(15); ask(s, ASKS.b); });
  return list;
}
