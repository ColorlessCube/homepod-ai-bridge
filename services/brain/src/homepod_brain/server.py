"""HTTP 服务：健康检查、上游代理用的接口、界面的网页、令牌和错误格式。界面用的接口在 admin.py。"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from . import admin, upstream
from .assistant.approvals import Approvals
from .audio import OPUS_RATE, to_pcm, to_wav
from .config import secret
from .logs import event
from .models import AudioClip, ReplyPlan
from .service import Service
from .settings import Settings
from .stream import stream
from .text import speakable
from .web import BadRequest, json_error, json_reply, read_json

log = logging.getLogger(__name__)
_APPROVALS = web.AppKey("approvals", Approvals)
_SETTINGS = web.AppKey("settings", Settings)
_CONSOLE = Path(__file__).with_name("console")


def create_app(settings: Settings) -> web.Application:
    server = settings.config.server
    app = web.Application(client_max_size=server.max_body_mb * 1024 * 1024, middlewares=[_errors_as_json, _check_token])
    app[_SETTINGS] = settings
    app.cleanup_ctx.append(_run_service)
    app.router.add_get("/healthz", _health)
    app.router.add_post("/v1/ask", _ask)
    app.router.add_post("/v1/process", _process)
    app.router.add_get("/v1/stream", stream)
    app.router.add_post("/v1/requests/{request_id}", _add_news)
    app.router.add_get("/v1/audio/{audio_id}", _audio)
    app.router.add_get("/", _console)
    if os.environ.get("ASS_MCP_URL") and secret(server.admin_token_env):
        # 独立的 256 位随机手机授权。服务重启时连同待确认操作一起失效。
        key = secrets.token_urlsafe(32)
        app[_APPROVALS] = Approvals(key)
        app[_APPROVALS].install(app)

        async def pair(request: web.Request) -> web.Response:
            if (
                request.headers.get("Origin") not in (None, f"{request.scheme}://{request.host}")
                or request.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                or request.query_string
                or request.content_type != "application/json"
                or request.content_length is None
                or request.content_length > 32
                or await read_json(request)
            ):
                raise web.HTTPForbidden()
            return web.json_response({"key": key}, headers={"Cache-Control": "no-store"})

        app.router.add_post("/admin/assistant/approve-pair", pair)
        app.router.add_get("/approve", _approval_page)
    app.router.add_get(r"/console/{file:[a-z]+\.(?:js|css)}", _console)
    if secret(server.admin_token_env):
        app.add_routes(admin.routes)
    return app


async def _run_service(app: web.Application):
    settings = app[_SETTINGS]
    # 局域网里的机器关机或睡眠时，不限制的话要等到各自的总时限才会换下一个来源
    connect_quickly = aiohttp.ClientTimeout(total=None, sock_connect=3)
    async with aiohttp.ClientSession(timeout=connect_quickly) as http:
        service = app[admin.SERVICE] = Service(settings, http)
        server = settings.config.server
        if service.assistant.ass_tools:
            service.assistant.ass_tools.kit.approvals = app.get(_APPROVALS)
        event(log, logging.INFO, "started", port=server.port, changed=settings.changes, **service.brain.status())
        if not secret(server.api_token_env):
            event(log, logging.WARNING, "no_api_token", missing=server.api_token_env)
        yield
        await service.close()


async def _health(request: web.Request) -> web.Response:
    return json_reply({"status": "ok", "capabilities": request.app[admin.SERVICE].brain.status()})


async def _approval_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(
        _CONSOLE / "approve.html",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'",
        },
    )


async def _console(request: web.Request) -> web.StreamResponse:
    """界面的网页。里面没有数据，不要令牌；每次都让浏览器核对有没有变，升级后不会新旧混用。"""
    file = _CONSOLE / request.match_info.get("file", "index.html")
    if not file.is_file():
        raise web.HTTPNotFound(reason="page not found")
    return web.FileResponse(file, headers={"Cache-Control": "no-cache"})


async def _ask(request: web.Request) -> web.Response:
    """Siri 快捷指令主动提交文本。只做问答，不做设备分流、录音留存或语音合成。"""

    def answer(text: str, status: int = 200) -> web.Response:
        response = json_reply({"text": text}, status)
        response.headers["Cache-Control"] = "no-store"
        return response

    token = secret("BRAIN_SHORTCUT_TOKEN")
    if not token:
        return answer("未启用快捷指令。", 503)
    auth = request.headers.get("Authorization", "")
    if not hmac.compare_digest(auth.encode(), f"Bearer {token}".encode()):
        return answer("请检查快捷指令的专用令牌。", 401)
    if request.content_type != "application/json" or (request.content_length or 0) > 16384:
        return answer("请使用简短的 JSON 文本。", 400)
    body = await read_json(request)
    text = body.get("text")
    if set(body) != {"text"} or not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
        return answer("请提供一段不超过两千字的问题。", 400)
    service = request.app[admin.SERVICE]
    if not service.assistant.ready:
        return answer("请先在语音助手控制台完成授权。", 503)
    try:
        async with asyncio.timeout(45):
            reply = await service.assistant.ask("shortcut", text.strip(), {"room": "快捷指令"})
    except TimeoutError:
        return answer("问答超时，请稍后再试。", 504)
    result = speakable(reply.text, service.settings.config.reply.max_chars)
    if reply.problem or not result:
        return answer("助手暂时无法回答，请检查授权或模型设置。", 502)
    return answer(result)


async def _process(request: web.Request) -> web.Response:
    body = await read_json(request)
    voice_request, include_audio = upstream.parse(body)
    return await _whole(await request.app[admin.SERVICE].process(voice_request, body), include_audio)


async def _add_news(request: web.Request) -> web.Response:
    body = await read_json(request)
    news, include_audio = upstream.parse_news(body)
    plan = await request.app[admin.SERVICE].add_news(request.match_info["request_id"], news, body)
    if plan is None:
        raise web.HTTPNotFound(reason="request not found")
    return await _whole(plan, include_audio)


async def _whole(plan: ReplyPlan, include_audio: bool) -> web.Response:
    if plan.audio:
        await plan.audio.done()
    return json_reply(upstream.render(plan, include_audio))


async def _audio(request: web.Request) -> web.Response:
    audio = request.app[admin.SERVICE].spoken.get(request.match_info["audio_id"])
    if audio is None:
        raise web.HTTPNotFound(reason="audio not found")
    await audio.done()
    match request.query.get("format", "ogg"):
        case "ogg":
            return web.Response(body=audio.ogg, content_type="audio/ogg")
        case "wav":
            pcm = await asyncio.to_thread(to_pcm, AudioClip("ogg", audio.ogg), OPUS_RATE)
            return web.Response(body=to_wav(pcm, OPUS_RATE), content_type="audio/wav")
        case "packets":
            return json_reply({"pre_skip": audio.pre_skip, "packets_base64": upstream.render_packets(audio.packets)})
        case _:
            raise BadRequest("format 只能是 ogg、wav 或 packets")


@web.middleware
async def _check_token(request: web.Request, handler: Any) -> web.StreamResponse:
    """管理令牌什么都能用；上游的令牌只能用 /v1/，看不到记录，也改不了设置。"""
    server = request.app[_SETTINGS].config.server
    admin_token, api_token = secret(server.admin_token_env), secret(server.api_token_env)
    if handler is _ask:
        # 快捷指令只能使用独立令牌，不能复用管理令牌或访问其他 /v1 接口。
        return await handler(request)
    if request.path.startswith("/admin/"):
        accepted = [admin_token]
    elif request.path.startswith("/v1/") and (api_token or request.app[admin.SERVICE].assistant.ass_tools):
        accepted = [api_token, admin_token]
    else:
        return await handler(request)
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").encode()
    if not any(token and hmac.compare_digest(given, token.encode()) for token in accepted):
        return json_error(401, "unauthorized", "令牌不对")
    return await handler(request)


@web.middleware
async def _errors_as_json(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except BadRequest as exc:
        return json_error(400, "bad_request", str(exc))
    except web.HTTPException as exc:
        return json_error(exc.status, "http_error", exc.reason)
    except Exception:
        log.exception("handler_crashed", extra={"fields": {"path": request.path}})
        return json_error(500, "internal_error", "服务内部错误")
