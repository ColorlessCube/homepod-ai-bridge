// 服务：查看各项外部服务状态，并直接在网页前端填写与修改所有 API 地址、密钥、模型、提示词与参数。
import * as api from './api.js';
import { now } from './store.js';
import { app, esc, extra, field, fmt, main, on, previewButtons, row, said, seg, voicePickers, when } from './ui.js';

const ui = { list: null, id: null };
const oauth = { state: null, version: 0, sending: false };
const waiting = () => ['starting', 'pending', 'finishing', 'signing_out'].includes(oauth.state?.status);
const DEVICE_PAGE = 'https://auth.openai.com/codex/device';
const mean = (a) => a.reduce((s, x) => s + x, 0) / a.length;
const name = (s) => (s.id === 'jev' ? 'JEV' : s.name);

const THINK = [['off', '不思考'], ['low', '低'], ['medium', '中'], ['high', '高'], ['max', '最高']];
const SEARCH_PROVIDERS = [['generic', '通用 JSON'], ['tavily', 'Tavily'], ['brave', 'Brave'], ['searxng', 'SearXNG']];
const FETCH_PROVIDERS = [['direct', '内置直接抓取'], ['generic', '外部抓取接口']];
const HA_BACKENDS = [['rest', '真实 Home Assistant'], ['mock', '内置模拟模式']];
const ASR_FAIL = [['passthrough', '交给 Siri'], ['use_siri_text', '改用 Siri 听到的文字']];

function job(s) {
  const key = s.id.split('.')[1];
  if (s.kind === 'asr') return now.config.asr.order[0] === key ? '听' : now.config.asr.order.includes(key) ? '听，备用' : '未选用';
  if (s.kind === 'tts') return now.config.tts.order[0] === key ? '说' : now.config.tts.order.includes(key) ? '说，备用' : '未选用';
  if (s.kind === 'assistant') return { web_search: '查资料', web_fetch: '读网页' }[key] || '回答问题';
  return { jev: '判断交给谁', home_assistant: '控制设备' }[s.kind];
}
const status = (s) => s.unavailable ?? (!s.in_use ? '没有在用' : s.working === null ? '还没用过' : s.working ? null : s.last_problem.problem);

export async function load() {
  // 沿用服务页的刷新周期。完成、取消或离开问答助手后不再轮询设备码。
  const checkingLogin = waiting() && !oauth.sending;
  if (checkingLogin) await updateOAuth();
  ui.list = await api.services();
  for (const choice of now.options.tts ?? []) {
    if (!['openai', 'google'].includes(choice.value)) continue;
    const current = ui.list.find(s => s.id === 'tts.' + choice.value);
    if (current) choice.unavailable = current.unavailable;
  }
  const assistant = ui.list.find((s) => s.id === 'assistant');
  if (assistant && assistant.unavailable !== now.options.assistant.unavailable) {
    // 自动刷新失败或恢复时同步登录提示，即使原来已授权。
    now.options.assistant.unavailable = assistant.unavailable;
    if (!checkingLogin && oauth.state && oauth.state.status !== 'loading') await updateOAuth();
  }
}

export function leave() {
  oauth.version++;
  oauth.state = null;
  oauth.sending = false;
}

async function updateOAuth(action) {
  if (oauth.sending) return;
  if (action === 'logout' && !confirm('立即移除本机保存的 ChatGPT 授权？已保存的 API Key 将保留。')) return;
  const version = ++oauth.version;
  if (action) {
    oauth.sending = true;
    app.render();
  }
  try {
    const state = await (action ? api.oauthAction(action) : api.oauthStatus());
    if (version === oauth.version) oauth.state = state;
  } catch (e) {
    if (version !== oauth.version) return;
    oauth.state = { status: 'unknown' };
    throw e;
  } finally {
    if (version === oauth.version && action) {
      oauth.sending = false;
      app.render();
    }
  }
}

