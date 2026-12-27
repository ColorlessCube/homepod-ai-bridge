import { app } from '../app.js';
import { ACTIONS, PROTOCOLS } from '../policy.js';
import { h, clock, num, failure, loading, setText, reduced } from '../ui.js';
import { groupRuns, describe } from '../events.js';

const SHOW = 4;
let settled = false; // 规则依次变灰、划掉的过程只在解锁后播放一次
app.on('lock', () => { settled = false; });

export function mount(el) {
  let alive = true, only = null;
  const legend = h('div', { class: 'legend', role: 'group', 'aria-label': '按动作查看' });
  const list = h('ol', { class: 'names', 'aria-label': '规则，按匹配顺序排列' });
  const recent = h('section', { class: 'recent grid', 'aria-label': '最近会话' });
  el.append(h('h1', { class: 'skip' }, '概览'), legend, list, recent);

  function drawPolicy(policy) {
    const rows = [...policy.rules, { name: '其余主机', description: '以上都不匹配', action: policy.default.action, rest: true }];
    const count = (a) => rows.filter((r) => r.action === a && !r.rest).length;
    legend.replaceChildren(...Object.keys(ACTIONS).map((a) => h('button', { type: 'button', 'data-action': a, 'aria-pressed': String(only === a), onclick: () => pick(only === a ? null : a) }, h('span', null, ACTIONS[a]), ` ${count(a)}`)));
    list.style.setProperty('--n', rows.length);
    list.replaceChildren(...rows.map((r, i) => h('li', { style: { '--i': i } },
      h('a', { class: 'row grid', 'data-action': r.action, href: r.rest ? '#/routes' : `#/routes?rule=${i + 1}` },
        h('div', { class: `name${r.rest ? ' zh' : ''}` }, h('span', null, r.name)),
        h('div', { class: 'what soft' }, h('span', null, r.description ?? ''), r.host && h('span', { class: 'host' }, r.host)),
        h('span', { class: 'act' }, r.action === 'intercept' ? `${ACTIONS[r.action]}，${PROTOCOLS[r.protocol]}` : ACTIONS[r.action]),
        h('span', { class: 'no soft' }, r.rest ? '' : i + 1)))));
    if (!settled && !reduced()) {
      list.classList.add('unsettled');
      setTimeout(() => { list.classList.add('settling'); list.classList.remove('unsettled'); }, 420);
      setTimeout(() => list.classList.remove('settling'), 2400);
    }
    settled = true;
    pick(only);
  }
  function pick(a) {
    only = a;
    a ? list.dataset.only = a : delete list.dataset.only;
    for (const b of legend.children) b.setAttribute('aria-pressed', String(b.dataset.action === a));
    for (const r of list.querySelectorAll('.row')) r.classList.toggle('off', !!a && r.dataset.action !== a);
  }

  async function loadPolicy() {
    try {
      const p = await app.api.getPolicy();
      if (!alive) return;
      const same = JSON.stringify(p) === JSON.stringify(app.policy);
      app.policy = p;
      if (!same || !list.children.length) drawPolicy(p);
    } catch (e) {
      if (alive && e.status !== 401 && !app.policy) list.replaceChildren(h('li', null, failure(e, loadPolicy)));
    }
  }

  // —— 最近会话 ——
  const cells = new Map();
  let busy = false;
  function cell(s) {
    const state = h('span'), n = h('span'), last = h('span', { class: 'last' });
    const node = h('a', { class: 'cell', href: `#/sessions/${s.id}` }, h('span', { class: 'top' }, clock(s.started_at), state), h('span', { class: 'soft host' }, s.host), h('span', { class: 'soft' }, n), last);
    return { node, total: -1, set(x) { setText(state, x.error ? '出错' : x.closed_at ? '已关闭' : '进行中'); setText(n, `${num(x.events_total)} 个事件`); }, last };
  }
  async function loadSessions() {
    if (busy) return;
    busy = true;
    try {
      const all = (await app.api.listSessions(SHOW)).slice(0, SHOW);
      if (!alive) return;
      if (!all.length) { cells.clear(); recent.replaceChildren(h('div', { class: 'state' }, h('p', null, '还没有会话。解密规则命中 ACE 连接后会出现在这里。'))); return; }
      for (const id of cells.keys()) if (!all.some((s) => s.id === id)) cells.delete(id);
      for (const s of all) { if (!cells.has(s.id)) cells.set(s.id, cell(s)); cells.get(s.id).set(s); }
      const nodes = all.map((s) => cells.get(s.id).node);
      if (nodes.some((n, i) => recent.children[i] !== n) || recent.children.length !== nodes.length) recent.replaceChildren(...nodes);
      await Promise.all(all.map(async (s) => {
        const c = cells.get(s.id);
        if (c.total === s.events_total) return;
        c.total = s.events_total;
        const { events } = await app.api.getEvents(s.id, { offset: Math.max(0, s.events_retained - 40) });
        const g = groupRuns(events).findLast((x) => !x.key && x.events[0].plist);
        if (alive && g) setText(c.last, describe(g).title);
      }));
    } catch (e) {
      if (alive && e.status !== 401 && !cells.size) recent.replaceChildren(failure(e, loadSessions));
    } finally { busy = false; }
  }

  if (app.policy) drawPolicy(app.policy); else list.append(h('li', null, loading('正在读取策略')));
  const off = app.on('health', ({ detail }) => { if (detail.changed && app.online) { loadPolicy(); loadSessions(); } });
  const timer = setInterval(() => { if (!document.hidden && app.online) loadSessions(); }, 4000);
  loadPolicy(); loadSessions();
  return { destroy() { alive = false; clearInterval(timer); off(); } };
}
