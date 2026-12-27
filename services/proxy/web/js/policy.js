// 策略的本地语义：校验、主机匹配、带行号的 JSON 解析、变更对比。规则以服务端约定为准。

export const ACTIONS = { intercept: '解密', passthrough: '透传', block: '屏蔽' };
export const TLS = { boringfail: 'BoringFail', mitmproxy: 'mitmproxy' };
export const PROTOCOLS = { ace: 'ACE', http: 'HTTP' };
const RULE_KEYS = ['name', 'description', 'host', 'action', 'tls', 'protocol'];

export const normalizeHost = (h) => h.trim().toLowerCase().replace(/^[a-z]+:\/\//, '').replace(/[/:?#].*$/, '').replace(/\.+$/, '');

// 服务端用 Python 的正则：这里只转换两种写法不同但含义相同的语法
export function compileHost(src) {
  return new RegExp(src.replace(/^\(\?i\)/, '').replace(/\(\?P</g, '(?<'), 'i');
}

export function hostError(src) {
  if (typeof src !== 'string' || !src) return '主机正则不能为空';
  try { compileHost(src); return null; } catch (e) {
    const m = String(e.message).toLowerCase();
    if (m.includes('unterminated group')) return '正则缺少右括号';
    if (m.includes('unmatched')) return '正则多了一个右括号';
    if (m.includes('unterminated character class')) return '正则缺少右方括号';
    if (m.includes('nothing to repeat')) return '正则里的重复符号前没有内容';
    if (m.includes('\\ at end')) return '正则以反斜杠结尾，不完整';
    if (m.includes('range out of order')) return '正则里的字符范围顺序颠倒';
    return '不是合法的正则';
  }
}

export function testHost(policy, input) {
  const host = normalizeHost(input);
  if (!host) return null;
  const rules = policy.rules ?? [];
  for (let i = 0; i < rules.length; i++) {
    if (hostError(rules[i].host)) continue;
    if (compileHost(rules[i].host).test(host)) return { host, index: i, action: rules[i].action, rule: rules[i] };
  }
  return { host, index: -1, action: policy.default?.action ?? 'passthrough', rule: null };
}

// 返回 [{ path, message, server }]；server 与真实服务的错误说法一致
export function validatePolicy(p) {
  const out = [];
  const bad = (path, message, server) => out.push({ path, message, server });
  const isObj = (v) => v && typeof v === 'object' && !Array.isArray(v);
  if (!isObj(p)) { bad([], '策略必须是一个对象', 'policy must be an object'); return out; }
  for (const k of Object.keys(p)) if (!['version', 'default', 'rules'].includes(k)) bad([k], `不认识的字段 ${k}`, `policy has unknown keys: ['${k}']`);
  if (p.version !== 1) bad(['version'], 'version 必须是数字 1', 'policy.version must be 1');
  if (!isObj(p.default)) bad(['default'], '缺少默认动作 default', 'policy.default must be an object');
  else {
    if (!['passthrough', 'block'].includes(p.default.action)) bad(['default', 'action'], '默认动作只能是 passthrough 或 block', 'policy.default.action must be passthrough or block');
    for (const k of Object.keys(p.default)) if (k !== 'action') bad(['default', k], `默认动作里不能有 ${k}`, `policy.default has unknown keys: ['${k}']`);
  }
  if (p.rules !== undefined && !Array.isArray(p.rules)) { bad(['rules'], 'rules 必须是数组', 'policy.rules must be a list'); return out; }
  (p.rules ?? []).forEach((r, i) => {
    const at = (k) => ['rules', i, ...(k ? [k] : [])], sv = `rules[${i}]`;
    if (!isObj(r)) { bad(at(), '规则必须是对象', `${sv} must be an object`); return; }
    for (const k of Object.keys(r)) if (!RULE_KEYS.includes(k)) bad(at(k), `不认识的字段 ${k}`, `${sv} has unknown keys: ['${k}']`);
    if (r.name !== undefined && (typeof r.name !== 'string' || !r.name.trim())) bad(at('name'), '名称不能为空', `${sv}.name must be a non-empty string`);
    if (r.description !== undefined && typeof r.description !== 'string') bad(at('description'), '描述必须是文字', `${sv}.description must be a string`);
    const he = hostError(r.host);
    if (he) bad(at(r.host === undefined ? null : 'host'), he, `${sv}.host is not a valid regex`);
    if (!Object.hasOwn(ACTIONS, r.action)) bad(at(r.action === undefined ? null : 'action'), 'action 只能是 intercept、passthrough 或 block', `${sv}.action is invalid`);
    for (const [k, set] of [['tls', TLS], ['protocol', PROTOCOLS]]) {
      if (r[k] === undefined) continue;
      if (r.action !== 'intercept') bad(at(k), `只有解密规则能设置 ${k}`, `${sv}.${k} is only allowed for intercept`);
      else if (!Object.hasOwn(set, r[k])) bad(at(k), `${k} 只能是 ${Object.keys(set).join(' 或 ')}`, `${sv}.${k} is invalid`);
    }
  });
  return out;
}

// 与服务端保存后的结果相同：补齐规则名与解密规则的默认值，去掉空描述
export function canonicalPolicy(p) {
  return {
    version: 1,
    default: { action: p.default.action },
    rules: (p.rules ?? []).map((r, i) => {
      const o = { name: r.name ?? `rule-${i + 1}` };
      if (r.description) o.description = r.description;
      o.host = r.host; o.action = r.action;
      if (r.action === 'intercept') { o.tls = r.tls ?? 'mitmproxy'; o.protocol = r.protocol ?? 'http'; }
      return o;
    }),
  };
}

export const printPolicy = (p) => JSON.stringify(p, null, 2);

// 自带解析器：出错给出行列和中文说明，成功给出每个字段所在的行
export function parseJson(text) {
  let i = 0;
  const lines = new Map();
  const pos = (at) => {
    const before = text.slice(0, at);
    const line = before.split('\n').length;
    return { line, col: at - before.lastIndexOf('\n') };
  };
  const fail = (message, at = i) => { throw Object.assign(new Error(message), { at }); };
  const ws = () => { while (i < text.length && ' \t\r\n'.includes(text[i])) i++; };
  const mark = (path, from, to) => lines.set(path.join('/'), [pos(from).line, pos(to).line]);
  function str() {
    const start = i++;
    while (i < text.length && text[i] !== '"') {
      if (text[i] === '\n') fail('字符串缺少右引号', start);
      if (text[i] === '\\') i++;
      i++;
    }
    if (i >= text.length) fail('字符串缺少右引号', start);
    i++;
    try { return JSON.parse(text.slice(start, i)); } catch { fail('字符串里有无效的转义，反斜杠要写成两个', start); }
  }
  function value(path) {
    ws();
    const from = i, c = text[i];
    let v;
    if (c === undefined) fail('内容不完整');
    if (c === '{') {
      i++; v = {}; ws();
      if (text[i] === '}') i++;
      else for (;;) {
        ws();
        if (text[i] !== '"') fail(text[i] === '}' ? '最后一项后面多了逗号' : '这里应该是带双引号的字段名');
        const keyAt = i, k = str();
        if (Object.hasOwn(v, k)) fail(`字段 ${k} 重复`, keyAt);
        ws();
        if (text[i] !== ':') fail('字段名后面缺少冒号');
        i++;
        v[k] = value([...path, k]);
        mark([...path, k], keyAt, i - 1);
        ws();
        if (text[i] === ',') { i++; continue; }
        if (text[i] === '}') { i++; break; }
        fail(text[i] === undefined ? '缺少右花括号' : '这里缺少逗号或右花括号');
      }
    } else if (c === '[') {
      i++; v = []; ws();
      if (text[i] === ']') i++;
      else for (;;) {
        ws();
        if (text[i] === ']') fail('最后一项后面多了逗号');
        const at = i;
        v.push(value([...path, v.length]));
        mark([...path, v.length - 1], at, i - 1);
        ws();
        if (text[i] === ',') { i++; continue; }
        if (text[i] === ']') { i++; break; }
        fail(text[i] === undefined ? '缺少右方括号' : '这里缺少逗号或右方括号');
      }
    } else if (c === '"') v = str();
    else {
      const m = /^(?:-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)(?![\w.])/.exec(text.slice(i));
      if (!m) fail('这里不是有效的值');
      i += m[0].length;
      v = JSON.parse(m[0]);
    }
    return v;
  }
  try {
    const v = value([]);
    ws();
    if (i < text.length) fail('结尾之后还有多余内容');
    return { value: v, lines };
  } catch (e) {
    if (e.at === undefined) throw e;
    return { error: { message: e.message, ...pos(e.at) }, lines };
  }
}

// 规则没有编号，编辑时用本地 id 跟踪同一条规则
let nextId = 1;
export const newId = () => nextId++;
export const stripId = ({ id, ...r }) => r;
export function withIds(rules, prev = []) {
  const free = [...prev];
  const take = (f) => { const k = free.findIndex(f); return k < 0 ? null : free.splice(k, 1)[0].id; };
  const ids = rules.map((r) => take((p) => p.name === r.name && p.host === r.host));
  return rules.map((r, i) => ({ id: ids[i] ?? take((p) => p.name === r.name || p.host === r.host) ?? newId(), ...r }));
}

export function diffPolicy(saved, draft) {
  const out = [];
  const old = new Map(saved.rules.map((r) => [r.id, r])), cur = new Set(draft.rules.map((r) => r.id));
  const label = (r) => r.name || '未命名规则';
  for (const r of saved.rules) if (!cur.has(r.id)) out.push(`删除 ${label(r)}`);
  const canon = (r) => JSON.stringify(canonicalPolicy({ default: {}, rules: [stripId(r)] }).rules[0]);
  for (const r of draft.rules) {
    if (!old.has(r.id)) out.push(`新增 ${label(r)}`);
    else if (canon(old.get(r.id)) !== canon(r)) out.push(`修改 ${label(r)}`);
  }
  const a = saved.rules.filter((r) => cur.has(r.id)).map((r) => r.id), b = draft.rules.filter((r) => old.has(r.id)).map((r) => r.id);
  if (a.join() !== b.join()) out.push('调整顺序');
  if (saved.default.action !== draft.default.action) out.push(`默认动作改为${ACTIONS[draft.default.action]}`);
  return out;
}