function oauthForm() {
  if (!oauth.state) {
    oauth.state = { status: 'loading' };
    updateOAuth().finally(() => { if (oauth.state) app.render(); }).catch(app.fail);
  }
  const s = oauth.state;
  const button = (action, text) => `<button data-oauth="${action}"${oauth.sending ? ' disabled' : ''}>${text}</button>`;
  let label, info = '', actions;
  if (s.status === 'loading') {
    label = '正在查询登录状态…';
  } else if (s.status === 'unknown') {
    label = '登录状态暂时不可用';
    actions = button('refresh', '重新查询');
  } else if (s.status === 'signing_out') {
    label = '正在结束当前问答并退出本机授权…';
  } else if (s.status === 'finishing') {
    label = '已验证，正在等待当前问答结束…';
  } else if (waiting()) {
    label = '正在获取设备码…';
    actions = button('cancel', '取消登录');
    if (s.status === 'pending' && s.user_code) {
      if (s.device_expires_at && Date.now() >= s.device_expires_at * 1000) {
        label = '设备码已过期';
      } else if (s.verification_uri === DEVICE_PAGE) {
        label = '等待你完成登录';
        const expiry = s.device_expires_at ? `，${when(s.device_expires_at * 1000)} 过期` : '';
        info = `<div><a href="${DEVICE_PAGE}" rel="noopener noreferrer" target="_blank">打开 OpenAI 授权页</a>，输入设备码${expiry}。</div>
          <code>${esc(s.user_code)}</code><small>请勿将设备码发给他人。</small>`;
      } else {
        label = '验证地址异常，请取消本次登录';
      }
    }
  } else if (s.status === 'authorized' && s.authorized) {
    label = '已授权';
    info = '<small>访问令牌会自动刷新。</small>';
    actions = button('logout', '退出本机授权');
  } else {
    label = s.status === 'expired' ? '授权已过期' : s.status === 'error' ? '授权失败' : '未登录';
    if (s.message) info = `<small>${esc(s.message)}</small>`;
    actions = button('start', s.authorized ? '重新授权' : '登录 ChatGPT');
    if (s.authorized) actions += button('logout', '退出本机授权');
  }
  return row('ChatGPT 账号', `<div class="oauth-panel" role="status"><b>${label}</b>${info}
    <div class="opts">${actions ?? ''}</div></div>`);
}

function textInput(path, value, placeholder = '', type = 'text') {
  return `<div class="cfg-field"><input class="cfg-input" type="${type}" data-cfg-path="${esc(path)}" value="${esc(value ?? '')}" placeholder="${esc(placeholder)}" autocomplete="off" spellcheck="false"></div>`;
}
function numInput(path, value, { min = 0, max = 1000000, step = 'any' } = {}) {
  return `<div class="cfg-field"><input class="cfg-input cfg-num" type="number" min="${min}" max="${max}" step="${step}" data-cfg-num="${esc(path)}" value="${esc(value ?? '')}"></div>`;
}
function areaInput(path, value, placeholder = '') {
  return `<div class="cfg-field"><textarea class="cfg-textarea" rows="5" data-cfg-path="${esc(path)}" placeholder="${esc(placeholder)}">${esc(value ?? '')}</textarea></div>`;
}
function secretInput(key, label = 'API 密钥') {
  const st = now.secrets?.[key] ?? { configured: false, source: null, hint: '' };
  const pending = Object.hasOwn(now.secretDraft, key);
  const val = pending ? (now.secretDraft[key] ?? '') : '';
  const tag = pending
    ? (val ? '待保存新密钥' : '待清除密钥')
    : st.configured ? `已配置（${st.source === 'ui' ? '前端' : '环境变量'} ${st.hint}）` : '未配置';
  return row(label, `<div class="cfg-secret">
    <input class="cfg-input" type="password" data-secret-key="${esc(key)}" value="${esc(val)}" placeholder="${st.configured ? '留空保持不变，输入新密钥覆盖' : '填入密钥，点上方存下生效'}" autocomplete="new-password">
    <div class="cfg-meta"><span>${esc(tag)}</span>${st.configured && st.source === 'ui' && !pending ? `<button data-clear-secret="${esc(key)}">清除</button>` : ''}</div>
  </div>`);
}

// Pi 1.11 的 Codex 目录和已验证的官方 API 型号。用户仍然可以填写快照或兼容服务的型号。
const CODEX_MODELS = [
  'gpt-6.2-sol', 'gpt-6.3-astra', 'gpt-6.1-terra', 'gpt-6-luna', 'gpt-6.2-astra', 'gpt-6.1-sol',
  'gpt-6-astra', 'gpt-6-sol', 'gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna',
];
const API_MODELS = [
  ...CODEX_MODELS, 'gpt-5.5', 'gpt-5.5-pro', 'gpt-5.4', 'gpt-5.4-mini', 'gpt-5.4-nano', 'gpt-5.4-pro',
  'gpt-5.3-codex', 'gpt-5.2', 'gpt-5.2-pro', 'gpt-5.1', 'gpt-4.1', 'gpt-4.1-mini', 'gpt-4o', 'gpt-4o-mini', 'chat-latest',
];

