// 只模拟 OpenAI 的服务端，使用真实 Pi 生成请求，不允许测试联网。
import { Socket } from 'node:net';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';

Socket.prototype.connect = () => { throw new Error('offline test'); };
const local = async (url, init) => {
  const body = JSON.parse(init.body);
  writeFileSync(join(process.env.HOME, 'sent.json'), JSON.stringify({
    url: String(url),
    model: body.model,
    effort: body.reasoning?.effort ?? null,
    tools: body.tools?.length ?? 0,
    streaming: !!body.stream,
    authorized: new Headers(init.headers).get('authorization') === 'Bearer test-openai',
  }));
  const item = {id:'msg_test', type:'message', role:'assistant', content:[]};
  const text = '测试成功。';
  const part = {type:'output_text', text, annotations:[]};
  const events = [
    {type:'response.created', response:{id:'resp_test', model:body.model}},
    {type:'response.output_item.added', output_index:0, item},
    {type:'response.content_part.added', output_index:0, content_index:0, part:{...part,text:''}},
    {type:'response.output_text.delta', output_index:0, content_index:0, delta:text},
    {type:'response.output_item.done', output_index:0, item:{...item,content:[part],status:'completed'}},
    {type:'response.completed', response:{id:'resp_test', status:'completed', model:body.model}},
  ];
  return new Response(events.map(event => 'data: ' + JSON.stringify(event) + '\n\n').join(''),
    {headers:{'content-type':'text/event-stream'}});
};
Object.defineProperty(globalThis, 'fetch', {get: () => local, set() {}, configurable:true});
Object.defineProperty(globalThis, 'WebSocket', {get: () => undefined, set() {}, configurable:true});
