// 轻重：重的就是此刻起作用的。这里管令牌、换页、存下和定时更新，各页在各自的文件里。
import * as devices from './devices.js';
import * as flow from './flow.js';
import * as log from './log.js';
import * as proxy from './proxy.js';
import * as rule from './rule.js';
import * as services from './services.js';
import { count, load, log as records, refresh, save, undo } from './store.js';
import { $, $$, app, enter, esc, extra, field, host, main, on } from './ui.js';

const PAGES = { log, flow, rule, devices, services, proxy };
const EVERY = 4000;
let ready = false, told = null, arg, hint;

function status() {
  const box = $('.dirty'), n = ready ? count() : 0, text = told ?? (n ? `改了 ${n} 处` : '');
  box.hidden = !text;
  $('span', box).textContent = text;
  $$('button', box).forEach((b) => { b.hidden = !!told; });
}
function tell(text, ms) { told = text; status(); if (ms) setTimeout(() => { if (told === text) tell(null); }, ms); }
function refuse(text) { const box = $('.refused'); box.hidden = !text; box.textContent = text ?? ''; }

function editing() {
  const el = document.activeElement;
  return !!el && main.contains(el) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
}

function render(opt = {}) {
  const old = document.activeElement, data = old?.dataset ?? {}, inside = main.contains(old) || host.contains(old);
  const key = inside && Object.keys(data)[0], again = key && `${host.contains(old) ? '.over ' : ''}[data-${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}="${CSS.escape(data[key])}"]`;
  const top = $('.scroll', main)?.scrollTop, half = (old?.tagName === 'INPUT' || old?.tagName === 'TEXTAREA') && !opt.sent ? old.value : null;
  PAGES[app.page].draw(opt, arg, hint);
  hint = undefined;
  if (top && $('.scroll', main)) $('.scroll', main).scrollTop = top;
  const back = again && !old.isConnected && $(again);
  if (back) { back.focus({ preventScroll: true }); if (half !== null && (back.tagName === 'INPUT' || back.tagName === 'TEXTAREA')) back.value = half; }
  $$('nav a').forEach((a) => (a.hash === `#${app.page === 'rule' ? 'flow' : app.page}` ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current')));
  status();
}
async function route() {
  const [page, id] = location.hash.slice(1).split('/'), next = Object.hasOwn(PAGES, page) ? page : 'log';
  if (next !== app.page) PAGES[app.page].leave?.();
  app.page = next; arg = id;
  scrollTo(0, 0); refuse();
  render();
  if (PAGES[next].load) { await PAGES[next].load(); if (app.page === next) render(); }
}
function fail(e) {
  if (e.status === 401) door('令牌不对');
  else if (e.status === undefined) { console.error(e); refuse('界面出错了，刷新一下再试'); } else refuse(e.message);
}
async function run(work) { try { await work(); } catch (e) { fail(e); } }
Object.assign(app, {
  render, fail, tell, changed() { refuse(); status(); },
  go(to, more) { hint = more; if (location.hash !== `#${to}`) history.pushState(null, '', `#${to}`); run(route); },
});

function plate(word, body) {
  ready = false; document.body.classList.add('out'); told = null; status(); refuse(); extra();
  field.show([{ t: word, w: 1 }]);
  main.innerHTML = body;
}
function door(problem) {
  plate('语音大脑', `<form class="door"><input type="password" autocomplete="current-password" placeholder="管理令牌" aria-label="管理令牌" required><button>进入</button></form><p role="alert">${problem ? esc(problem) : ''}</p>`);
  const input = $('.door input');
  input.focus({ preventScroll: true });
  $('.door').onsubmit = (e) => {
    e.preventDefault();
    localStorage.token = input.value.trim();
    if (/^[\x21-\x7e]+$/.test(localStorage.token)) start(); else door('令牌不对');
  };
}
async function start() {
  if (!localStorage.token) return door();
  try { await Promise.all([load(), refresh()]); } catch (e) {
    if (e.status === 401) door('令牌不对');
    else if (e.status === 404) plate('没有管理令牌', '<p>在 .env 里填好 ADMIN_TOKEN（或 BRAIN_ADMIN_TOKEN），重启后再打开。</p>');
    else { plate(e.status ? '服务出错了' : '连不上服务', `<p>${esc(e.status ? e.message : '正在重试')}</p>`); setTimeout(start, 3000); }
    return;
  }
  ready = true; document.body.classList.remove('out');
  run(route);
}

const pause = (ms) => new Promise((r) => { setTimeout(r, ms); });
async function update() {
  const { page } = app;
  if (!ready || document.hidden || page === 'log' || !PAGES[page].load) return;
  const busy = () => devices.busy() || editing() || (page === 'proxy' && proxy.busy?.());
  try {
    if (!busy()) await PAGES[page].load();
    if (page === app.page && !busy()) render();
  } catch (e) { if (e.status) fail(e); else tell('连不上服务'); }
}
(async function loop() { await update(); setTimeout(loop, EVERY); }());

(async function watch() {
  let lost = false;
  for (;;) {
    if (!ready || document.hidden) { await pause(EVERY); continue; }
    const before = records.list[0]?.id;
    try {
      const changed = await refresh(!lost);
      lost = false;
      if (told === '连不上服务') tell(null);
      if (changed && app.page === 'log' && records.list.length) log.arrived(before);
    } catch (e) { lost = true; if (e.status) fail(e); else tell('连不上服务'); await pause(EVERY); }
  }
}());

Object.assign(on, {
  undo() { undo(); refuse(); render(); },
  async save(_, b) {
    b.disabled = true;
    try {
      await save();
      if (PAGES[app.page].load) await PAGES[app.page].load();
      refuse(); render(); tell('已存下，立即生效', 1800);
    } finally { b.disabled = false; }
  },
});
document.addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || b.closest('.over')) return;
  const key = Object.keys(b.dataset).find((k) => k in on);
  if (!key) return;
  if (key !== 'save') refuse();
  run(() => on[key](b.dataset[key], b));
});
main.addEventListener('keydown', (e) => {
  const { enter: key } = e.target.dataset ?? {}, value = e.target.value?.trim();
  if (!key || e.key !== 'Enter' || e.isComposing || !value) return;
  refuse(); e.target.value = '';
  run(() => enter[key](value));
});
$('.try').addEventListener('submit', (e) => {
  e.preventDefault();
  const input = $('.try input'), text = input.value.trim();
  if (!text || !ready) return;
  run(async () => { tell('正在判断'); try { await log.tryOut(text); input.value = ''; input.blur(); } finally { tell(null); } });
});
addEventListener('hashchange', () => { if (ready) run(route); });
addEventListener('beforeunload', (e) => { if (ready && count()) e.preventDefault(); });

const night = matchMedia('(prefers-color-scheme: dark)'), root = document.documentElement;
const isDark = () => (root.dataset.theme ? root.dataset.theme === 'dark' : night.matches);
function paintTheme() {
  field.recolor();
  $('.theme').ariaLabel = $('.theme').title = isDark() ? '换成浅色' : '换成深色';
  $('meta[name=theme-color]').content = getComputedStyle(host).backgroundColor;
}
$('.theme').addEventListener('click', () => {
  const change = () => {
    const next = isDark() ? 'light' : 'dark', own = (next === 'dark') !== night.matches;
    root.dataset.theme = own ? next : '';
    if (own) localStorage.theme = next; else delete localStorage.theme;
    paintTheme();
  };
  if (document.startViewTransition && !matchMedia('(prefers-reduced-motion: reduce)').matches) document.startViewTransition(change); else change();
});
night.addEventListener('change', paintTheme);
paintTheme();
start();