function modelInfo(a) {
  const oauth = a.auth_mode === 'chatgpt_oauth';
  if (!oauth && !['https://api.openai.com/v1', 'https://api.openai.com/v1/'].includes(a.base_url)) {
    return {models: [], hint: ''};
  }
  const models = oauth ? CODEX_MODELS : API_MODELS;
  const id = (oauth ? a.oauth_model : a.model)?.replace(/-20\d\d-\d\d-\d\d$/, '') ?? '';
  if (!models.includes(id)) return {models, hint: oauth ? '请确认账号和 Pi 支持该 Codex 模型。' : '该型号未列入已验证的 Responses 模型。'};
  const channel = oauth ? 'ChatGPT OAuth' : 'Responses API';
  let level = a.thinking ?? 'off';
  if (id.startsWith('gpt-4')) return {models, hint: channel + ' · 不发送推理强度'};
  if (id === 'chat-latest') level = 'medium';
  if (id.endsWith('-pro') && ['off', 'low'].includes(level)) level = 'medium';
  if (level === 'off' && (id.endsWith('-astra') || ['gpt-6.1-sol', 'gpt-6.2-sol'].includes(id))) level = 'low';
  if (level === 'max' && !CODEX_MODELS.includes(id)) level = id === 'gpt-5.1' ? 'high' : 'xhigh';
  const warning = id.endsWith('-pro') ? ' · Pro 响应较慢，工具调用可能超过 60 秒' : '';
  return {models, hint: channel + ' · 实际推理强度 ' + level + warning};
}

function modelInput(a, path, value, placeholder) {
  const {models, hint} = modelInfo(a);
  const items = models.map(id => `<option value="${id}"></option>`).join('');
  return `<div class="cfg-field"><input class="cfg-input" type="text" data-cfg-path="${path}" value="${esc(value ?? '')}"
    list="assistant-models" placeholder="${esc(placeholder)}" autocomplete="off" spellcheck="false">
    <datalist id="assistant-models">${items}</datalist><small class="cfg-meta" id="model-hint">${esc(hint)}</small></div>`;
}

function refreshModelInfo(a) {
  const list = main.querySelector('#assistant-models');
  const hint = main.querySelector('#model-hint');
  if (!list || !hint) return;
  const info = modelInfo(a);
  hint.textContent = info.hint;
  if (list.children.length !== info.models.length) {
    list.replaceChildren(...info.models.map(id => new Option(id, id)));
  }
}

