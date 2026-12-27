// 解锁界面。
import { app } from '../app.js';
import { h, choices } from '../ui.js';
import { DEMO_TOKEN } from '../api/demo-data.js';

const root = document.getElementById('lock');
let off = null;

export function openLock({ reason, offline, modeSwitch }) {
  off?.();
  root.hidden = false; root.className = '';
  const health = h('span', { class: 'soft' });
  const paint = () => { health.textContent = app.online == null ? '正在连接' : app.online ? `在线，${app.health.version}` : '离线'; };
  paint();
  off = app.on('health', paint);

  const note = h('p', { class: 'refused', role: 'alert' });
  if (reason) note.textContent = offline ? '没有连上服务，恢复后再试。' : `401，${reason}`;
  const input = h('input', { class: 'token', id: 'token', type: 'password', autocomplete: 'off', spellcheck: 'false', placeholder: '输入令牌' });
  const go = h('button', { class: 'btn', type: 'submit' }, '解锁');
  const form = h('form', {
    onsubmit: async (e) => {
      e.preventDefault();
      go.disabled = true;
      try { await app.unlock(input.value.trim()); } catch (err) {
        note.textContent = err.status === 401 ? `401，${input.value ? '令牌不正确。' : '这个服务需要令牌。'}` : `${err.status ? `${err.status}，` : ''}${err.message}`;
        input.classList.remove('shake'); void input.offsetWidth; input.classList.add('shake');
        go.disabled = false; input.select();
      }
    },
  }, h('label', { class: 'big', for: 'token' }, '管理令牌'), input, note,
  h('div', { class: 'row' }, go, app.mode === 'demo' && h('button', { class: 'btn soft', type: 'button', onclick: () => { input.value = DEMO_TOKEN; form.requestSubmit(); } }, '用演示令牌进入')));
  root.replaceChildren(h('header', null, h('b', null, 'HomePod-Proxy'), health), form, h('div', { class: 'source' }, modeSwitch()));
  input.focus({ preventScroll: true });
}

app.on('unlock', () => {
  if (root.hidden) return;
  off?.(); off = null;
  root.classList.add('leaving');
  setTimeout(() => { if (app.unlocked) { root.hidden = true; root.replaceChildren(); } }, 360);
});
