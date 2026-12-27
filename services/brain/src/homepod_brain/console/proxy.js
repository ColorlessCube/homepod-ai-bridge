// 代理：管理 HomePod 流量代理桥接开关、自动发现的 HomePod 设备名单、域名分流策略与会话排查。
import * as api from './api.js';
import { $, app, esc, extra, field, main, on, row, said, seg, when } from './ui.js';

const ui = {
  data: null,
  tab: 'bridge',
  policyText: null,
  policyDirty: false,
  selectedSession: null,
  events: null,
  manualDevice: '',
};

const BRIDGE_MODES = [['off', '关闭（纯透传）'], ['hold', '扣住测试'], ['on', '正式接管']];
const TRANSPORTS = [['stream', '边说边送'], ['utterance', '整段提交']];
const TABS = [['bridge', '桥接与设备'], ['policy', '域名策略'], ['sessions', '最近会话']];

export const busy = () => ui.policyDirty;
export function leave() { ui.events = null; }

export async function load() {
  ui.data = await api.proxyOverview();
  if (ui.data?.online && !ui.policyDirty) {
    ui.policyText = JSON.stringify(ui.data.policy, null, 2);
  }
}

function drawBridge(d) {
  const b = d.bridge, dev = d.devices;
  const h = d.health;
  const ports = [
    h.proxy_port > 0 && `HTTP 代理 :${h.proxy_port}`,
    h.direct_tls_port > 0 && `直连 TLS :${h.direct_tls_port}（OpenWrt）`,
  ].filter(Boolean).join(' / ');
  const devRows = (dev.devices || []).map((item) => {
    const active = item.bridged;
    const seen = item.last_seen ? when(item.last_seen * 1000) : '手动添加';
    return `<div class="proxy-dev">
      <div class="proxy-dev-main">
        <b>${esc(item.label || item.masked)}</b>
        <em>${esc(item.masked)}${item.client ? ` · ${esc(item.client)}` : ''} · ${esc(seen)}</em>
      </div>
      <div class="proxy-dev-ops">
        <input class="cfg-input cfg-small" data-dev-label="${esc(item.id)}" value="${esc(item.label || '')}" placeholder="备注房间名">
        <button data-save-label="${esc(item.id)}">存备注</button>
        ${dev.allow_all ? '<span class="is">已全部接管</span>' : `<button class="${active ? 'solid' : ''}" data-toggle-dev="${esc(item.id)}" data-enabled="${item.in_allowlist ? '1' : ''}">${item.in_allowlist ? '已接管' : '接管此设备'}</button>`}
      </div>
    </div>`;
  }).join('') || '<p class="empty">还没有检测到 HomePod 连接。唤醒一次 HomePod，它会自动出现在这里。</p>';

  return `<div class="two first">
    <div>
      <h1>桥接控制</h1>
      <p>${esc(ports || '代理在线')}</p>
      <div class="rows">
        ${row('接管模式', seg('proxy-mode', BRIDGE_MODES, b.mode))}
        ${row('通信方式', seg('proxy-transport', TRANSPORTS, b.transport))}
        ${row('全部接管', seg('proxy-all', [['1', '接管全部 HomePod'], ['', '仅接管下方名单']], b.allow_all ? '1' : ''))}
        ${row('等待上限(ms)', `<div class="cfg-field"><input class="cfg-input cfg-num" type="number" min="500" max="30000" step="500" data-proxy-hold value="${esc(b.hold_ms)}"><button data-save-timing>应用</button></div>`)}
        ${row('测试扣住(ms)', `<div class="cfg-field"><input class="cfg-input cfg-num" type="number" min="0" max="30000" step="200" data-proxy-test-hold value="${esc(b.test_hold_ms)}"></div>`)}
        ${row('大脑连接', said(b.brain_configured ? '已配置' : '未配置'))}
      </div>
    </div>
    <div class="list">
      <h2>发现的 HomePod 设备（${dev.devices?.length ?? 0}）</h2>
      ${devRows}
      <div class="proxy-add">
        <input class="cfg-input" data-manual-dev value="${esc(ui.manualDevice)}" placeholder="手动添加 speechId / assistantId">
        <button data-add-dev>添加</button>
      </div>
    </div>
  </div>`;
}

function drawPolicy(d) {
  const rules = d.policy?.rules || [];
  const summary = rules.map((r) => `<div class="line"><span>${esc(r.name || r.host)}</span><em>${esc(r.action)}${r.tls ? ` · ${esc(r.tls)}` : ''}</em></div>`).join('');
  return `<div class="two first">
    <div class="list">
      <h2>当前生效规则（默认：${esc(d.policy?.default?.action || 'passthrough')}）</h2>
      ${summary || '<p class="empty">没有自定义规则</p>'}
      <div class="do">
        <button class="solid" data-save-policy>保存策略</button>
        <button data-reload-policy>从磁盘重载</button>
      </div>
    </div>
    <div>
      <h2>编辑策略 JSON</h2>
      <textarea class="cfg-textarea cfg-code" rows="16" data-policy-editor spellcheck="false">${esc(ui.policyText ?? '')}</textarea>
    </div>
  </div>`;
}

