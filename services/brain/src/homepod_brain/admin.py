"""界面用的接口：读写设置与密钥、代理管理、只判断不执行、试听、请求记录、设备状态和控制、服务状态。"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import asdict
from typing import Any
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from . import secrets as secret_store
from . import upstream
from .assistant.oauth import ChatGPTAuth
from .assistant.tools import fetch_configured, search_configured
from .audio import OPUS_RATE, AudioError, to_pcm, to_wav
from .config import APPLE_SEND_UNAVAILABLE, Config, HttpTts, StreamingTts, secret
from .home import HomeUnreachable
from .logs import event
from .models import ActionResult, Category, Decision, ReplyMode, ReplyPlan
from .pipeline import Brain
from .records import Entry
from .service import Service
from .tts import build as build_speaker
from .tts.credentials import problem as voice_problem
from .tts.http import HttpTtsBackend
from .usage import Usage, explain
from .web import BadRequest, json_error, json_reply, read_json

log = logging.getLogger(__name__)
SERVICE = web.AppKey("service", Service)
routes = web.RouteTableDef()
_MAX_TEXTS = 50
_WAIT_FOR_CHANGE_S = 15
_PROXY_TIMEOUT = aiohttp.ClientTimeout(total=8)


@routes.get("/admin/settings")
async def _settings(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    settings = service.settings
    return json_reply(
        {
            "config": settings.config.model_dump(mode="json"),
            "defaults": settings.defaults.model_dump(mode="json"),
            "changes": settings.changes,
            "options": _options(settings.config, service.assistant.oauth),
            "secrets": secret_store.status(),
        }
    )


@routes.patch("/admin/settings")
async def _change_settings(request: web.Request) -> web.Response:
    try:
        await request.app[SERVICE].change_settings(await read_json(request))
    except OSError as exc:
        event(log, logging.ERROR, "settings_not_saved", error=exc.strerror)
        return json_error(500, "not_saved", "没有改动：设置存不下来，检查 data 目录能不能写")
    return await _settings(request)


@routes.patch("/admin/secrets")
async def _change_secrets(request: web.Request) -> web.Response:
    try:
        await request.app[SERVICE].change_secrets(await read_json(request))
    except OSError as exc:
        event(log, logging.ERROR, "secrets_not_saved", error=exc.strerror)
        return json_error(500, "not_saved", "没有改动：密钥存不下来，检查 data 目录能不能写")
    return await _settings(request)


def _oauth_reply(data: dict[str, Any]) -> web.Response:
    response = json_reply(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@routes.get("/admin/assistant/oauth")
async def _oauth_status(request: web.Request) -> web.Response:
    return _oauth_reply(request.app[SERVICE].assistant.oauth.status())


@routes.post("/admin/assistant/oauth/{action:start|cancel|logout}")
async def _oauth_action(request: web.Request) -> web.Response:
    if await read_json(request):
        raise BadRequest("设备码登录无需提交密钥或其他参数")
    assistant = request.app[SERVICE].assistant
    try:
        data = await assistant.oauth.action(request.match_info["action"], assistant.config.command)
    except OSError:
        return json_error(500, "oauth_storage", "无法更新本机授权，请检查数据目录的读写权限")
    return _oauth_reply(data)


@routes.post("/admin/try")
async def _try(request: web.Request) -> web.Response:
    body = await read_json(request)
    texts, ask_jev = body.get("texts"), body.get("ask_jev", True)
    if not isinstance(texts, list) or not all(isinstance(text, str) and text.strip() for text in texts):
        raise BadRequest("texts 要是一组不为空的句子")
    if not 0 < len(texts) <= _MAX_TEXTS or not isinstance(ask_jev, bool):
        raise BadRequest(f"一次最多 {_MAX_TEXTS} 句；ask_jev 只能是 true 或 false")
    brain = await _brain_with(request, body)
    return json_reply({"results": await asyncio.gather(*(_judge(brain, text, ask_jev) for text in texts))})


@routes.post("/admin/speak")
async def _speak(request: web.Request) -> web.Response:
    body = await read_json(request)
    if not isinstance(body.get("text"), str) or not body["text"].strip():
        raise BadRequest("缺少 text")
    service = request.app[SERVICE]
    changes = body.get("changes") or {}
    if not isinstance(changes, dict):
        raise BadRequest("changes 要是键值对")
    clean = {k: v for k, v in changes.items() if k != "secrets"}
    config = service.settings.with_patch(clean)[1] if clean else service.settings.config
    settings = config.tts
    # 试听只用指定的云通道，不接受草稿把第三方问答密钥改成直连凭据。
    if settings.order and isinstance(settings.backends[settings.order[0]], StreamingTts):
        item = settings.backends[settings.order[0]]
        if reason := voice_problem(item, service.settings.config.assistant):
            raise BadRequest(reason)
        settings = settings.model_copy(update={"order": settings.order[:1]})
    speaker = build_speaker(settings, service.http, OrderedDict(), service.usage, service.settings.config.assistant)
    try:
        audio = await speaker.say(body["text"])
        if audio:
            await audio.done()
        if audio is None or audio.cut:
            return json_error(502, "tts_unavailable", speaker.last_problem or "合成失败，或者没有配置合成")
        return web.Response(body=audio.ogg, content_type="audio/ogg", headers={"X-TTS-Backend": audio.backend})
    finally:
        await speaker.close()


@routes.get("/admin/voices/{source}/{voice}")
async def _voice(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    source = service.settings.config.tts.backends.get(request.match_info["source"])
    if not isinstance(source, HttpTts) or not source.voice_url:
        raise web.HTTPNotFound(reason="source not found")
    try:
        name = await HttpTtsBackend(source, service.http).voice_name(request.match_info["voice"])
    except Exception as exc:
        return json_error(502, "voice_unknown", f"{source.name} {explain(exc)}")
    if name is None:
        return json_error(404, "voice_not_found", "没有这个编号的声音")
    return json_reply({"name": name})


@routes.get("/admin/requests")
async def _requests(request: web.Request) -> web.Response:
    query = request.query
    try:
        before, limit = int(query["before"]) if "before" in query else None, int(query.get("limit", 50))
        seen = int(query["changed_after"]) if "changed_after" in query else None
    except ValueError:
        raise BadRequest("before、limit 和 changed_after 要是整数") from None
    if not 0 < limit <= 200:
        raise BadRequest("limit 要在 1 到 200 之间")
    service = request.app[SERVICE]
    if service.records is None:
        return json_reply({"enabled": False, "requests": [], "version": service.version})
    if seen is not None:
        await service.changed_after(seen, _WAIT_FOR_CHANGE_S)
    version = service.version
    found = await asyncio.to_thread(service.records.list, query.get("outcome"), query.get("matched"), before, limit)
    return json_reply({"enabled": True, "requests": found, "version": version})


@routes.get("/admin/requests/{id:\\d+}")
async def _request(request: web.Request) -> web.Response:
    entry = await _entry(request)
    audio = {
        "heard": "audio" in entry.request,
        "siri": bool(_siri(entry).get("audio")),
        "reply": entry.reply is not None,
    }
    siri = {name: _siri(entry).get(name) for name in ("transcript", "reply_text", "summary")}
    return json_reply({"id": entry.id, "outcome": entry.outcome, "plan": entry.plan, "siri": siri, "audio": audio})


@routes.get("/admin/requests/{id:\\d+}/request")
async def _original_request(request: web.Request) -> web.Response:
    return json_reply((await _entry(request)).request)


@routes.get("/admin/requests/{id:\\d+}/audio/{which:heard|siri|reply}")
async def _request_audio(request: web.Request) -> web.Response:
    entry, which = await _entry(request), request.match_info["which"]
    if which == "reply" and entry.reply:
        return web.Response(body=entry.reply, content_type="audio/ogg")
    audio = {"heard": entry.request, "siri": _siri(entry), "reply": {}}[which].get("audio")
    if not audio:
        raise web.HTTPNotFound(reason="audio not found")
    try:
        pcm = await asyncio.to_thread(to_pcm, upstream.parse_clip(audio), OPUS_RATE)
    except AudioError as exc:
        return json_error(422, "bad_audio", str(exc))
    return web.Response(body=to_wav(pcm, OPUS_RATE), content_type="audio/wav")


@routes.get("/admin/entities")
async def _entities(request: web.Request) -> web.Response:
    home = request.app[SERVICE].brain.home
    if home is None:
        return json_reply({"configured": False, "entities": []})
    try:
        entities = await home.entities()
    except HomeUnreachable as exc:
        return json_error(502, f"home_assistant_{exc}", "取不到 Home Assistant 的设备列表")
    return json_reply({"configured": True, "entities": [asdict(entity) for entity in entities]})


@routes.post("/admin/control")
async def _control(request: web.Request) -> web.Response:
    body = await read_json(request)
    fields = [body.get(name) for name in ("id", "device", "action")]
    if not all(isinstance(value, str) and 0 < len(value) <= 64 for value in fields):
        raise BadRequest("要有 id、device、action；id 由界面每次操作新生成，重发时用同一个")
    return json_reply(asdict(await request.app[SERVICE].control(*fields)))


@routes.get("/admin/services")
async def _services(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    config = service.settings.config
    groups = [("asr", config.asr.backends, config.asr.order), ("tts", config.tts.backends, config.tts.order)]
    items = [
        (
            f"{kind}.{key}",
            kind,
            item.name or key,
            key in in_use,
            _no_address(item) or voice_problem(item, config.assistant),
            _missing_token(item),
        )
        for kind, sources, in_use in groups
        for key, item in sources.items()
        if item.type not in ("test", "mock") or key in in_use
    ]
    search_prob = None if search_configured(config.assistant) else _search_problem(config)
    fetch_prob = None if fetch_configured(config.assistant) else _fetch_problem(config)
    assistant_prob = _assistant_problem(config, service.assistant.oauth)
    for key, name, problem in (
        ("jev", "Jev", _jev_problem(config)),
        ("assistant", config.assistant.name, assistant_prob),
        ("assistant.web_search", "联网搜索", assistant_prob or search_prob),
        ("assistant.web_fetch", "读网页", assistant_prob or fetch_prob),
        ("home_assistant", "Home Assistant", _home_problem(config)),
    ):
        items.append((key, key.split(".")[0], name, problem is None, problem, None))
    if service.assistant.ass_tools:
        for key, label in service.assistant.ass_tools.labels().items():
            items.append((f"assistant.{key}", "assistant", label, not assistant_prob, assistant_prob, None))
    return json_reply({"services": [_service_status(service.usage, *item) for item in items]})


# ---- Proxy 管理转发（统一入口，前端无需直连代理端口） ----


async def _proxy_call(
    request: web.Request,
    method: str,
    path: str,
    body: Any | None = None,
    query: dict[str, str] | None = None,
) -> tuple[int, Any]:
    service = request.app[SERVICE]
    link = service.settings.config.proxy
    if not link.url:
        return 503, {"error": {"code": "proxy_unconfigured", "message": "未配置代理管理地址"}}
    url = f"{link.url}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    token = secret(link.token_env)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with service.http.request(method, url, json=body, headers=headers, timeout=_PROXY_TIMEOUT) as resp:
            data = await resp.json(content_type=None)
            return resp.status, data
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        return 502, {"error": {"code": "proxy_unreachable", "message": f"连不上代理服务：{explain(exc)}"}}


@routes.get("/admin/proxy/overview")
async def _proxy_overview(request: web.Request) -> web.Response:
    link = request.app[SERVICE].settings.config.proxy
    if not link.url:
        return json_reply({"configured": False, "online": False})
    health_s, health = await _proxy_call(request, "GET", "/healthz")
    if health_s != 200:
        return json_reply({"configured": True, "online": False, "error": health})
    (b_s, bridge), (d_s, devices), (p_s, policy), (s_s, sessions), (t_s, templates) = await asyncio.gather(
        _proxy_call(request, "GET", "/v1/bridge"),
        _proxy_call(request, "GET", "/v1/devices"),
        _proxy_call(request, "GET", "/v1/policy"),
        _proxy_call(request, "GET", "/v1/sessions", query={"limit": "20"}),
        _proxy_call(request, "GET", "/v1/homekit/templates"),
    )
    if any(code != 200 for code in (b_s, d_s, p_s, s_s)):
        return json_reply(
            {"configured": True, "online": False, "health": health, "error": bridge if b_s != 200 else policy}
        )
    return json_reply(
        {
            "configured": True,
            "online": True,
            "health": health,
            "bridge": bridge,
            "devices": devices,
            "policy": policy,
            "sessions": sessions.get("sessions", []),
            "templates": templates.get("templates", []) if t_s == 200 else [],
        }
    )


@routes.put("/admin/proxy/bridge")
async def _proxy_bridge_update(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "PUT", "/v1/bridge", await read_json(request))
    return json_reply(data, status=status)


@routes.put("/admin/proxy/devices/label")
async def _proxy_device_label(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "PUT", "/v1/devices/label", await read_json(request))
    return json_reply(data, status=status)


@routes.put("/admin/proxy/policy")
async def _proxy_policy_update(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "PUT", "/v1/policy", await read_json(request))
    return json_reply(data, status=status)


@routes.post("/admin/proxy/policy/reload")
async def _proxy_policy_reload(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "POST", "/v1/policy/reload")
    return json_reply(data, status=status)


@routes.get("/admin/proxy/sessions/{session_id}/events")
async def _proxy_session_events(request: web.Request) -> web.Response:
    session_id = request.match_info["session_id"]
    query = {k: v for k, v in request.query.items() if k in ("direction", "type", "offset", "limit")}
    status, data = await _proxy_call(request, "GET", f"/v1/sessions/{session_id}/events", query=query)
    return json_reply(data, status=status)


@routes.post("/admin/proxy/homekit/templates/extract")
async def _proxy_template_extract(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "POST", "/v1/homekit/templates/extract", await read_json(request))
    return json_reply(data, status=status)


@routes.delete("/admin/proxy/homekit/templates")
async def _proxy_template_delete(request: web.Request) -> web.Response:
    status, data = await _proxy_call(request, "DELETE", "/v1/homekit/templates", await read_json(request))
    return json_reply(data, status=status)


def _service_status(
    usage: Usage, key: str, kind: str, name: str, in_use: bool, unavailable: str | None, missing_token: str | None
) -> dict[str, Any]:
    history = usage.history(key)
    last = history.calls[-1] if history.calls else None
    return {
        "id": key,
        "kind": kind,
        "name": name,
        "in_use": in_use,
        "unavailable": unavailable,
        "missing_token": missing_token,
        "working": last.problem is None if last and not unavailable else None,
        "last_ok": history.last_ok and history.last_ok.at,
        "last_problem": history.last_problem and asdict(history.last_problem),
        "today": [{"at": call.at, "ms": call.ms, "ok": call.problem is None} for call in usage.today(key)],
    }


async def _brain_with(request: web.Request, body: dict[str, Any]) -> Brain:
    service, changes = request.app[SERVICE], body.get("changes")
    if not changes:
        return service.brain
    if not isinstance(changes, dict):
        raise BadRequest("changes 要是键值对")
    clean = {k: v for k, v in changes.items() if k != "secrets"}
    if not clean:
        return service.brain
    _, config = service.settings.with_patch(clean)
    return await asyncio.to_thread(service.new_brain, config)


async def _judge(brain: Brain, text: str, ask_jev: bool) -> dict[str, Any]:
    plan = ReplyPlan("", "", ReplyMode.PASSTHROUGH)
    decision = await brain.decide(text, plan, ask_jev)
    return {
        "text": text,
        **upstream.render_decision(decision),
        "commands": [
            {
                "device": command.device_id,
                "device_name": command.device_name,
                "action": command.action,
                "entity_id": command.entity_id,
                "service": command.service,
                "reply_text": brain.planner.action_text(ActionResult(command, ok=True)),
            }
            for command in decision.commands
        ],
        "handled_by": _handlers(brain, decision),
        "degraded": plan.degraded,
        "steps": [asdict(step) for step in plan.steps],
    }


def _handlers(brain: Brain, decision: Decision) -> list[str]:
    match decision.category:
        case Category.PASS_TO_SIRI:
            return ["siri"]
        case Category.LOCAL_HOME_CONTROL:
            if decision.commands and all(command.homekit_action for command in decision.commands):
                return ["homepod"]
            return ["home_assistant"] if brain.home else ["siri"]
        case _:
            return ["assistant"] if brain.assistant.ready else ["siri"]


async def _entry(request: web.Request) -> Entry:
    records = request.app[SERVICE].records
    entry = await asyncio.to_thread(records.get, int(request.match_info["id"])) if records else None
    if entry is None:
        raise web.HTTPNotFound(reason="record not found")
    return entry


def _siri(entry: Entry) -> dict[str, Any]:
    return entry.siri or entry.request.get("siri") or {}


def _options(config: Config, oauth: ChatGPTAuth) -> dict[str, Any]:
    def sources(items: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "value": key,
                "name": item.name or key,
                "unavailable": _no_address(item) or voice_problem(item, config.assistant),
                "missing_token": _missing_token(item),
            }
            for key, item in items.items()
            if item.type not in ("test", "mock") or key in in_use
        ]

    in_use = {*config.asr.order, *config.tts.order}
    return {
        "asr": sources(config.asr.backends),
        "tts": sources(config.tts.backends),
        "assistant": {"unavailable": _assistant_problem(config, oauth)},
        "jev": {"unavailable": _jev_problem(config)},
        "home_assistant": {"unavailable": _home_problem(config)},
        "proxy": {"configured": bool(config.proxy.url)},
        "apple_send": [
            {"value": value, "unavailable": APPLE_SEND_UNAVAILABLE.get(value)}
            for value in ("simultaneous", *APPLE_SEND_UNAVAILABLE)
        ],
    }


def _no_address(item: Any) -> str | None:
    return None if getattr(item, "url", None) != "" else "没有设置地址"


def _missing_token(item: Any) -> str | None:
    token = getattr(item, "token_env", None)
    return token if token and not secret(token) else None


def _assistant_problem(config: Config, oauth: ChatGPTAuth) -> str | None:
    assistant = config.assistant
    if not assistant.enabled:
        return "已关闭"
    if assistant.use_oauth:
        if not oauth.authorized:
            return "请登录 ChatGPT"
        return "请检查 ChatGPT 授权" if oauth.refresh_failed else None
    if not assistant.base_url:
        return "没有设置地址"
    if not assistant.model:
        return "没有设置模型"
    return None if secret(assistant.token_env) else f"没有设置 {assistant.token_env}"


def _search_problem(config: Config) -> str | None:
    s = config.assistant.search
    if not s.url:
        return "没有设置地址"
    if s.provider in ("tavily", "brave") and not (secret(s.token_env) or config.assistant.api_key):
        return f"没有设置 {s.token_env}"
    return None


def _fetch_problem(config: Config) -> str | None:
    f = config.assistant.fetch
    if f.provider == "direct":
        return None if f.enabled else "已关闭"
    return None if f.url else "没有设置地址"


def _jev_problem(config: Config) -> str | None:
    jev = config.jev
    if not jev.url:
        return "没有设置地址"
    if not jev.model:
        return "没有设置模型"
    return None if secret(jev.token_env) else f"没有设置 {jev.token_env}"


def _home_problem(config: Config) -> str | None:
    home = config.home_assistant
    if home.backend == "mock":
        return None
    if not home.url:
        return "没有设置地址"
    return None if secret(home.token_env) else f"没有设置 {home.token_env}"