function configForm(id) {
  const d = now.draft;
  if (id === 'assistant') {
    const a = d.assistant;
    const mode = a.auth_mode ?? 'api_key';
    const credentials = mode === 'chatgpt_oauth' ? [
      oauthForm(),
      row('Codex 模型', modelInput(a, 'assistant.oauth_model', a.oauth_model, '例如 gpt-6.2-sol')),
    ] : [
      row('接口地址', textInput('assistant.base_url', a.base_url, '例如 https://api.openai.com/v1')),
      secretInput('ASSISTANT_TOKEN', 'API 密钥'),
      row('模型名称', modelInput(a, 'assistant.model', a.model, '例如 deepseek-chat / gpt-4o-mini')),
    ];
    return [
      row('启用', seg('helper', [['1', '启用'], ['', '关闭']], a.enabled ? '1' : '')),
      row('授权方式', seg('auth-mode', [['api_key', 'API Key'], ['chatgpt_oauth', 'ChatGPT OAuth']], mode)),
      mode !== (now.config.assistant.auth_mode ?? 'api_key') ? row('待保存', '<p>点上方「存下」切换授权方式。登录和退出操作立即生效。</p>') : '',
      ...credentials,
      row('思考强度', seg('think', THINK, a.thinking)),
      row('单轮超时(秒)', numInput('assistant.timeout_s', a.timeout_s, { min: 1, max: 300 })),
      row('上下文窗口', numInput('assistant.context_window', a.context_window, { min: 4096, max: 2000000, step: 1000 })),
      row('静音等待(秒)', numInput('reply.silence_after_s', d.reply.silence_after_s, { min: 0, max: 15, step: 0.1 })),
      row('系统提示词', areaInput('assistant.prompt', a.prompt, '给语音助手的系统提示词')),
    ].join('');
  }
  if (id === 'assistant.web_search') {
    const s = d.assistant.search;
    return [
      row('搜索服务商', seg('search-provider', SEARCH_PROVIDERS, s.provider)),
      row('接口地址', textInput('assistant.search.url', s.url, 'Tavily: https://api.tavily.com/search 等')),
      secretInput('WEB_SEARCH_TOKEN', '搜索密钥(可选)'),
      row('每轮上限', numInput('assistant.search_limit', d.assistant.search_limit, { min: 0, max: 10, step: 1 })),
    ].join('');
  }
  if (id === 'assistant.web_fetch') {
    const f = d.assistant.fetch;
    return [
      row('抓取方式', seg('fetch-provider', FETCH_PROVIDERS, f.provider)),
      f.provider === 'direct'
        ? row('启用读网页', seg('fetch-enabled', [['1', '启用'], ['', '关闭']], f.enabled ? '1' : ''))
        : row('抓取接口', textInput('assistant.fetch.url', f.url, 'https://你的抓取服务/fetch')) + secretInput('WEB_FETCH_TOKEN', '抓取密钥(可选)'),
      row('正文字数', numInput('assistant.page_chars', d.assistant.page_chars, { min: 500, max: 20000, step: 100 })),
      row('每轮上限', numInput('assistant.fetch_limit', d.assistant.fetch_limit, { min: 0, max: 10, step: 1 })),
      row('单页超时(秒)', numInput('assistant.fetch.timeout_s', f.timeout_s, { min: 1, max: 60, step: 1 })),
    ].join('');
  }
  if (id === 'jev') {
    const j = d.jev;
    return [
      row('接口地址', textInput('jev.url', j.url, '例如 https://api.typesafe.ai/v1/systemone')),
      secretInput('JEV_TOKEN', 'API 密钥'),
      row('模型版本', textInput('jev.model', j.model, '例如 jev-1.16.0')),
      row('超时时间(秒)', numInput('jev.timeout_s', j.timeout_s, { min: 0.5, max: 15, step: 0.5 })),
      row('分类说明', areaInput('jev.instructions', j.instructions, '告诉分类模型如何区分各类意图')),
    ].join('');
  }
  if (id === 'home_assistant') {
    const h = d.home_assistant;
    return [
      row('运行模式', seg('ha-backend', HA_BACKENDS, h.backend)),
      row('服务地址', textInput('home_assistant.url', h.url, '例如 http://homeassistant.local:8123')),
      secretInput('HA_TOKEN', '长期访问令牌'),
      row('超时时间(秒)', numInput('home_assistant.timeout_s', h.timeout_s, { min: 1, max: 30, step: 0.5 })),
      row('允许类型', textInput('home_assistant.allowed_domains', (h.allowed_domains || []).join(', '), 'light, switch, button, scene, climate')),
    ].join('');
  }
  if (id === 'tts.openai' || id === 'tts.google') {
    const key = id.split('.')[1], voice = d.tts.backends[key];
    return [
      row('模型', said(voice.model || 'Chirp 3 HD')),
      row('凭据', key === 'openai' ? '<p>优先使用 OPENAI_API_KEY，也可复用 Pi 直连 OpenAI 的 API 密钥。</p>'
        : '<p>在服务器挂载 Google 服务账号文件并设置 GOOGLE_<wbr>APPLICATION_<wbr>CREDENTIALS。</p>'),
      voicePickers(key, voice),
      row('试听', previewButtons(key, true)),
      row('超时时间(秒)', numInput(`tts.backends.${key}.timeout_s`, voice.timeout_s, { min: 1, max: 30, step: 1 })),
      row('合成顺序', '<span class="opts"><a href="#flow/voice">前往流程选择首选和备用</a></span>'),
    ].join('');
  }
  if (id === 'tts.edge') {
    const e = d.tts.backends.edge;
    return [
      row('语速', textInput('tts.backends.edge.rate', e.rate, '+0% / +15% / -15%')),
      row('中文声音', textInput('tts.backends.edge.voices.zh', e.voices.zh, 'zh-CN-XiaoyiNeural')),
      row('英文声音', textInput('tts.backends.edge.voices.en', e.voices.en, 'en-US-AvaNeural')),
      row('超时时间(秒)', numInput('tts.backends.edge.timeout_s', e.timeout_s, { min: 1, max: 30, step: 1 })),
    ].join('');
  }
  if (id === 'tts.fish') {
    const f = d.tts.backends.fish;
    return [
      row('接口地址', textInput('tts.backends.fish.url', f.url, '例如 https://api.fish.audio/v1/tts')),
      secretInput('FISH_API_KEY', 'API 密钥'),
      row('模型版本', textInput('tts.backends.fish.headers.model', f.headers?.model ?? '', '例如 s3-pro')),
      row('默认声音编号', textInput('tts.backends.fish.voices.zh', f.voices?.zh ?? '', '32 位声音参考编号')),
      row('音色查询地址', textInput('tts.backends.fish.voice_url', f.voice_url ?? '', 'https://api.fish.audio/model')),
      row('超时时间(秒)', numInput('tts.backends.fish.timeout_s', f.timeout_s, { min: 1, max: 30, step: 1 })),
    ].join('');
  }
  if (id === 'tts.service') {
    const s = d.tts.backends.service;
    return [
      row('接口地址', textInput('tts.backends.service.url', s.url, '兼容 OpenAI 的 /v1/audio/speech 地址')),
      secretInput('TTS_TOKEN', 'API 密钥'),
      row('模型名称', textInput('tts.backends.service.body.model', s.body?.model ?? '', '例如 tts-1 / kokoro')),
      row('中文声音', textInput('tts.backends.service.voices.zh', s.voices?.zh ?? '', '例如 alloy / nova')),
      row('英文声音', textInput('tts.backends.service.voices.en', s.voices?.en ?? '', '留空沿用中文声音')),
      row('超时时间(秒)', numInput('tts.backends.service.timeout_s', s.timeout_s, { min: 1, max: 30, step: 1 })),
    ].join('');
  }
  if (id.startsWith('asr.')) {
    const key = id.split('.')[1];
    const b = d.asr.backends[key];
    if (!b) return '';
    return [
      row('接口地址', textInput(`asr.backends.${key}.url`, b.url, '兼容 OpenAI 的 /v1/audio/transcriptions 地址')),
      key === 'custom' ? secretInput('ASR_CUSTOM_TOKEN', 'API 密钥') : '',
      row('模型名称', textInput(`asr.backends.${key}.model`, b.model, key)),
      row('超时时间(秒)', numInput(`asr.backends.${key}.timeout_s`, b.timeout_s, { min: 1, max: 30, step: 1 })),
      row('识别失败时', seg('asr-fail', ASR_FAIL, d.asr.on_failure)),
      row('记录留存条数', numInput('records.keep', d.records.keep, { min: 0, max: 5000, step: 50 })),
      row('保存录音', seg('records-audio', [['1', '保存'], ['', '仅记文字']], d.records.audio ? '1' : '')),
    ].join('');
  }
  return '';
}