function drawSessions(d) {
  const list = d.sessions || [];
  const rows = list.map((s) => `<button data-proxy-session="${esc(s.id)}" aria-pressed="${s.id === ui.selectedSession}">
    <time>${when(s.started_at * 1000)}</time>
    <span>${esc(s.host)}${s.client ? ` (${esc(s.client)})` : ''}</span>
    <em>${s.request_frames}/${s.response_frames} 帧</em>
  </button>`).join('') || '<p class="empty">还没有拦截到 ACE 会话</p>';

  const detail = ui.events
    ? `<pre class="proxy-events">${esc(JSON.stringify(ui.events.events.slice(-40), null, 2))}</pre>`
    : '<p class="empty">点击左侧任意一条会话查看解码后的 ACE 帧（最近 40 条）。</p>';

  return `<div class="two first">
    <div class="list"><h2>最近 ACE 会话（${list.length}）</h2><div class="scroll">${rows}</div></div>
    <div><h2>会话事件</h2>${detail}</div>
  </div>`;
}

export function draw() {
  extra();
  const d = ui.data;
  if (!d) {
    field.show([{ t: '代理', w: 0.42 }]);
    main.innerHTML = '<p class="empty">正在连接代理服务…</p>';
    return;
  }
  if (!d.configured) {
    field.show([{ t: '未关联代理', w: 0 }]);
    main.innerHTML = '<p class="empty">未配置 PROXY_MGMT_URL。使用仓库自带的 docker-compose.yml 启动时会自动关联。</p>';
    return;
  }
  if (!d.online) {
    field.show([{ t: '代理离线', w: 0 }]);
    main.innerHTML = `<p class="empty">暂时连不上代理管理接口：${esc(d.error?.error?.message || d.error?.error || '请检查 proxy 容器状态')}</p>`;
    return;
  }
  const b = d.bridge;
  const word = b.effective_mode === 'on' ? '接管中' : b.effective_mode === 'hold' ? '扣住测试' : '纯透传';
  field.show([
    { t: word, w: b.effective_mode === 'off' ? 0.42 : 1, note: `${d.devices?.devices?.length ?? 0} 台设备 · ${d.sessions?.length ?? 0} 条会话` },
  ], { max: 136 });
  const nav = `<div class="proxy-tabs">${TABS.map(([id, label]) => `<button data-proxy-tab="${id}" aria-pressed="${ui.tab === id}">${label}</button>`).join('')}</div>`;
  const body = ui.tab === 'bridge' ? drawBridge(d) : ui.tab === 'policy' ? drawPolicy(d) : drawSessions(d);
  main.innerHTML = nav + body;
}

main.addEventListener('input', ({ target }) => {
  if (app.page !== 'proxy') return;
  if (target.dataset.policyEditor !== undefined) {
    ui.policyText = target.value;
    ui.policyDirty = true;
  } else if (target.dataset.manualDev !== undefined) {
    ui.manualDevice = target.value;
  }
});

async function updateBridge(patch) {
  await api.proxyBridge(patch);
  await load();
  app.render();
  app.tell('代理设置已生效', 1800);
}

Object.assign(on, {
  proxyTab(tab) { ui.tab = tab; app.render(); },
  proxyMode(mode) { return updateBridge({ mode }); },
  proxyTransport(transport) { return updateBridge({ transport }); },
  proxyAll(yes) { return updateBridge({ allow_all: !!yes }); },
  saveTiming() {
    const hold = Number($('[data-proxy-hold]', main)?.value);
    const testHold = Number($('[data-proxy-test-hold]', main)?.value);
    return updateBridge({ hold_ms: hold, test_hold_ms: testHold });
  },
  toggleDev(id, b) {
    const enabled = !!b.dataset.enabled;
    return updateBridge(enabled ? { remove_device: id } : { add_device: id });
  },
  async saveLabel(id) {
    const input = $(`[data-dev-label="${CSS.escape(id)}"]`, main);
    await api.proxyDeviceLabel(id, input?.value ?? '');
    await load();
    app.render();
    app.tell('设备备注已保存', 1500);
  },
  async addDev() {
    const id = ui.manualDevice.trim();
    if (!id) return;
    ui.manualDevice = '';
    return updateBridge({ add_device: id });
  },
  async savePolicy() {
    const parsed = JSON.parse(ui.policyText || '{}');
    await api.proxyPolicy(parsed);
    ui.policyDirty = false;
    await load();
    app.render();
    app.tell('域名策略已保存并生效', 1800);
  },
  async reloadPolicy() {
    await api.proxyPolicyReload();
    ui.policyDirty = false;
    await load();
    app.render();
    app.tell('已从磁盘重新加载策略', 1800);
  },
  async proxySession(id) {
    ui.selectedSession = id;
    ui.events = await api.proxySessionEvents(id, { limit: 100 });
    app.render();
  },
});
