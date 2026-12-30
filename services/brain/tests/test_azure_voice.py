"""Azure 备用合成测试只访问进程内的临时 HTTP 服务。"""

import asyncio
from contextlib import aclosing
from xml.etree import ElementTree as ET

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from homepod_brain.tts import azure

_VOICE = "zh-CN-XiaoxiaoNeural"
_KEY = "azure-fixture-key"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv("BRAIN_AZURE_TTS_ENABLED", "1")
    monkeypatch.setenv("AZURE_SPEECH_KEY", _KEY)
    monkeypatch.setenv("AZURE_SPEECH_REGION", "eastasia")
    monkeypatch.delenv("AZURE_SPEECH_KEY_FILE", raising=False)


@pytest.mark.parametrize(
    "name,value",
    [
        ("BRAIN_AZURE_TTS_ENABLED", None),
        ("BRAIN_AZURE_TTS_ENABLED", "true"),
        ("AZURE_SPEECH_REGION", None),
        ("AZURE_SPEECH_REGION", "eastasia.evil.test"),
        ("AZURE_SPEECH_REGION", "eastasia/v1"),
        ("AZURE_SPEECH_KEY", None),
        ("AZURE_SPEECH_KEY", "bad\r\nOther: x"),
    ],
)
def test_missing_or_bad_settings_disable_azure(monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    assert azure.configured(None, _VOICE, "+0%") is None


def test_wrong_voice_rate_or_disabled(monkeypatch):
    def must_not_read(name):
        pytest.fail("禁用时不应读取密钥")

    monkeypatch.setattr(azure, "secret", must_not_read)
    assert azure.configured(None, "en-US-JennyNeural", "+0%") is None
    assert azure.configured(None, _VOICE, '+0%"><break/>') is None
    monkeypatch.setenv("BRAIN_AZURE_TTS_ENABLED", "0")
    assert azure.configured(None, _VOICE, "+0%") is None


@pytest.fixture
async def endpoint(monkeypatch):
    seen = []
    state = {"status": 200, "kind": "application/octet-stream", "data": b"\x01\x00"}
    resume = asyncio.Event()

    async def accept(request):
        seen.append((request.headers, await request.text()))
        if state["status"] == 302:
            return web.Response(status=302, headers={"Location": "/redirected"})
        if state["data"] is not None:
            return web.Response(status=state["status"], content_type=state["kind"], body=state["data"])
        response = web.StreamResponse(headers={"Content-Type": "audio/pcm"})
        await response.prepare(request)
        await response.write(b"\x01\x00\xff")
        await resume.wait()
        await response.write(b"\xff\x02\x00")
        return response

    app = web.Application()
    app.router.add_post("/", accept)
    app.router.add_get("/redirected", accept)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(headers={"Authorization": "Bearer unrelated", "Cookie": "ambient=1"}) as client,
    ):
        original = aiohttp.ClientSession.post

        def local(session, url, **kwargs):
            state["url"] = url
            return original(session, server.make_url("/"), **kwargs)

        monkeypatch.setattr(aiohttp.ClientSession, "post", local)
        try:
            yield client, state, seen, resume
        finally:
            resume.set()


@pytest.mark.parametrize(
    "region,suffix",
    [
        ("southeastasia", "microsoft.com"),
        ("eastasia", "microsoft.com"),
        ("chinaeast2", "azure.cn"),
        ("chinanorth2", "azure.cn"),
        ("chinanorth3", "azure.cn"),
    ],
)
async def test_wired_request(endpoint, monkeypatch, tmp_path, region, suffix):
    client, state, seen, _ = endpoint
    monkeypatch.setenv("AZURE_SPEECH_REGION", region)
    monkeypatch.delenv("AZURE_SPEECH_KEY")
    key_file = tmp_path / "speech"
    key_file.write_text(_KEY + "\n")
    monkeypatch.setenv("AZURE_SPEECH_KEY_FILE", str(key_file))
    backend = azure.configured(client, _VOICE, "-6%")
    text = '一 & 二，</prosody><audio src="https://invalid.test"/>'
    samples = [p async for p in backend.synthesize(text)]
    assert len(samples) == 1 and samples[0].tolist() == [1]
    assert state["url"] == f"https://{region}.tts.speech.{suffix}/cognitiveservices/v1"
    [(headers, xml)] = seen
    assert headers["Ocp-Apim-Subscription-Key"] == _KEY and _KEY not in repr(backend)
    assert "Cookie" not in headers and "Authorization" not in headers
    assert headers["X-Microsoft-OutputFormat"] == "raw-48khz-16bit-mono-pcm"
    assert headers["Content-Type"] == "application/ssml+xml"
    root = ET.fromstring(xml)
    (voice,) = root
    assert voice.attrib["name"] == _VOICE
    (prosody,) = voice
    assert prosody.attrib["rate"] == "-6%" and prosody.text == text and not len(prosody)
    assert not client.closed


async def test_first_chunk_precedes_end_and_split_samples_are_joined(endpoint):
    client, state, _, resume = endpoint
    state["data"] = None
    voice = azure.configured(client, _VOICE, "+0%")
    async with asyncio.timeout(2), aclosing(voice.synthesize("你好")) as stream:
        try:
            first = await anext(stream)
            assert first.dtype == np.int16 and first.tolist() == [1]
        finally:
            resume.set()
        assert [n async for p in stream for n in p.tolist()] == [-1, 2]


@pytest.mark.parametrize(
    "status,kind,data",
    [
        (302, "audio/pcm", b""),
        (401, "text/plain", b"bad"),
        (429, "text/plain", b"retry"),
        (200, "text/html", b"invalid"),
        (200, "audio/pcm", b""),
        (200, "audio/pcm", b"\x00\x00"),
        (200, "audio/pcm", b"\x01\x02\x03"),
    ],
)
async def test_no_redirect_retry_or_invalid_audio(endpoint, status, kind, data):
    client, state, seen, _ = endpoint
    state.update(status=status, kind=kind, data=data)
    voice = azure.configured(client, _VOICE, "+0%")
    with pytest.raises(ValueError):
        _ = [p async for p in voice.synthesize("你好")]
    assert len(seen) == 1


async def test_transport_failures_redacted(monkeypatch):
    def fail(*args, **kwargs):
        raise aiohttp.ClientConnectionError(f"{_KEY} private text")

    monkeypatch.setattr(aiohttp.ClientSession, "post", fail)
    async with aiohttp.ClientSession() as client:
        voice = azure.configured(client, _VOICE, "+0%")
        with pytest.raises(ValueError) as caught:
            _ = [p async for p in voice.synthesize("private text")]
        assert _KEY not in str(caught.value) and "private text" not in str(caught.value)
        assert caught.value.__context__ is None
