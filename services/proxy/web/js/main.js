// 公共壳层：导航、服务状态面板、页面切换。
import { app } from './app.js';
import { h, choices, span, toast, morph } from './ui.js';
import { SCENARIOS } from './api/demo.js';
import { openLock } from './pages/lock.js';
import * as overview from './pages/overview.js';
import * as routes from './pages/routes.js';
import * as sessions from './pages/sessions.js';

const PAGES = { '': ['概览', overview], routes: ['路由策略', routes], sessions: ['会话', sessions] };
const view = document.getElementById('view'), bar = document.getElementById('bar');
let current = null;

const state = h('span', null, '正在连接'), more = h('span', { class: 'more' });
const status = h('button', { class: 'status', type: 'button', 'aria-haspopup': 'dialog', onclick: togglePanel }, state, more);
bar.append(
  h('a', { class: 'brand', href: '#/' }, 'HomePod-Proxy'),
  h('nav', { 'aria-label': '主导航' }, Object.entries(PAGES).map(([k, [t]]) => h('a', { href: `#/${k}`, 'data-page': k }, t))),
  status,
);
const tick = () => {
  state.textContent = app.online == null ? '正在连接' : app.online ? '在线' : '离线';
  more.textContent = app.online ? `，${app.health.version}，已运行 ${span(app.uptime)}` : '';
  status.classList.toggle('off', app.online === false);
};
setInterval(tick, 1000);

const panel = h('div', { class: 'panel', popover: 'auto', role: 'dialog', 'aria-label': '服务与连接' });
document.body.append(panel);
const modeSwitch = (onDone) => choices({ name: `mode-${Math.random()}`, label: '数据来源', value: app.mode, options: [['demo', '演示数据'], ['live', '真实服务']], onChange: (m) => { onDone?.(); switchMode(m); } });

function togglePanel() {
  const row = (k, v) => h('div', { class: 'field' }, h('span', null, k), v);
  panel.replaceChildren(...[
    row('服务', h('span', null, app.online ? `在线，版本 ${app.health.version}` : '离线')),
    app.online && row('已运行', h('span', null, span(app.uptime))),
    row('令牌', h('span', null, app.tokenNeeded ? '已验证' : '服务没有设置令牌')),
    row('数据来源', modeSwitch(() => panel.hidePopover())),
    app.mode === 'demo' && row('演示情形', h('select', { id: 'scenario', 'aria-label': '演示情形', onchange: (e) => { app.demo.setScenario(e.target.value); panel.hidePopover(); app.checkHealth(); render(true); } },
      SCENARIOS.map(([v, t]) => h('option', { value: v, selected: v === app.demo.scenario }, t)))),
    h('button', { class: 'btn', type: 'button', onclick: () => { panel.hidePopover(); app.lock(); } }, '锁定'),
  ].filter(Boolean));
  panel.togglePopover();
}

async function switchMode(mode) {
  sessionStorage.removeItem('hp.token');
  app.unlocked = false;
  app.connect(mode);
  leave();
  app.checkHealth();
  await enter();
}

app.on('health', ({ detail }) => {
  tick();
  if (detail.changed && app.unlocked) toast(app.online ? '服务已恢复在线' : '服务已离线，正在自动重试', { bad: !app.online });
});
app.on('lock', ({ detail }) => { leave(); openLock({ reason: detail, modeSwitch }); });
app.on('unlock', () => { bar.hidden = false; render(true); });

function leave() {
  current?.page.destroy?.();
  current = null;
  app.policy = null;
  view.replaceChildren();
  bar.hidden = true;
}

function parse() {
  const [path, query = ''] = location.hash.replace(/^#\/?/, '').split('?');
  const [key, ...rest] = path.split('/');
  return { key: PAGES[key] ? key : '', id: rest.length ? decodeURIComponent(rest.join('/')) : null, query: new URLSearchParams(query) };
}

function render(fresh) {
  if (!app.unlocked) return;
  const at = parse(), [title, mod] = PAGES[at.key];
  document.title = `${title} - HomePod-Proxy`;
  for (const a of bar.querySelectorAll('[data-page]')) a.dataset.page === at.key ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current');
  if (current?.key === at.key && !fresh) { current.page.update?.(at); return; }
  const moved = current && current.key !== at.key;
  const go = () => {
    current?.page.destroy?.();
    const el = h('div', { class: `page ${at.key || 'overview'}` });
    view.replaceChildren(el);
    if (moved) { scrollTo(0, 0); view.focus({ preventScroll: true }); }
    current = { key: at.key, page: mod.mount(el, at) };
  };
  if (moved) morph(go); else go();
}
addEventListener('hashchange', () => {
  // 正文跳转链接用的是页内锚点，不是页面地址
  if (location.hash === '#view') { view.focus(); history.replaceState(null, '', `#/${current?.key ?? ''}`); return; }
  render();
});

async function enter() {
  try { await app.unlock(); } catch (e) { openLock({ reason: e.status === 401 ? null : e.message, offline: e.status !== 401, modeSwitch }); }
}
app.checkHealth();
setInterval(() => { if (!document.hidden) app.checkHealth(); }, 8000);
enter();
