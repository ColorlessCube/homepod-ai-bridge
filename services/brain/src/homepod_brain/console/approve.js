// 此页只使用手机配对码。控制台令牌仅在用户主动点击配对时读取。
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const storage = 'homepod.approval.phone.v1';
  const endpoint = '/approval/requests';
  const labels = new Map([
    ['pending', '待确认'], ['running', '执行中'], ['succeeded', '已完成'],
    ['failed', '执行失败'], ['denied', '已拒绝'], ['expired', '已过期'], ['unknown', '结果未知'],
  ]);
  const dialog = $('review');
  let session = null, reviewing = null, poll, arm;
  let loggedIn = false, sending = false, fresh = false;
  let requests = new Map(), signature = '', clocks = [];

  function notice(message = '', error = false) {
    $('notice').textContent = message;
    $('notice').hidden = !message;
    $('notice').toggleAttribute('data-error', error);
  }

  function remember(key) {
    try {
      if (key) localStorage.setItem(storage, key);
      else localStorage.removeItem(storage);
      $('storage-note').textContent = key
        ? '已在本机保存配对码。移除本机授权后需重新配对。'
        : '默认只在当前页面有效。请勿在共用设备上记住配对码。';
    } catch {
      $('remember').checked = false;
      $('storage-note').textContent = key
        ? '无法写入浏览器存储，本次配对仅在当前页面有效。'
        : '无法清除浏览器存储，请手动清除此站点的数据。';
    }
  }

  async function request(path, key, body) {
    const headers = { Authorization: 'Bearer ' + key };
    if (body) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {
      method: body ? 'POST' : 'GET',
      headers, body: body ? JSON.stringify(body) : undefined,
      credentials: 'omit', mode: 'same-origin', cache: 'no-store',
      redirect: 'error', referrerPolicy: 'same-origin', signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error('Request failed', { cause: response.status });
    return response;
  }

  // 只使用文本节点，显式显示双向控制符和不可见标记，防止工具名或参数被伪装。
  function node(tag, value = '', css = '') {
    const el = document.createElement(tag);
    el.className = css;
    el.textContent = value.replace(/[\u0000-\u0008\u000b-\u001f\u007f\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g,
      c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
    return el;
  }

  function details(row) {
    const dl = node('dl');
    dl.append(node('dt', '语音提问'), node('dd', row.question),
      node('dt', '工具名称'), node('dd', row.tool, 'code tool'),
      node('dt', '原始参数'), node('dd', JSON.stringify(row.arguments, null, 2), 'code params'));
    if (row.summary) dl.append(node('dt', '结果摘要'), node('dd', row.summary));
    return dl;
  }

  function action(text, css, handle) {
    const button = node('button', text, css);
    button.type = 'button';
    button.addEventListener('click', handle);
    return button;
  }

  function card(row) {
    const item = node('article', '', 'card');
    const status = node('span', labels.get(row.status), 'status');
    status.dataset.state = row.status;
    const bar = node('div', '', 'bar');
    bar.append(status);
    item.append(bar, details(row));
    if (row.status === 'pending') {
      const timer = node('span', '', 'timer');
      const actions = node('div', '', 'actions');
      actions.append(action('拒绝', '', () => review(row.id, 'deny')),
        action('核对并允许', 'primary', () => review(row.id, 'approve')));
      clocks.push({ id: row.id, timer, status, actions });
      bar.append(timer);
      item.append(actions);
    }
    if (row.status === 'unknown') {
      item.append(node('p', '未收到明确结果。请先核实是否已经执行，避免重复操作。', 'warning'));
    }
    return item;
  }

  function remaining(row) {
    return Math.max(0, Math.ceil((row.until - Date.now()) / 1000));
  }

  function tick() {
    for (const { id, timer, status, actions } of clocks) {
      const seconds = remaining(requests.get(id));
      const text = seconds ? '剩余 ' + seconds + ' 秒' : '等待更新状态';
      if (timer.textContent !== text) timer.textContent = text;
      if (!seconds) {
        status.textContent = '已过期';
        status.dataset.state = 'expired';
      }
      for (const button of actions.children) button.disabled = !seconds || !fresh || sending;
    }
    if (!reviewing) return;
    const row = requests.get(reviewing.id);
    if (!fresh || !row || row.status !== 'pending' || !remaining(row) || row.snapshot !== reviewing.snapshot) {
      closeReview();
      notice('请求已过期或发生变化，请重新核对。', true);
      return;
    }
    $('review-time').textContent = '剩余 ' + remaining(row) + ' 秒';
  }

  // 保留大整数（例如订单 ID）的十进制原文。旧浏览器若已丢失精度，不展示错误的审批对象。
  function readList(text) {
    return JSON.parse(text, (name, value, source) => {
      if (typeof value !== 'number' || Number.isSafeInteger(value)) return value;
      if (source?.source && JSON.rawJSON) return JSON.rawJSON(source.source);
      if (!Number.isFinite(value) || Number.isInteger(value)) throw new RangeError('Unsafe number');
      return value;
    });
  }

  function update(data, start) {
    if (!Array.isArray(data?.requests)) throw new Error('Invalid list');
    const next = new Map();
    for (const row of data.requests) {
      const { id, status, tool, question, arguments: args, summary, expires_in: ttl } = row;
      if (typeof id !== 'string' || !/^[A-Za-z0-9_-]+$/.test(id) || next.has(id) ||
          !labels.has(status) || typeof tool !== 'string' || typeof question !== 'string' ||
          !args || typeof args !== 'object' || Array.isArray(args) ||
          (summary != null && typeof summary !== 'string') || !Number.isFinite(ttl)) {
        throw new Error('Invalid request');
      }
      const snapshot = JSON.stringify([id, status, tool, question, args, summary]);
      const until = Math.min(start + ttl * 1000, requests.get(id)?.until ?? Infinity);
      next.set(id, { ...row, snapshot, until });
    }
    const rows = [...next.values()];
    const version = JSON.stringify(rows.map(row => row.snapshot));
    if (version !== signature) {
      const active = rows.filter(row => ['pending', 'running'].includes(row.status));
      const past = rows.filter(row => !['pending', 'running'].includes(row.status));
      clocks = [];
      const content = document.createDocumentFragment();
      if (!active.length) {
        const empty = node('div', '', 'card');
        empty.id = 'empty';
        empty.append(node('h2', '暂无待确认操作'), node('p', '新请求会自动显示在这里。', 'muted'));
        content.append(empty);
      }
      for (const row of active) content.append(card(row));
      if (past.length) {
        const title = node('h2', '最近记录');
        title.id = 'history';
        content.append(title);
        for (const row of past) content.append(card(row));
      }
      $('list').replaceChildren(content);
      signature = version;
    }
    requests = next;
    fresh = true;
    $('updated').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
    tick();
  }

  function closeReview() {
    clearTimeout(arm);
    reviewing = null;
    if (dialog.open) dialog.close();
    $('confirm').disabled = true;
    $('review-detail').replaceChildren();
  }

  function review(id, decision) {
    const row = requests.get(id);
    if (!fresh || sending || reviewing || row?.status !== 'pending' || !remaining(row)) return;
    const allow = decision === 'approve';
    reviewing = { id, decision, snapshot: row.snapshot };
    $('review-title').textContent = allow ? '允许这次操作？' : '拒绝这次操作？';
    $('review-note').textContent = allow ? '确认后将立即执行。请核对操作对象和全部参数。' : '拒绝后，这次请求将失效。';
    $('review-detail').replaceChildren(details(row));
    $('confirm').textContent = allow ? '确认允许本次' : '确认拒绝';
    $('confirm').className = allow ? 'primary' : 'danger';
    $('confirm').disabled = true;
    tick();
    dialog.showModal();
    dialog.scrollTop = 0;
    // 防止误触时连续两次点击恰好落在确认按钮上。
    arm = setTimeout(() => { $('confirm').disabled = false; }, 500);
  }

  function formBusy(busy) {
    for (const id of ['login-button', 'pair', 'key']) $(id).disabled = busy;
  }

  function forget(message, error = false) {
    clearTimeout(poll);
    closeReview();
    session = null;
    loggedIn = fresh = sending = false;
    requests.clear();
    clocks = [];
    signature = '';
    $('list').replaceChildren();
    $('key').value = '';
    $('remember').checked = false;
    remember('');
    $('login').hidden = false;
    $('inbox').hidden = $('forget').hidden = $('login-help').hidden = true;
    formBusy(false);
    notice(message, error);
  }

  function schedule(s) {
    clearTimeout(poll);
    if (s === session && loggedIn && !document.hidden) poll = setTimeout(refresh, 4000);
  }

  async function refresh() {
    const s = session;
    if (!s || s.loading || sending) return;
    clearTimeout(poll);
    s.loading = true;
    $('refresh').disabled = true;
    const start = Date.now();
    try {
      const response = await request(endpoint, s.key);
      const data = readList(await response.text());
      if (session !== s || sending) return;
      if (!fresh) notice();
      update(data, start);
      if (!loggedIn) {
        loggedIn = true;
        remember($('remember').checked ? s.key : '');
        $('key').value = '';
        $('login').hidden = true;
        $('inbox').hidden = $('forget').hidden = false;
      }
    } catch (err) {
      if (session !== s || sending) return;
      if (err.cause === 401) {
        forget('手机配对码无效或已失效，请重新配对。', true);
        return;
      }
      fresh = false;
      closeReview();
      tick();
      let message = '暂时无法获取请求，请检查网络和服务状态。';
      if (err.cause === 403) message = '请求被拒绝，请通过控制台的同一地址访问。';
      if (err instanceof RangeError) message = '此浏览器无法准确显示全部参数，请更新浏览器后再核对。';
      notice(message, true);
      if (!loggedIn) {
        session = null;
        formBusy(false);
      }
    } finally {
      if (session === s) {
        s.loading = false;
        $('refresh').disabled = sending;
        schedule(s);
      }
    }
  }

  async function decide() {
    if (!reviewing || $('confirm').disabled || sending || !session) return;
    tick();
    if (!reviewing) return;
    const { id, decision } = reviewing;
    // 换用新对象，让之前启动、尚未返回的 GET 无法覆盖本次操作后的状态。
    const s = session = { key: session.key };
    clearTimeout(poll);
    sending = true;
    fresh = false;
    closeReview();
    tick();
    $('refresh').disabled = true;
    notice('正在提交，请稍候…');
    let message = decision === 'approve' ? '已允许，请查看执行结果。' : '已拒绝这次操作。';
    let error = false;
    try {
      await request(endpoint + '/' + encodeURIComponent(id), s.key, { decision });
    } catch (err) {
      if (session !== s) return;
      if (err.cause === 401) return forget('配对已失效，请重新配对。', true);
      error = true;
      message = [404, 409, 410].includes(err.cause)
        ? '此请求已处理或已过期，请查看最新状态。'
        : '未能确认提交结果，请先核对最新状态。系统不会自动重复提交。';
    }
    if (session !== s) return;
    sending = false;
    await refresh();
    if (session === s && fresh) notice(message, error);
  }

  function login(key) {
    if (!key || loggedIn || session) return;
    formBusy(true);
    $('login-help').hidden = true;
    notice('正在验证配对码…');
    session = { key };
    refresh();
  }

  async function pair() {
    if (session || $('pair').disabled) return;
    $('login-help').hidden = true;
    formBusy(true);
    notice('正在配对…');
    try {
      const admin = localStorage.getItem('token');
      if (!admin) throw new Error('Sign in', { cause: 401 });
      const response = await request('/admin/assistant/approve-pair', admin, {});
      const data = await response.json();
      if (typeof data.key !== 'string' || !data.key || data.key === admin) throw new Error('Invalid key');
      login(data.key);
    } catch (err) {
      formBusy(false);
      if ([401, 403].includes(err.cause)) {
        notice();
        $('login-help').hidden = false;
      } else {
        notice('无法配对，请检查服务是否已启用手机确认。', true);
      }
    }
  }

  function start() {
    const fragment = location.hash.slice(1);
    if (fragment) history.replaceState(null, '', location.pathname);
    if (window.self !== window.top) {
      formBusy(true);
      notice('请在独立的浏览器页面打开操作确认。', true);
      return;
    }
    $('secure').hidden = window.isSecureContext;
    $('manual').addEventListener('submit', event => {
      event.preventDefault();
      const key = $('key').value.trim();
      if (!key) return notice('请填写手机配对码。', true);
      login(key);
    });
    window.addEventListener('hashchange', () => {
      const next = location.hash.slice(1);
      history.replaceState(null, '', location.pathname);
      const code = new URLSearchParams(next.replace(/\+/g, '%2B')).get('key');
      if (code && !session && !$('pair').disabled) login(code);
    });
    $('pair').addEventListener('click', pair);
    $('forget').addEventListener('click', () => forget('已移除本机保存的配对码，其他设备不受影响。'));
    $('remember').addEventListener('change', () => {
      if (loggedIn) remember($('remember').checked ? session.key : '');
    });
    $('refresh').addEventListener('click', refresh);
    $('cancel').addEventListener('click', closeReview);
    $('confirm').addEventListener('click', decide);
    dialog.addEventListener('cancel', closeReview);
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        clearTimeout(poll);
        closeReview();
        fresh = false;
        tick();
      } else if (loggedIn) refresh();
    });
    window.addEventListener('storage', event => {
      if (loggedIn && (event.key === storage || event.key === null) && !event.newValue) {
        forget('本机已移除配对码。');
      }
    });
    setInterval(tick, 1000);
    const imported = new URLSearchParams(fragment.replace(/\+/g, '%2B')).get('key');
    if (imported) return login(imported);
    try {
      const saved = localStorage.getItem(storage);
      if (saved) {
        $('remember').checked = true;
        login(saved);
      }
    } catch { /* 禁用本机存储时仍可手动配对。 */ }
  }

  start();
})();
