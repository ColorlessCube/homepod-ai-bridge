// 一条规则：摘要行与就地展开的编辑区。row.act 由规则页提供移动、删除、展开和拖动。
import { ACTIONS, TLS, PROTOCOLS } from '../policy.js';
import { h, choices, drawer } from '../ui.js';

const label = (r) => r.name || '未命名规则';

export function ruleRow({ id, get, set, act }) {
  const no = h('span', { class: 'no soft' }), span = h('span'), host = h('span', { class: 'host soft' }), what = h('span', { class: 'act' }), res = h('span', { class: 'res soft' });
  const pick = h('button', { class: 'pick', type: 'button', onclick: () => act.toggle(id) });
  const grip = h('button', { class: 'grip', type: 'button', title: '拖动排序', onpointerdown: (e) => act.drag(e, id), onkeydown: (e) => {
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { e.preventDefault(); act.move(id, e.key === 'ArrowUp' ? -1 : 1); grip.focus(); }
  } });
  let form = null;
  const box = drawer(() => (form = ruleForm({ id, get, set, act })).el, { keep: false });
  const sum = h('div', { class: 'sum grid' }, pick, no, h('div', { class: 'name' }, span), host, what, res, grip);
  const li = h('li', { class: 'rule' }, sum, box);
  let isOpen = false;
  return {
    el: li, pick, grip, form: () => form,
    refresh(i, { hit, errors, frozen, count, scan }) {
      const r = get();
      no.textContent = i + 1; span.textContent = label(r); host.textContent = r.host || '还没有主机正则'; what.textContent = ACTIONS[r.action];
      sum.dataset.action = r.action;
      const test = !hit ? '' : hit.index === i ? 'hit' : hit.index === -1 || i < hit.index ? 'miss' : 'skip';
      // 测试时按检查顺序依次变化，其他改动立即生效
      li.style.setProperty('--d', scan ? `${i * 38}ms` : '0ms');
      li.dataset.test = test;
      li.classList.toggle('wrong', errors.length > 0);
      res.textContent = errors.length ? '需要修正' : { hit: '命中', miss: '不匹配', skip: '未检查' }[test] ?? '';
      pick.disabled = grip.disabled = frozen;
      pick.setAttribute('aria-label', `第 ${i + 1} 条，${label(r)}，${ACTIONS[r.action]}，${isOpen ? '收起' : '编辑'}`);
      pick.setAttribute('aria-expanded', String(isOpen));
      grip.setAttribute('aria-label', `拖动或用方向键移动 ${label(r)}`);
      if (isOpen) form?.refresh(i, count, errors);
    },
    open(on, instant) { isOpen = on; li.classList.toggle('open', on); box.set(on, instant); },
  };
}

function ruleForm({ id, get, set, act }) {
  const r = get(), uid = `f${id}`;
  const input = (k, extra = {}) => { const el = h('input', { class: 'input', id: uid + k, value: r[k] ?? '', autocomplete: 'off', oninput: () => set(id, { [k]: el.value }), ...extra }); return el; };
  const name = input('name'), desc = input('description'), host = input('host', { spellcheck: 'false', autocapitalize: 'off' });
  const nameErr = h('p', { class: 'problem' }), hostErr = h('p', { class: 'problem' });
  const modes = h('div', { style: { display: 'contents' } });
  const drawModes = () => {
    const cur = get(), on = cur.action === 'intercept';
    const field = (text, k, opts) => h('div', { class: 'field' }, h('span', null, text), on ? choices({ name: uid + k, label: text, value: cur[k], options: Object.entries(opts), onChange: (v) => set(id, { [k]: v }) }) : h('span', { class: 'na' }, '仅用于解密'));
    modes.replaceChildren(field('证书方式', 'tls', TLS), field('协议', 'protocol', PROTOCOLS));
  };
  drawModes();
  const btn = (t, fn) => h('button', { class: 'btn soft', type: 'button', onclick: fn }, t);
  const up = btn('上移', () => act.move(id, -1)), down = btn('下移', () => act.move(id, 1));
  const el = h('div', { class: 'form' },
    h('div', { class: 'a' },
      h('div', { class: 'field' }, h('label', { for: `${uid}name` }, '名称'), name, nameErr),
      h('div', { class: 'field' }, h('label', { for: `${uid}description` }, '描述'), desc),
      h('div', { class: 'field' }, h('label', { for: `${uid}host` }, '主机正则'), host, hostErr)),
    h('div', { class: 'b' },
      h('div', { class: 'field' }, h('span', null, '动作'), choices({ name: `${uid}a`, label: '动作', value: r.action, options: Object.entries(ACTIONS), onChange: (v) => {
        set(id, v === 'intercept' ? { action: v, tls: get().tls ?? 'mitmproxy', protocol: get().protocol ?? 'http' } : { action: v, tls: undefined, protocol: undefined });
        drawModes();
      } })), modes,
      h('div', { class: 'field' }, h('span', null, '位置'), h('div', { class: 'ops' }, up, down, btn('删除', () => act.remove(id)), btn('收起', () => act.toggle(id, false))))));
  return {
    el, focus: () => host.focus({ preventScroll: true }),
    refresh(i, count, errors) {
      up.disabled = i === 0; down.disabled = i === count - 1;
      for (const [k, field, out] of [['name', name, nameErr], ['host', host, hostErr]]) {
        const text = errors.find((e) => e.path[2] === k)?.message ?? '';
        out.textContent = text; field.setAttribute('aria-invalid', String(!!text));
      }
    },
  };
}
