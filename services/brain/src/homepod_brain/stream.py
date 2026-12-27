"""边说边送的接口：录音随用户说话送来，说完后送回回复计划和声音。消息格式见 DETAILS.md。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from aiohttp import WSMsgType, web

from . import admin, upstream
from .asr import Hearing
from .logs import event
from .models import ReplyPlan
from .service import Service
from .web import BadRequest, dump_json

log = logging.getLogger(__name__)


async def stream(request: web.Request) -> web.WebSocketResponse:
    socket = web.WebSocketResponse()
    await socket.prepare(request)
    try:
        await _listen(socket, request.app[admin.SERVICE])
    except BadRequest as exc:
        await _fail(socket, "bad_request", str(exc))
    except ConnectionResetError:
        event(log, logging.WARNING, "stream_dropped", stage="replying")
    except Exception:
        log.exception("stream_crashed")
        await _fail(socket, "internal_error", "服务内部错误")
    await socket.close()
    return socket


async def _listen(socket: web.WebSocketResponse, service: Service) -> None:
    start = await _receive(socket)
    if start is None:
        return
    if start.get("type") != "start":
        raise BadRequest("第一条消息要是 start")
    live = upstream.LiveRequest(start)
    if device := (start.get("context") or {}).get("device"):
        # HomePod 说话时被唤醒、又换了新连接：代理不会去停旧连接，靠这里停掉同一台设备还在说的那一轮
        service.interrupt(device)
    hearing = service.brain.recognizer.listen(live.channels)
    try:
        while message := await _receive(socket):
            match message.get("type"):
                case "audio":
                    packets = live.add(message)
                    if hearing:
                        hearing.feed(packets)
                case "end":
                    ended_at = time.monotonic()
                    if hearing:
                        hearing.finish()
                    await _reply(socket, service, live.finish(message), hearing, ended_at)
                    return
                case other:
                    raise BadRequest(f"不认识的消息：{other}")
        event(log, logging.INFO, "stream_dropped", stage="speaking", request_id=start.get("request_id"))
    finally:
        if hearing:
            hearing.close()


async def _reply(
    socket: web.WebSocketResponse,
    service: Service,
    body: dict[str, Any],
    hearing: Hearing | None,
    ended_at: float,
) -> None:
    """代理没等到计划就断开时，它会放行 Apple 的回复，这边没做完的就不能再做，否则设备会被控制两次。"""
    request, include_audio = upstream.parse(body)
    ready: asyncio.Future[tuple[ReplyPlan, bool]] = asyncio.get_running_loop().create_future()

    def on_ready(plan: ReplyPlan) -> None:
        if not ready.done():
            ready.set_result((plan, True))

    async def process() -> None:
        try:
            plan = await service.process(
                request, body, hearing, ended_at=ended_at, on_ready=on_ready if include_audio else None
            )
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise
        if not ready.done():
            ready.set_result((plan, False))

    async def send() -> None:
        plan, early = await ready
        async for message in upstream.render_live(plan, include_audio, early=early):
            if message["type"] == "done":
                await asyncio.wait({working})  # 被打断时它是取消掉的，照样发 done
            await socket.send_json(message, dumps=dump_json)

    working = asyncio.create_task(process())
    sending = asyncio.create_task(send())
    leaving = asyncio.create_task(_left(socket))
    try:
        done, _ = await asyncio.wait({sending, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if sending in done:
            sending.result()
        else:
            event(log, logging.WARNING, "stream_dropped", request_id=request.request_id)
            leaving.result()
    finally:
        for task in (sending, leaving, working):
            task.cancel()
        await asyncio.gather(sending, leaving, working, return_exceptions=True)


async def _left(socket: web.WebSocketResponse) -> None:
    while await _receive(socket):
        pass


async def _receive(socket: web.WebSocketResponse) -> dict[str, Any] | None:
    """断开和取消都返回 None。"""
    message = await socket.receive()
    if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
        return None
    try:
        body = json.loads(message.data)
    except ValueError as exc:
        raise BadRequest("消息不是合法的 JSON") from exc
    if not isinstance(body, dict) or "type" not in body:
        raise BadRequest("每条消息都要是带 type 的键值对")
    return None if body["type"] == "cancel" else body


async def _fail(socket: web.WebSocketResponse, code: str, message: str) -> None:
    if not socket.closed:
        await socket.send_json({"type": "error", "error": {"code": code, "message": message}}, dumps=dump_json)
