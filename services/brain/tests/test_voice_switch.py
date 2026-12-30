"""两种云服务的配置、试听、热切换、降级和认证边界。全程使用假的凭据与合成器。"""

import asyncio

import numpy as np
import pytest

from homepod_brain import tts
from homepod_brain.admin import SERVICE
from homepod_brain.tts.credentials import VoiceProblem


@pytest.fixture
def events(monkeypatch):
    calls = []

    class Voice:
        def __init__(self, config, *args):
            self.cfg = config
            self.key = args[-1]

        async def synthesize(self, text, language):
            calls.append((self.cfg.type, self.cfg.voices[language], self.key))
            if text == "失败":
                raise VoiceProblem("云服务暂不可用")
            yield np.full(9600, 2100, np.int16)
            if text == "中断":
                raise VoiceProblem("中断")

        async def close(self):
            calls.append(("close", self.cfg.type))

    monkeypatch.setattr(tts, "OpenAiTtsBackend", Voice)
    monkeypatch.setattr(tts, "GoogleTtsBackend", Voice)
    return calls


async def opts(c):
    settings = await (await c.get("/admin/settings")).json()
    services = (await (await c.get("/admin/services")).json())["services"]
    for item in settings["options"]["tts"]:
        s = next(v for v in services if v["id"] == "tts." + item["value"])
        assert item["unavailable"] == s["unavailable"]
    return {item["value"]: item["unavailable"] for item in settings["options"]["tts"]}


@pytest.mark.parametrize(
    "mode,url",
    [
        ("chatgpt_oauth", "https://api.openai.com/v1"),
        ("api_key", "https://api.openai.com.other.test/v1"),
        ("api_key", "https://example.com/v1"),
    ],
)
async def test_no_gateway_or_oauth_token_reuse(console, events, monkeypatch, mode, url):
    monkeypatch.setenv("ASSISTANT_AUTH_MODE", mode)
    monkeypatch.setenv("ASSISTANT_BASE_URL", url)
    monkeypatch.setenv("ASSISTANT_TOKEN", "test-gateway-key")
    c = await console()
    states = await opts(c)
    assert states["openai"] and states["google"]
    for provider in ("google", "openai"):
        patch = {"tts": {"order": [provider, "test"]}}
        r = await c.patch("/admin/settings", json=patch)
        assert r.status == 400
        patch["assistant"] = {"base_url": "https://api.openai.com/v1"}
        r = await c.post("/admin/speak", json={"text": "测试", "changes": patch})
        assert r.status == 400
    assert not events
    assert c.app[SERVICE].brain.speaker.backends == ["test"]


@pytest.mark.parametrize("provider,voice", [("openai", "cedar"), ("google", "cmn-CN-Chirp3-HD-Kore")])
async def test_preview_isolated_then_switch(console, events, monkeypatch, tmp_path, provider, voice):
    monkeypatch.setenv("ASSISTANT_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("ASSISTANT_TOKEN", "test-direct-key-secret")
    mock = tmp_path / "fake-account.json"
    mock.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(mock))
    c = await console()
    assert not (await opts(c))[provider]
    patch = {"tts": {"order": [provider, "test"], "backends": {provider: {"voices": {"zh": voice}, "timeout_s": 12}}}}
    r = await c.post("/admin/speak", json={"text": "试听", "changes": patch})
    assert r.status == 200 and r.headers["X-TTS-Backend"] == provider
    assert (await r.read()).startswith(b"OggS")
    assert events == [
        (provider, voice, "test-direct-key-secret" if provider == "openai" else str(mock)),
        ("close", provider),
    ]
    assert c.app[SERVICE].brain.speaker.backends == ["test"]
    r = await c.post("/admin/speak", json={"text": "失败", "changes": patch})
    assert r.status == 502 and "云服务暂不可用" in str(await r.json())
    events.clear()
    r = await c.patch("/admin/settings", json=patch)
    assert r.status == 200
    assert str(mock) not in await r.text() and "test-direct-key-secret" not in await r.text()
    await asyncio.sleep(0.02)
    assert not events  # 没有偷偷预热付费服务
    speaker = c.app[SERVICE].brain.speaker
    assert speaker.backends == [provider, "test"]
    a = await speaker.say("测试")
    await a.done()
    assert a.backend == provider and not a.cut
    a = await speaker.say("失败")
    await a.done()
    assert a.backend == "test" and not a.cut
    a = await speaker.say("中断")
    await a.done()
    assert a.backend == provider and a.cut
    again = await console()
    assert again.app[SERVICE].brain.speaker.backends == [provider, "test"]
    assert (await c.patch("/admin/settings", json={"tts": {"order": ["test"]}})).status == 200
    await asyncio.sleep(0.03)
    assert ("close", provider) in events


async def test_managed_key_preferred_and_voice_choices_locked(console, monkeypatch, events):
    monkeypatch.setenv("OPENAI_API_KEY", "dedicated")
    c = await console()
    assert not (await opts(c))["openai"]
    for bad in (
        {"model": "untrusted"},
        {"voices": {"zh": "no-such-voice"}},
        {"timeout_s": 0},
        {"choices": {"new": "new"}},
    ):
        r = await c.patch("/admin/settings", json={"tts": {"backends": {"openai": bad}}})
        assert r.status == 400
    r = await c.post("/admin/speak", json={"text": "试音", "changes": {"tts": {"order": ["openai"]}}})
    assert r.status == 200 and events[0] == ("openai", "marin", "dedicated")
