// 设备：开着的灯是重的，点一下就开关；喂食器要按住。
import * as api from './api.js';
import { actionNote, did, now } from './store.js';
import { $, app, esc, extra, field, main, on, row, said, when } from './ui.js';
import { jump } from './log.js';

const HOLD = 1200; // 按住多久才出粮，毫秒
const ui = { states: null, trouble: null, notes: {}, busy: new Set(), spoken: {} };
const devices = () => Object.entries(now.config.devices).filter(([, d]) => d.enabled);
const isButton = (d) => /button\./.test(d.entity_id);
const toggles = (d) => 'turn_on' in d.actions && 'turn_off' in d.actions;

export async function load() {
  try {
    const reply = await api.entities();
    ui.states = Object.fromEntries(reply.entities.map((e) => [e.entity_id, e.state]));
    ui.trouble = reply.configured ? null : '没有配置 Home Assistant';
  } catch (e) { if (e.status !== 502) throw e; ui.states = {}; ui.trouble = e.message; }
  await Promise.all(devices().map(async ([id]) => { ui.spoken[id] = (await api.requests({ matched: id, limit: 20 })).requests; }));
}
const state = (d) => ui.states?.[d.entity_id];
function note(id, d) {
  const now_ = state(d);
  if (ui.notes[id]) return ui.notes[id];
  if (ui.trouble) return ui.trouble;
  if (now_ === undefined) return ui.states ? '家里没有这个设备' : undefined;
  if (now_ === 'unavailable') return '不在线';
  if (isButton(d)) return `按住${'feed' in d.actions ? '出粮' : ''}${Date.parse(now_) ? `，上次 ${when(Date.parse(now_))}` : ''}`;
  return toggles(d) ? (now_ === 'off' ? '关着' : now_ === 'on' ? '开着' : now_) : undefined;
}
const offline = (d) => !!ui.trouble || [undefined, 'unavailable'].includes(state(d));

/** 说一句结果，过一会儿换回平时的样子。 */
function tell(id, text) {
  ui.notes[id] = text;
  if (app.page === 'devices') app.render();
  setTimeout(() => { delete ui.notes[id]; if (app.page === 'devices') app.render(); }, 3000);
}
async function act(id, d, action) {
  if (ui.busy.has(id)) return;
  ui.busy.add(id);
  try {
    const result = await api.control(id, action);
    if (result.state !== null) ui.states[d.entity_id] = result.state;
    tell(id, result.ok ? (isButton(d) ? `已${did({ action, device_name: '' })}` : undefined) : result.text);
  } catch (e) { tell(id, e.message); } finally { ui.busy.delete(id); }
}

export function draw() {
  const list = devices();
  extra();
  field.show(list.length ? list.map(([id, d]) => ({
    t: d.name, id, w: state(d) === 'on' || (!isButton(d) && toggles(d) && !offline(d) && state(d) !== 'off') ? 1 : 0, note: note(id, d), off: offline(d),
    hold: isButton(d) && holdToRun, pick: () => act(id, d, toggles(d) ? (state(d) === 'off' ? 'turn_on' : 'turn_off') : Object.keys(d.actions)[0]),
  })) : [{ t: '没有设备', w: 0 }], { gap: 0.55, max: 140 });
  const spoken = Object.values(ui.spoken).flat().filter((r) => r.plan.actions.length), unique = [...new Map(spoken.map((r) => [r.id, r])).values()].sort((a, b) => b.id - a.id).slice(0, 20);
  const last = (id) => { const r = ui.spoken[id]?.find((x) => x.plan.actions.some((a) => a.device === id && a.ok)); return r ? `${when(r.id / 1000)} ${did({ ...r.plan.actions.find((a) => a.device === id), device_name: '' })}` : '还没有说过'; };
  const names = Object.entries(now.draft.devices).map(([id, d]) => row(d.name,
    `<span class="opts"><input data-homekit-name="${esc(id)}" aria-label="${esc(d.name)}的家庭名称" value="${esc(d.homekit_name)}" placeholder="未填写"></span>`)).join('');
  const addForm = `<h2 class="device-names">添加设备</h2><div class="rows">
    ${row('设备名称', '<div class="cfg-field"><input class="cfg-input" data-new-dev-name placeholder="例如 客厅灯 / 阳台灯"></div>')}
    ${row('HA 实体', '<div class="cfg-field"><input class="cfg-input" data-new-dev-entity placeholder="例如 light.living_room / switch.fan"></div>')}
    ${row('操作', '<div class="cfg-field"><button class="solid" data-add-ha-dev>加入草稿</button></div>')}
  </div>`;
  main.innerHTML = `<div class="two first"><div><h2>上次说的</h2><div class="rows">${list.map(([id, d]) => row(d.name, said(last(id)))).join('')}</div><h2 class="device-names">Apple 家庭里的名称</h2><div class="rows">${names}</div>${addForm}</div>
  <div class="list"><h2>说过的</h2><div class="scroll">${unique.map((r) => `<button data-jump="${r.id}"><time>${when(r.id / 1000)}</time><span>${esc(r.plan.debug.own_text)}</span><em>${esc(r.plan.actions.map((a) => did(a) + actionNote(a)).join('，'))}</em></button>`).join('') || '<p class="empty">还没有</p>'}</div></div></div>`;
}

