"""只替换画布、DOM 和网络，运行控制台真实的授权交互。"""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 Node.js")
def test_assistant_authorization_controls(tmp_path):
    console = Path(__file__).resolve().parents[1] / "src" / "homepod_brain" / "console"
    for module in ("api", "ui", "store", "services"):
        shutil.copy(console / f"{module}.js", tmp_path)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    (tmp_path / "field.js").write_text("export const createField = () => ({show() {}});")
    script = r"""
import assert from 'node:assert/strict';
const element = {querySelectorAll: () => [], addEventListener() {}, append() {}};
globalThis.document = {querySelector: () => element};
globalThis.localStorage = Object.freeze({token: 'test-admin'});
globalThis.confirm = () => true;
const {app, on, main} = await import('./ui.js');
const {now, patch} = await import('./store.js');
const {draw, load} = await import('./services.js');
const config = {assistant:{auth_mode:'api_key', model:'test-llm', oauth_model:'gpt-6.2-sol'}, reply:{}};
Object.assign(now, {config, defaults:config, draft:structuredClone(config), options:{assistant:{}}});
Object.assign(app, {page:'services', render:draw, fail(e) {throw e;}});
const pending = {status:'pending', user_code:'TEST-123', verification_uri:'https://auth.openai.com/codex/device'};
const out = {status:'signed_out'};
let state = out, polls = 0, unavailable = null;
globalThis.fetch = async (url, req) => {
  assert.equal(req.headers.Authorization, 'Bearer test-admin');
  if (url === 'admin/services') {
    const assistant = {id:'assistant', kind:'assistant', name:'助手', today:[], working:null, unavailable};
    return Response.json({services:[assistant]});
  }
  if (req.method === 'GET') { assert.equal(url, 'admin/assistant/oauth'); polls++; }
  else {
    assert.equal(req.method, 'POST');
    assert.equal(req.body, '{}');
    assert.match(url, /^admin\/assistant\/oauth\/(start|cancel|logout)$/);
    state = url.endsWith('/start') ? pending : out;
  }
  return Response.json(await state);
};
await load(); draw();
assert.match(main.innerHTML, /data-secret-key="ASSISTANT_TOKEN"/);
assert.equal(polls, 0);
const previous = now.draft.assistant;
now.draft.assistant = {...previous, base_url:'https://api.openai.com/v1', thinking:'high', model:'chat-latest'};
draw();
assert.match(main.innerHTML, /实际推理强度 medium/);
assert.match(main.innerHTML, /<option value="gpt-6.3-astra">/);
now.draft.assistant.model='gpt-4o-mini'; draw();
assert.match(main.innerHTML, /不发送推理强度/);
now.draft.assistant.model='gpt-5.4-pro'; draw();
assert.match(main.innerHTML, /工具调用可能超过/);
now.draft.assistant = previous; draw();
on.authMode('chatgpt_oauth');
await new Promise(setImmediate);
assert.match(main.innerHTML, /data-oauth="start"/);
assert.match(main.innerHTML, /data-cfg-path="assistant.oauth_model" value="gpt-6.2-sol"/);
assert.doesNotMatch(main.innerHTML, /ASSISTANT_TOKEN|assistant\.base_url|test-llm/);
assert.deepEqual(patch(), {assistant:{auth_mode:'chatgpt_oauth'}});
await on.oauth('start');
assert.match(main.innerHTML, /TEST-123/);
assert.match(main.innerHTML, /href="https:\/\/auth.openai.com\/codex\/device"/);
state = {...pending, verification_uri:'https://example.org/'};
await load(); draw();
assert.doesNotMatch(main.innerHTML, /TEST-123|example.org/);
let late;
state = new Promise(resolve => late = resolve);
const poll = load();
await on.oauth('cancel');
late(pending);
await poll; draw();
assert.doesNotMatch(main.innerHTML, /TEST-123/);
await on.oauth('start');
state = {status:'expired', message:'<img>'};
await load(); draw();
assert.match(main.innerHTML, /&lt;img&gt;/);
assert.doesNotMatch(main.innerHTML, /TEST-123/);
await on.oauth('start');
state = {status:'authorized', authorized:true};
await load(); draw();
assert.match(main.innerHTML, /data-oauth="logout"/);
assert.doesNotMatch(main.innerHTML, /TEST-123/);
const count = polls;
await load();
assert.equal(polls, count);
unavailable = '刷新异常';
state = {status:'error', authorized:true, message:'请重新登录'};
await load(); draw();
assert.equal(polls, count + 1);
assert.match(main.innerHTML, /请重新登录/);
assert.match(main.innerHTML, /data-oauth="start"/);
assert.match(main.innerHTML, /data-oauth="logout"/);
globalThis.confirm = () => false;
await on.oauth('logout');
assert.equal(state.authorized, true);
globalThis.confirm = () => true;
await on.oauth('logout');
assert.match(main.innerHTML, /data-oauth="start"/);
on.authMode('api_key');
assert.match(main.innerHTML, /test-llm/);
assert.deepEqual(patch(), {});
"""
    subprocess.run(["node", "--input-type=module", "-e", script], cwd=tmp_path, check=True, timeout=15)
