"""替身模型：按 OpenAI 对话接口的流式格式回放写好的回答，给真的 Pi 用。网页验收也用它。

script 拿到这次请求的内容，返回要回放的几步：
("text", 文字)、("tool", 工具名, 参数)、("sleep", 秒)、("wait", asyncio.Event)。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any

from aiohttp import web

Step = tuple[Any, ...]


class FakeModel:
    def __init__(self, script: Callable[[dict[str, Any]], list[Step]]) -> None:
        self.script = script
        self.requests: list[dict[str, Any]] = []

    async def answer(self, request: web.Request) -> web.StreamResponse:
        if request.path.endswith("/models"):
            return web.json_response({"data": []})
        body = await request.json()
        self.requests.append(body)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        finish = "stop"
        for number, step in enumerate(self.script(body)):
            match step:
                case ("sleep", seconds):
                    await asyncio.sleep(seconds)
                    continue
                case ("wait", event):
                    await event.wait()
                    continue
                case ("text", text):
                    delta: dict[str, Any] = {"content": text}
                case ("tool", name, args):
                    call = {"index": 0, "id": f"call_{len(self.requests)}_{number}", "type": "function"}
                    delta = {"tool_calls": [call | {"function": {"name": name, "arguments": json.dumps(args)}}]}
                    finish = "tool_calls"
            await _send(response, {"role": "assistant", **delta}, None)
        await _send(response, {}, finish)
        await response.write(b"data: [DONE]\n\n")
        return response


def asked(body: dict[str, Any], back: int = 1) -> str:
    """倒数第 back 句用户说的话，去掉助手收到时前面的时间和房间。"""
    content = [m for m in body["messages"] if m["role"] == "user"][-back]["content"]
    text = content if isinstance(content, str) else "".join(part.get("text", "") for part in content)
    return re.sub(r"^\[[^\]]*\] ", "", text)


def answered_tool(body: dict[str, Any]) -> str | None:
    """最后一条是工具结果时，返回它的内容。"""
    last = body["messages"][-1]
    if last["role"] != "tool":
        return None
    content = last["content"]
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content)


async def _send(response: web.StreamResponse, delta: dict[str, Any], finish: str | None) -> None:
    chunk = {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "fake",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    await response.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