/** 喂食这类按钮要按住：字随着按住的时间变重，提前松手就退回去，不会执行。 */
function holdToRun(b, w) {
  const list = devices(), i = list.findIndex(([id]) => id === w.id), [id, d] = list[i];
  let from = 0, raf = 0;
  const stop = () => { if (!from) return; from = 0; ui.holding = false; cancelAnimationFrame(raf); field.weigh(i, 0); };
  const tick = () => {
    const k = Math.min(1, (performance.now() - from) / HOLD);
    field.weigh(i, k);
    if (k < 1) { raf = requestAnimationFrame(tick); return; }
    from = 0; ui.holding = false;
    act(id, d, Object.keys(d.actions)[0]);
  };
  const start = (e) => { if (from || ui.busy.has(id)) return; e.preventDefault(); from = performance.now(); ui.holding = true; tick(); };
  b.onpointerdown = (e) => { if (e.button) return; b.setPointerCapture(e.pointerId); start(e); };
  b.onkeydown = (e) => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) start(e); };
  b.onpointerup = b.onpointercancel = b.onkeyup = b.onblur = stop;
  b.oncontextmenu = (e) => e.preventDefault();
}
/** 按住的时候不能重画，不然按到一半的按钮会被换掉。 */
export const busy = () => ui.holding || ui.busy.size > 0;
main.addEventListener('input', ({ target }) => {
  const id = target.dataset.homekitName;
  if (!id) return;
  const fallback = now.defaults.devices[id]?.homekit_name;
  now.draft.devices[id].homekit_name = target.value.trim() || (fallback ? '' : fallback ?? null);
  app.changed();
});
on.jump = (id) => jump(+id);
on.addHaDev = () => {
  const nameEl = $('[data-new-dev-name]', main), entityEl = $('[data-new-dev-entity]', main);
  const name = nameEl?.value.trim() || '', entityId = entityEl?.value.trim() || '';
  if (!name || !/^[a-z_]+\.[a-z0-9_]+$/.test(entityId)) {
    app.fail({ status: 400, message: '请填写设备名称和合法的实体编号（如 light.living_room）' });
    return;
  }
  const domain = entityId.split('.')[0];
  const toggles = new Set(['light', 'switch', 'fan', 'input_boolean', 'climate']);
  const id = `dev_${Date.now().toString(36)}`;
  now.draft.devices[id] = {
    name,
    aliases: [name],
    entity_id: entityId,
    homekit_name: null,
    enabled: true,
    actions: toggles.has(domain)
      ? { turn_on: {}, turn_off: {} }
      : { [domain.endsWith('button') ? 'press' : 'activate']: { phrases: ['打开', '开启', '启动', '执行'] } },
  };
  app.render();
  app.changed();
};
