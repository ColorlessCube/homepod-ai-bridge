// 只模拟登录站点，设备码轮询、令牌交换、刷新及文件锁都由真实的 Pi SDK 执行。
import assert from 'node:assert/strict';
import { appendFileSync } from 'node:fs';
import { Socket } from 'node:net';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const record = event => appendFileSync(join(process.env.HOME, 'events'), event + '\n');
const rejectNetwork = () => {
  record('unexpected');
  throw new Error('Unexpected network request in OAuth test');
};
Socket.prototype.connect = rejectNetwork;


function issued(version, lifetime) {
  const payload = {'https://api.openai.com/auth': {chatgpt_account_id: 'test-account'}, version};
  const claim = Buffer.from(JSON.stringify(payload)).toString('base64');
  return Response.json({
    access_token: 'test.' + claim + '.signature',
    refresh_token: 'test-refresh-' + version,
    expires_in: lifetime,
  });
}

let pending = true;
globalThis.fetch = async (url, init) => {
  if (init?.method !== 'POST') rejectNetwork();
  switch (String(url)) {
    case 'https://auth.openai.com/api/accounts/deviceauth/usercode':
      assert.ok(JSON.parse(init.body).client_id);
      record('start');
      return Response.json({device_auth_id: 'private-test-id', user_code: 'ABCD-1234', interval: 0});
    case 'https://auth.openai.com/api/accounts/deviceauth/token':
      assert.deepEqual(JSON.parse(init.body), {device_auth_id: 'private-test-id', user_code: 'ABCD-1234'});
      if (pending) {
        pending = false;
        record('pending');
        return Response.json({}, {status: 403});
      }
      record('approved');
      return Response.json({authorization_code: 'private-test-code', code_verifier: 'private-test-verifier'});
    case 'https://auth.openai.com/oauth/token': {
      const form = new URLSearchParams(init.body);
      const grant = form.get('grant_type');
      if (grant === 'authorization_code') {
        assert.equal(form.get('code'), 'private-test-code');
        assert.equal(form.get('code_verifier'), 'private-test-verifier');
      } else if (grant === 'refresh_token') {
        assert.equal(form.get('refresh_token'), 'test-refresh-1');
        await sleep(100); // 让其他请求也有机会读到临期的 token。
      } else rejectNetwork();
      record(grant);
      if (process.env.FAIL_GRANT === grant) {
        return Response.json({error: 'invalid_grant', detail: 'private-test-error'}, {status: 400});
      }
      return grant === 'refresh_token' ? issued(2, 3600) : issued(1, 90);
    }
    case 'https://chatgpt.com/backend-api/codex/responses': {
      const headers = new Headers(init.headers);
      assert.equal(headers.get('chatgpt-account-id'), 'test-account');
      const bearer = headers.get('authorization');
      assert.ok(bearer.startsWith('Bearer test.'));
      assert.equal(JSON.parse(Buffer.from(bearer.split('.')[1], 'base64')).version, 2);
      if (process.env.EXPECT_MODEL) {
        // 新版 Codex 客户端会按运行时能力使用 zstd 压缩请求。
        const bytes = headers.get('content-encoding') === 'zstd'
          ? (await import('node:zlib')).zstdDecompressSync(init.body)
          : init.body;
        const body = JSON.parse(Buffer.from(bytes).toString('utf8'));
        assert.equal(body.model, process.env.EXPECT_MODEL);
        assert.equal(body.reasoning.effort, 'high');
      }
      record('codex_response');
      const item = {id:'msg_test', type:'message', role:'assistant', content:[]};
      const text = '测试成功。';
      const part = {type:'output_text', text, annotations:[]};
      const events = [
        {type:'response.created', response:{id:'resp_test', model:process.env.EXPECT_MODEL || 'gpt-6.2-sol'}},
        {type:'response.output_item.added', output_index:0, item},
        {type:'response.content_part.added', output_index:0, content_index:0, part:{...part,text:''}},
        {type:'response.output_text.delta', output_index:0, content_index:0, delta:text},
        {type:'response.output_item.done', output_index:0, item:{...item,content:[part],status:'completed'}},
        {type:'response.completed', response:{id:'resp_test', status:'completed', model:process.env.EXPECT_MODEL || 'gpt-6.2-sol'}},
      ];
      return new Response(events.map(event => 'data: ' + JSON.stringify(event) + '\n\n').join(''),
        {headers:{'content-type':'text/event-stream'}});
    }
    default:
      rejectNetwork();
  }
};

// Pi CLI 初始化时会重新挂载 HTTP 客户端。让两个入口在测试中始终保持离线。
const mockFetch = globalThis.fetch;
Object.defineProperty(globalThis, 'fetch', {get: () => mockFetch, set() {}, configurable:true});
Object.defineProperty(globalThis, 'WebSocket', {get: () => undefined, set() {}, configurable:true});
