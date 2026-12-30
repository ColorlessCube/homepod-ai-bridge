"""只用本机临时 WebSocket 验证 Realtime 的连接、音频和安全边界。"""

import asyncio
import base64
import json
from contextlib import aclosing
from types import SimpleNamespace

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from homepod_brain.tts import openai

_KEY = "openai-local-fixture"
_TEXT = "你好，请播放音乐。"
_DATA = np.arange(2400, dtype="<i2").tobytes()


@pytest.fixture
async def voice(monkeypatch):
    requests, opened, reached = [], [], []
    waiting, resume = asyncio.Event(), asyncio.Event()
    actions = []

    async def server(request):
        opened.append((request.headers.get("Authorization"), request.query.get("model")))
        if actions and actions[0] == "redirect":
            raise web.HTTPFound("/else")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "session.created"})
        async for frame in ws:
            requests.append(json.loads(frame.data))
            action = actions.pop(0) if actions else "ok"
            if action == "stale":
                await ws.close()
                break
            await ws.send_json({"type": "response.created"})
            if action == "error":
                await ws.send_json({"type": "error", "error": {"message": _TEXT + _KEY}})
                continue
            data = bytes(len(_DATA)) if action == "silent" else _DATA
            if action == "odd":
                data = data[:-1]
            for part in (data[:2401], data[2401:]):
                await ws.send_json({"type": "response.output_audio.delta", "delta": base64.b64encode(part).decode()})
                if action == "stall":
                    waiting.set()
                    await resume.wait()
                    return ws
                if action == "drop":
                    await ws.close()
                    return ws
            await ws.send_json(
                {"type": "response.done", "response": {"status": "failed" if action == "failed" else "completed"}}
            )
        return ws

    async def elsewhere(request):
        reached.append(True)
        return web.Response()

    app = web.Application()
    app.router.add_get("/realtime", server)
    app.router.add_get("/else", elsewhere)
    async with TestServer(app) as local, aiohttp.ClientSession(headers={"Authorization": "unrelated"}) as http:
        monkeypatch.setattr(openai, "_URL", str(local.make_url("/realtime")).replace("http://", "ws://"))
        config = SimpleNamespace(voices={"zh": "marin", "en": "cedar"}, model="gpt-realtime-2.1-mini", timeout_s=2)
        backend = openai.OpenAiTtsBackend(config, http, _KEY)
        try:
            yield SimpleNamespace(
                backend=backend,
                requests=requests,
                opened=opened,
                reached=reached,
                waiting=waiting,
                resume=resume,
                actions=actions,
            )
        finally:
            resume.set()
            await backend.close()
            assert not http.closed


async def audio(voice, language="zh"):
    async with asyncio.timeout(3), aclosing(voice.backend.synthesize(_TEXT, language)) as stream:
        return np.concatenate([pcm async for pcm in stream])


async def test_stream_and_reuse(voice):
    data = await audio(voice)
    assert data.dtype == np.int16 and data.shape == (4800,) and data.any()
    await audio(voice)
    assert voice.opened == [("Bearer " + _KEY, "gpt-realtime-2.1-mini")]
    assert len(voice.requests) == 2
    for r in voice.requests:
        assert r["type"] == "response.create"
        response = r["response"]
        assert response["conversation"] == "none"
        assert response["audio"]["output"] == {"voice": "marin", "format": {"type": "audio/pcm", "rate": 24000}}
        assert response["input"][0]["content"][0]["text"] == _TEXT
        assert _KEY not in str(response)
    await audio(voice, "en")
    assert len(voice.opened) == 2
    assert voice.requests[-1]["response"]["audio"]["output"]["voice"] == "cedar"


async def test_early_release_and_cancel(voice):
    voice.actions.append("stall")
    async with asyncio.timeout(2), aclosing(voice.backend.synthesize(_TEXT, "zh")) as stream:
        assert (await anext(stream)).any()
        await voice.waiting.wait()
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert voice.backend._ws is None and voice.backend._session is None
    voice.resume.set()
    await audio(voice)
    assert len(voice.opened) == 2


async def test_idle_close(voice, monkeypatch):
    monkeypatch.setattr(openai, "_IDLE", 0.025)
    closed = asyncio.Event()
    disconnect = voice.backend._disconnect

    async def notify():
        await disconnect()
        closed.set()

    await audio(voice)
    monkeypatch.setattr(voice.backend, "_disconnect", notify)
    async with asyncio.timeout(2):
        await closed.wait()
    assert voice.backend._ws is None and voice.backend._session is None
    await audio(voice)
    assert len(voice.opened) == 2


async def test_stale_only_before_response(voice):
    await audio(voice)
    voice.actions.extend(["stale", "ok", "drop"])
    await audio(voice)
    assert len(voice.opened) == 2
    with pytest.raises(ValueError, match="合成失败"):
        await audio(voice)
    assert len(voice.opened) == 2 and len(voice.requests) == 4


@pytest.mark.parametrize("action", ["redirect", "error", "silent", "failed", "odd"])
async def test_generic_errors_close_and_do_not_redirect(voice, action):
    voice.actions.append(action)
    with pytest.raises(ValueError, match="合成失败") as exc:
        await audio(voice)
    assert _KEY not in str(exc.value) and _TEXT not in str(exc.value)
    assert exc.value.__context__ is None
    assert not voice.reached
    assert len(voice.opened) == 1
    assert voice.backend._ws is None and voice.backend._session is None
