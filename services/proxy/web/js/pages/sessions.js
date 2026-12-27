import { app } from '../app.js';
import { h, clock, when, span, bytes, num, copy, toast, failure, loading, problem, setText, morph } from '../ui.js';
import { groupRuns, kindOf, KINDS, DIRECTION } from '../events.js';
import { eventRow } from './event-row.js';

const STEP = 80;
const keep = { auto: true, direction: null, kind: 'all' };
const phone = matchMedia('(max-width: 700px)');

export function mount(el, at) {
  let alive = true, list = null, id = at.id, session = null, events = [], shown = STEP, groups = [], nodes = new Map(), turn = 0, refreshing = false, ui = null, last = 0;
  const side = h('div', { class: 'side-in' }, loading('正在读取会话'));
  const main = h('section', { class: 'main', 'aria-label': '会话详情' });
  el.append(h('h1', { class: 'skip' }, '会话'), h('aside', { class: 'side', 'aria-label': '会话列表' }, side), main);
  el.classList.toggle('picked', !!id);

  // —— 列表 ——
  const picks = new Map();
  function pick(s) {
    const state = h('span'), n = h('span', { class: 'n' });
    const a = h('a', { href: `#/sessions/${s.id}` }, h('span', { class: 'top' }, h('span', null, when(s.started_at)), state), h('span', { class: 'host' }, s.host), n);
    return { li: h('li', null, a), set(x) {
      setText(state, x.error ? '出错' : x.closed_at ? '已关闭' : '进行中'); setText(n, `请求 ${num(x.request_frames)}，响应 ${num(x.response_frames)}`);
      x.id === id ? a.setAttribute('aria-current', 'true') : a.removeAttribute('aria-current');
    } };
  }
  async function loadList() {
    try {
      const next = await app.api.listSessions();
      if (!alive) return;
      list = next; drawList();
      if (!id && list.length && !phone.matches) { history.replaceState(null, '', `#/sessions/${list[0].id}`); select(list[0].id); }
    } catch (e) {
      if (!alive || e.status === 401 || list) return;
      side.replaceChildren(failure(e, () => { side.replaceChildren(loading('正在读取会话')); loadList(); }));
    }
  }
  function drawList() {
    if (!list) return;
    if (!list.length) { picks.clear(); side.replaceChildren(h('div', { class: 'state' }, h('h3', null, '还没有会话'), h('p', null, '解密规则命中 ACE 连接后会出现在这里。'), h('a', { class: 'btn', href: '#/routes' }, '查看路由策略'))); return; }
    for (const s of list) { if (!picks.has(s.id)) picks.set(s.id, pick(s)); picks.get(s.id).set(s); }
    const want = list.map((s) => picks.get(s.id).li), ul = side.querySelector('.picks') ?? h('ul', { class: 'picks' });
    if (want.length !== ul.children.length || want.some((n, i) => ul.children[i] !== n)) ul.replaceChildren(...want);
    if (!ul.isConnected) side.replaceChildren(ul);
  }

  // —— 详情 ——
  const back = () => h('a', { class: 'btn back', href: '#/sessions' }, '全部会话');
  async function select(next) {
    id = next; session = null; events = []; shown = STEP; nodes = new Map(); last = 0;
    const mine = ++turn;
    drawList();
    // 读取很快时不闪过“正在读取”
    const slow = setTimeout(() => { if (mine === turn && alive) main.replaceChildren(back(), loading('正在读取事件')); }, main.children.length ? 260 : 0);
    try {
      const r = await app.api.getEvents(next);
      if (!alive || mine !== turn) return;
      session = r.session; events = r.events;
      frame(); fill();
    } catch (e) {
      if (!alive || mine !== turn || e.status === 401) return;
      main.replaceChildren(back(), e.status === 404 ? gone() : failure(e, () => select(next)));
    } finally { clearTimeout(slow); }
  }
  const gone = () => h('div', { class: 'state', role: 'alert' }, h('h3', null, '这个会话已经不在了'), h('p', null, '服务只保留最近的会话，它已被更新的会话替换。'),
    h('button', { class: 'btn', type: 'button', onclick: async () => { id = null; history.replaceState(null, '', '#/sessions'); el.classList.remove('picked'); main.replaceChildren(); await loadList(); } }, '查看最新会话'));

  function frame() {
    const dir = (d) => h('button', { class: `dir ${d}`, type: 'button', 'aria-pressed': 'false', onclick: () => { keep.direction = keep.direction === d ? null : d; filter(); } }, h('span', null, DIRECTION[d]), h('span', { class: 'soft' }));
    ui = {
      info: h('div', { class: 'info' }), error: h('p', { class: 'fault', role: 'alert', hidden: true }), dropped: h('p', { class: 'dropped soft', hidden: true }),
      request: dir('request'), response: dir('response'), kind: h('select', { 'aria-label': '事件类型与对象类别', onchange: (e) => { keep.kind = e.target.value; filter(); } }), sig: '',
      auto: h('button', { class: 'btn soft auto', type: 'button', role: 'switch', onclick: () => { keep.auto = !keep.auto; tools(); if (keep.auto) refresh(true); } }),
      reload: h('button', { class: 'btn soft', type: 'button', onclick: () => refresh() }, '刷新'),
      line: h('ol', { class: 'stream', 'aria-label': '事件，按时间排列' }), tail: h('div', { class: 'tail' }),
    };
    main.replaceChildren(back(), ui.info, ui.error, h('div', { class: 'filters' }, ui.request, ui.response, h('div', { class: 'more' }, ui.kind, ui.auto, ui.reload)), ui.dropped, ui.line, ui.tail);
    ui.line.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' || !e.target.classList.contains('head')) return;
      const all = [...ui.line.querySelectorAll('.head')].filter((n) => !n.closest('[inert]')), next = all[all.indexOf(e.target) + (e.key === 'ArrowDown' ? 1 : -1)];
      if (next) { e.preventDefault(); next.focus(); }
    });
    io.disconnect(); io.observe(ui.tail);
    tools();
  }
  function tools() {
    ui.auto.textContent = keep.auto ? '自动刷新已开' : '自动刷新已关'; ui.auto.setAttribute('aria-checked', String(keep.auto)); ui.auto.setAttribute('aria-label', '自动刷新');
    ui.auto.hidden = !!session?.closed_at;
  }
  const match = (e) => (!keep.direction || e.direction === keep.direction) && (keep.kind === 'all' || (keep.kind[0] === '=' ? e.plist?.$class === keep.kind.slice(1) : kindOf(e) === keep.kind));

  function fill() {
    const s = session, live = !s.closed_at;
    const cell = (...lines) => h('div', null, lines.map((l) => h('div', null, l)));
    const soft = (t) => h('span', { class: 'soft' }, t);
    ui.info.replaceChildren(
      cell(s.host, soft(`${s.client}，${s.path}`), h('button', { class: 'btn soft copy-id', type: 'button', title: s.id, onclick: () => copy(s.id, '会话 ID') }, `复制 ID ${s.id.slice(0, 8)}`)),
      cell(`${when(s.started_at)} 开始`, soft(live ? `最近更新 ${clock(s.updated_at)}` : `${clock(s.closed_at)} 关闭`), soft(`${live ? '已持续' : '持续'} ${span((s.closed_at ?? s.updated_at) - s.started_at)}`)),
      cell(`${num(s.events_total)} 个事件`, soft(s.truncated ? `保留最近 ${num(s.events_retained)} 个` : '全部保留'), soft(`请求 ${bytes(s.request_bytes)}，响应 ${bytes(s.response_bytes)}`)));
    ui.error.hidden = !s.error; ui.error.textContent = s.error ? `连接出错：${s.error}` : '';
    ui.dropped.hidden = !s.truncated; ui.dropped.textContent = `更早的 ${num(s.events_total - s.events_retained)} 个事件已丢弃`;
    setText(ui.request.lastChild, `${num(s.request_frames)} 帧`); setText(ui.response.lastChild, `${num(s.response_frames)} 帧`);
    const count = {};
    for (const e of events) { const k = kindOf(e); count[k] = (count[k] ?? 0) + 1; }
    const cls = Object.entries(s.classes).sort((a, b) => b[1] - a[1]);
    if (keep.kind !== 'all' && !count[keep.kind] && !cls.some(([k]) => `=${k}` === keep.kind)) keep.kind = 'all';
    const sig = JSON.stringify([count, cls]);
    if (ui.sig !== sig && document.activeElement !== ui.kind) {
      ui.sig = sig;
      const opt = (v, t) => h('option', { value: v, selected: v === keep.kind }, t);
      ui.kind.replaceChildren(opt('all', '全部类型'), ...Object.entries(KINDS).filter(([k]) => count[k]).map(([k, t]) => opt(k, `${t} ${num(count[k])}`)), h('optgroup', { label: '对象类别' }, cls.map(([k, n]) => opt(`=${k}`, `${k} ${num(n)}`))));
    }
    tools(); draw();
  }
  function filter() { shown = STEP; draw(); }
  function draw() {
    for (const d of ['request', 'response']) ui[d].setAttribute('aria-pressed', String(keep.direction === d));
    main.classList.toggle('one-way', !!keep.direction);
    ui.kind.value = keep.kind;
    groups = groupRuns(events.filter(match));
    if (!groups.length) {
      ui.line.replaceChildren(h('li', { class: 'state' }, h('p', null, events.length ? '没有符合筛选的事件。' : '这个会话还没有事件。'), events.length > 0 && h('button', { class: 'btn', type: 'button', onclick: () => { keep.direction = null; keep.kind = 'all'; filter(); } }, '清除筛选')));
      ui.tail.replaceChildren(); return;
    }
    paint();
  }
  // 内容没变的行沿用原来的节点，刷新时已展开的对象保持展开
  function paint() {
    const next = groups.slice(0, shown).map((g) => {
      const key = `${g.events[0].seq}/${g.events.length}`;
      if (!nodes.has(key)) nodes.set(key, eventRow(g));
      const n = nodes.get(key);
      if (last && g.events.at(-1).seq > last) n.classList.add('fresh');
      return n;
    });
    last = events.at(-1)?.seq ?? 0;
    const want = new Set(next);
    for (const n of [...ui.line.children]) if (!want.has(n)) n.remove();
    next.forEach((n, i) => { if (ui.line.children[i] !== n) ui.line.insertBefore(n, ui.line.children[i] ?? null); });
    ui.tail.replaceChildren(...(groups.length > shown ? [h('button', { class: 'btn soft', type: 'button', onclick: more }, `继续显示，还有 ${num(groups.length - shown)} 行`)] : []));
  }
  const more = () => { if (session && groups.length > shown) { shown += STEP; paint(); } };
  const io = new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting)) more(); }, { rootMargin: '500px' });

  async function refresh(quiet) {
    if (!session || refreshing) return;
    const mine = turn, had = session;
    refreshing = true; ui.reload.disabled = !quiet;
    try {
      const s = await app.api.getSession(id);
      if (!alive || mine !== turn) return;
      if (s.events_total !== had.events_total || s.closed_at !== had.closed_at) {
        // 没有截断时只取新增部分；截断后旧事件会移出，必须整段重读
        const r = await app.api.getEvents(id, s.truncated ? {} : { offset: events.length });
        if (!alive || mine !== turn) return;
        events = s.truncated ? r.events : [...events, ...r.events]; session = r.session; fill();
      }
      if (!quiet) { loadList(); toast(session.events_total === had.events_total ? '没有新事件' : `新增 ${session.events_total - had.events_total} 个事件`); }
    } catch (e) {
      if (!alive || mine !== turn || e.status === 401) return;
      if (e.status === 404) { session = null; main.replaceChildren(back(), gone()); loadList(); } else if (!quiet) toast(`刷新失败：${problem(e)}`, { bad: true });
    } finally { refreshing = false; if (ui) ui.reload.disabled = false; }
  }

  const timer = setInterval(() => { if (!document.hidden && app.online && keep.auto && session && !session.closed_at) refresh(true); }, 3000);
  const timer2 = setInterval(() => { if (!document.hidden && app.online && keep.auto) loadList(); }, 6000);
  loadList();
  if (id) select(id);
  return {
    update(next) {
      if (next.id) {
        if (next.id === id && session) return;
        if (phone.matches) morph(() => { el.classList.add('picked'); main.replaceChildren(); scrollTo(0, 0); }); else if (scrollY > 0) scrollTo(0, 0);
        select(next.id);
      } else {
        turn++; id = null; session = null;
        const go = () => { el.classList.remove('picked'); main.replaceChildren(); scrollTo(0, 0); };
        phone.matches ? morph(go) : go();
        loadList();
      }
    },
    destroy() { alive = false; clearInterval(timer); clearInterval(timer2); io.disconnect(); },
  };
}