export function draw() {
  extra();
  if (!ui.list) return;
  const shown = ui.list.filter((s) => s.in_use || ['jev', 'home_assistant', 'assistant'].includes(s.kind));
  const order = [...shown, ...ui.list.filter((s) => !shown.includes(s))];
  const one = ui.list.find((s) => s.id === ui.id) ?? shown[0] ?? ui.list[0];
  if (one?.id !== 'assistant' || now.draft.assistant.auth_mode !== 'chatgpt_oauth') leave();
  if (!one) return;
  field.show(shown.map((s) => ({ t: name(s), id: s.id, w: s.unavailable || s.working === false ? 0 : s.working ? 1 : 0.42, note: status(s) ?? undefined, pick: () => { ui.id = s.id; app.render(); } })), { gap: 0.5, max: 104 });
  const good = one.today.filter((c) => c.ok), bad = one.today.length - good.length;
  const beads = one.today.slice(-24).map((c) => { const d = Math.max(5, Math.min(44, Math.sqrt(c.ms) * 0.9)); return `<i class="${c.ok ? '' : 'bad'}" style="width:${d}px;height:${d}px" title="${clockAnd(c)}"></i>`; }).join('');
  const rows = [
    one.missing_token && ['密钥提示', `尚未配置 ${one.missing_token}`],
    one.last_ok && ['上次成功', when(one.last_ok)],
    one.last_problem && ['上次出错', `${when(one.last_problem.at)}，${one.last_problem.problem}`],
    good.length && ['平均耗时', fmt(mean(good.map((c) => c.ms)))],
    good.length && ['最慢耗时', fmt(Math.max(...good.map((c) => c.ms)))],
    one.today.length && ['今日调用', `${one.today.length} 次${bad ? `，${bad} 次失败` : ''}`],
  ].filter(Boolean);
  main.innerHTML = `<div class="two first"><div class="list"><h2>全部服务（点击配置）</h2>${order.map((s) => `<button class="no-time" data-service="${esc(s.id)}" aria-pressed="${s === one}"><span>${esc(name(s))}</span><em>${esc(status(s) ?? job(s))}</em></button>`).join('')}</div>
  <div><h1>${esc(name(one))}</h1><p>${esc([one.in_use && job(one), status(one)].filter(Boolean).join('，'))}</p><div class="rows">${beads ? row('最近用时', `<span class="beads">${beads}</span>`) : ''}${configForm(one.id)}${rows.map(([k, v]) => row(k, said(v))).join('')}</div></div></div>`;
}
const clockAnd = (c) => `${when(c.at)}，${fmt(c.ms)}${c.ok ? '' : '，没有成功'}`;

