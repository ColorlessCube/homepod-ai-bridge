"""Google Cloud 语音适配器离线验证。只构造模拟响应，不调用云端。"""

import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from google.cloud import texttospeech_v1 as tts
from google.oauth2 import service_account

from homepod_brain.tts import google

_ZH = "cmn-CN-Chirp3-HD-Aoede"
_EN = "en-US-Chirp3-HD-Kore"
_INFO = {
    "type": "service_account",
    "client_email": "test@fixture.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
    "private_key": "-----BEGIN PRIVATE KEY-----\nfixture\n",
}
_PCM = np.arange(1200, dtype="<i2").tobytes()


class Stream:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.cancel = Mock()

    def __aiter__(self):
        return self

    async def __anext__(self):
        step = next(self.steps, None)
        if step is None:
            raise StopAsyncIteration
        if isinstance(step, Exception):
            raise step
        if isinstance(step, asyncio.Event):
            await step.wait()
            raise StopAsyncIteration
        return tts.StreamingSynthesizeResponse(audio_content=step)


@pytest.fixture
def mock_cloud(tmp_path, monkeypatch):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(_INFO))
    auth = Mock()
    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", auth)
    constructor = Mock()
    monkeypatch.setattr(tts, "TextToSpeechAsyncClient", constructor)
    client = constructor.return_value
    client.transport.close = AsyncMock()
    calls = []

    async def send(*, requests, **kw):
        calls.append(([r async for r in requests], kw))
        return client.response

    client.streaming_synthesize = send
    cfg = SimpleNamespace(voices={"zh": _ZH, "en": _EN}, timeout_s=1)
    backend = google.GoogleTtsBackend(cfg, str(path))
    return SimpleNamespace(
        backend=backend, path=path, auth=auth, constructor=constructor, client=client, calls=calls, cfg=cfg
    )


async def collect(backend, language="zh"):
    return [chunk async for chunk in backend.synthesize("测试", language)]


async def test_request_shape_streaming_and_channel_reuse(mock_cloud):
    g = mock_cloud
    assert not g.auth.called and not g.constructor.called
    for language, locale, voice in [("zh", "cmn-CN", _ZH), ("en", "en-US", _EN)]:
        g.client.response = Stream(b"", _PCM[:101], _PCM[101:])
        chunks = await collect(g.backend, language)
        assert len(chunks) >= 2 and all(c.dtype == np.int16 and c.ndim == 1 for c in chunks)
        assert np.concatenate(chunks).size == 2400
        (first, second), options = g.calls[-1]
        assert options == {"retry": None, "timeout": 1}
        assert first.streaming_config.voice.name == voice
        assert first.streaming_config.voice.language_code == locale
        config = first.streaming_config.streaming_audio_config
        assert config.audio_encoding == tts.AudioEncoding.PCM and config.sample_rate_hertz == 24000
        assert first.input.text == "" and second.input.text == "测试"
        assert not second.streaming_config.voice.name
    g.auth.assert_called_once()
    g.constructor.assert_called_once_with(
        credentials=g.auth.return_value, client_options={"api_endpoint": "texttospeech.googleapis.com"}
    )
    await g.backend.close()
    await g.backend.close()
    g.client.transport.close.assert_awaited_once()
    with pytest.raises(ValueError):
        await collect(g.backend)


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "external_account"},
        {"type": "authorized_user"},
        {"token_uri": "https://example.org/token"},
        {"token_uri": "https://oauth2.googleapis.com.evil.test/token"},
        {"universe_domain": "evil.test"},
        {"client_email": "other@example.org"},
        {"private_key": ""},
    ],
)
async def test_restricted_service_identity(mock_cloud, bad):
    g = mock_cloud
    g.path.write_text(json.dumps(_INFO | bad))
    with pytest.raises(ValueError) as error:
        await collect(g.backend)
    assert error.value.__context__ is None
    assert not g.auth.called and not g.constructor.called


@pytest.mark.parametrize("steps", [[], [b"\x01"], [b"\x00" * 800], [_PCM, b"\x00"], [OSError("private")]])
async def test_empty_partial_silent_or_failed_response(mock_cloud, steps):
    g = mock_cloud
    g.client.response = Stream(*steps)
    with pytest.raises(ValueError) as error:
        await collect(g.backend)
    assert "private" not in str(error.value)
    assert error.value.__context__ is None
    g.client.response.cancel.assert_called_once()


async def test_before_end_and_cancellation(mock_cloud):
    g = mock_cloud
    g.client.response = Stream(_PCM, asyncio.Event())
    async with aclosing(g.backend.synthesize("短句", "zh")) as stream:
        assert (await anext(stream)).size
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    g.client.response.cancel.assert_called_once()


async def test_timeout(mock_cloud):
    g = mock_cloud
    await g.backend._get_client()
    g.cfg.timeout_s = 0.02
    g.client.response = Stream(asyncio.Event())
    with pytest.raises(ValueError):
        await collect(g.backend)
    g.client.response.cancel.assert_called_once()


async def test_invalid_voice_before_connecting(mock_cloud):
    g = mock_cloud
    g.cfg.voices["zh"] = _EN
    with pytest.raises(ValueError):
        await collect(g.backend)
    assert not g.auth.called and not g.constructor.called


async def test_missing_file_has_fixed_error(mock_cloud):
    g = mock_cloud
    g.path.unlink()
    with pytest.raises(ValueError, match="未找到服务账号凭据文件") as error:
        await collect(g.backend)
    assert str(g.path) not in str(error.value)
    assert error.value.__context__ is None and not g.constructor.called


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("SERVICE_DISABLED", "未启用 Cloud Text-to-Speech API"),
        ("BILLING_DISABLED", "未启用结算"),
        ("IAM_PERMISSION_DENIED", "权限不足"),
    ],
)
async def test_google_error_info_is_classified_without_details(mock_cloud, reason, expected):
    from google.api_core.exceptions import PermissionDenied

    g = mock_cloud
    g.client.response = Stream(PermissionDenied("private", error_info={"reason": reason}))
    with pytest.raises(ValueError, match=expected) as error:
        await collect(g.backend)
    assert "private" not in str(error.value)
    assert error.value.__context__ is None


async def test_direct_stream_closed_early(mock_cloud):
    g = mock_cloud
    stream = Stream(_PCM, asyncio.Event())
    g.client.streaming_synthesize = Mock(return_value=stream)
    async with aclosing(g.backend.synthesize("检查", "zh")) as chunks:
        assert (await anext(chunks)).size
    stream.cancel.assert_called_once()