function setByPath(root, dotted, raw) {
  const parts = dotted.split('.');
  let cur = root;
  for (let i = 0; i < parts.length - 1; i++) {
    if (!cur[parts[i]] || typeof cur[parts[i]] !== 'object') cur[parts[i]] = {};
    cur = cur[parts[i]];
  }
  const last = parts.at(-1);
  if (dotted === 'home_assistant.allowed_domains') {
    cur[last] = raw.split(',').map((x) => x.trim()).filter(Boolean);
  } else {
    cur[last] = raw.trim();
  }
}

main.addEventListener('input', ({ target }) => {
  if (app.page !== 'services') return;
  if (target.dataset.cfgPath) {
    setByPath(now.draft, target.dataset.cfgPath, target.value);
    if (['assistant.model', 'assistant.oauth_model', 'assistant.base_url'].includes(target.dataset.cfgPath)) {
      refreshModelInfo(now.draft.assistant);
    }
    app.changed();
  } else if (target.dataset.cfgNum) {
    const val = Number(target.value);
    if (!Number.isNaN(val)) {
      const parts = target.dataset.cfgNum.split('.');
      let cur = now.draft;
      for (let i = 0; i < parts.length - 1; i++) cur = cur[parts[i]];
      cur[parts.at(-1)] = val;
      app.changed();
    }
  } else if (target.dataset.secretKey) {
    const key = target.dataset.secretKey, val = target.value.trim();
    if (val) now.secretDraft[key] = val;
    else delete now.secretDraft[key];
    app.changed();
  }
});

const setting = (change) => (value) => { change(value); app.render(); };
Object.assign(on, {
  service(id) { ui.id = id; app.render(); },
  authMode: setting((mode) => { now.draft.assistant.auth_mode = mode; }),
  async oauth(action) {
    if (action === 'refresh') {
      leave();
      app.render();
      return;
    }
    if (!['start', 'cancel', 'logout'].includes(action)) return;
    await updateOAuth(action);
    if (app.page === 'services' && !waiting()) { await load(); if (app.page === 'services') app.render(); }
  },
  helper: setting((yes) => { now.draft.assistant.enabled = !!yes; }),
  think: setting((level) => { now.draft.assistant.thinking = level; }),
  searchProvider: setting((p) => { now.draft.assistant.search.provider = p; }),
  fetchProvider: setting((p) => { now.draft.assistant.fetch.provider = p; }),
  fetchEnabled: setting((yes) => { now.draft.assistant.fetch.enabled = !!yes; }),
  haBackend: setting((b) => { now.draft.home_assistant.backend = b; }),
  asrFail: setting((mode) => { now.draft.asr.on_failure = mode; }),
  recordsAudio: setting((yes) => { now.draft.records.audio = !!yes; }),
  clearSecret(key) { now.secretDraft[key] = ''; app.render(); },
});
