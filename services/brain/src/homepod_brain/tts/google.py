"""Google Cloud Chirp 3 HD。凭据只从管理员挂载的文件中读取。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from ..audio import PcmReader
from .credentials import VoiceProblem

if TYPE_CHECKING:
    from google.cloud import texttospeech_v1 as tts

    from ..config import GoogleTts

_RATE = 24000
_ENDPOINT = "texttospeech.googleapis.com"
_TOKEN_URI = "https://oauth2.googleapis.com/token"
_LANGUAGES = {"zh": "cmn-CN", "en": "en-US"}


def _credentials(path: str):
    # 不使用 ADC 自动发现、外部账号或自定义令牌端点。仅将必需字段传给官方服务账号加载器。
    from google.cloud import texttospeech_v1 as tts
    from google.oauth2 import service_account

    with Path(path).open("rb") as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError
    info = json.loads(data)
    if (
        not isinstance(info, dict)
        or info.get("type") != "service_account"
        or info.get("token_uri") != _TOKEN_URI
        or info.get("universe_domain", "googleapis.com") != "googleapis.com"
        or not re.fullmatch(r"[a-z0-9._-]+@(?:[a-z0-9-]+\.)+gserviceaccount\.com", info.get("client_email", ""))
        or not isinstance(info.get("private_key"), str)
        or not info["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
    ):
        raise ValueError
    return tts, service_account.Credentials.from_service_account_info(
        {k: info[k] for k in ("type", "client_email", "private_key", "token_uri")},
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def _problem(error: Exception, preparing: bool) -> str:
    if isinstance(error, TimeoutError):
        return "语音请求超时"
    if isinstance(error, ImportError):
        return "缺少 Google Cloud 语音依赖"
    if preparing:
        if isinstance(error, FileNotFoundError):
            return "未找到服务账号凭据文件"
        if isinstance(error, PermissionError):
            return "无法读取服务账号凭据文件"
        return "服务账号凭据无效"
    from google.api_core import exceptions as api
    from google.auth.exceptions import GoogleAuthError

    if isinstance(error, api.GoogleAPICallError):
        if error.reason == "SERVICE_DISABLED" or "has not been used in project" in str(error):
            return "项目未启用 Cloud Text-to-Speech API"
        if error.reason == "BILLING_DISABLED":
            return "项目未启用结算"
    if isinstance(error, (api.Forbidden, api.Unauthorized, GoogleAuthError)):
        return "服务账号鉴权失败或权限不足"
    if isinstance(error, api.TooManyRequests):
        return "语音服务配额不足"
    if isinstance(error, api.GatewayTimeout):
        return "语音请求超时"
    if isinstance(error, api.InvalidArgument):
        return "语音参数无效，请检查语言和音色"
    return "语音合成失败，请检查服务状态和网络"


class GoogleTtsBackend:
    def __init__(self, config: GoogleTts, credentials_path: str) -> None:
        self._config = config
        self._path = credentials_path
        self._client: tts.TextToSpeechAsyncClient | None = None
        self._lock = asyncio.Lock()
        self._closed = False

    async def _get_client(self) -> tts.TextToSpeechAsyncClient:
        async with self._lock:
            if self._closed:
                raise ValueError
            if self._client is None:
                tts, credentials = await asyncio.to_thread(_credentials, self._path)
                self._client = tts.TextToSpeechAsyncClient(
                    credentials=credentials, client_options={"api_endpoint": _ENDPOINT}
                )
            return self._client

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.transport.close()

    async def _requests(self, text: str, locale: str, voice: str):
        from google.cloud import texttospeech_v1 as tts

        config = tts.StreamingSynthesizeConfig(
            voice=tts.VoiceSelectionParams(language_code=locale, name=voice),
            streaming_audio_config=tts.StreamingAudioConfig(
                audio_encoding=tts.AudioEncoding.PCM, sample_rate_hertz=_RATE
            ),
        )
        yield tts.StreamingSynthesizeRequest(streaming_config=config)
        yield tts.StreamingSynthesizeRequest(input=tts.StreamingSynthesisInput(text=text))

    async def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        stream = None
        preparing = False
        try:
            locale = _LANGUAGES[language]
            voice = self._config.voices[language]
            if not text.strip() or not re.fullmatch(rf"{locale}-Chirp3-HD-[A-Za-z]+", voice):
                raise ValueError
            timeout = self._config.timeout_s
            async with asyncio.timeout(timeout):
                preparing = True
                client = await self._get_client()
                preparing = False
                # gRPC 通常返回等待连接就绪的协程，也允许直接返回异步流。
                stream = client.streaming_synthesize(
                    requests=self._requests(text, locale, voice), retry=None, timeout=timeout
                )

                if inspect.isawaitable(stream):
                    stream = await stream

            reader = PcmReader(_RATE)
            size = 0
            heard = False
            responses = aiter(stream)
            while True:
                async with asyncio.timeout(timeout):
                    response = await anext(responses, None)
                if response is None:
                    break
                chunk = response.audio_content
                if not chunk:
                    continue
                size += len(chunk)
                pcm = reader.read(chunk)
                if pcm.size:
                    heard = heard or bool(pcm.any())
                    yield pcm
            if size % 2 or not size:
                raise ValueError
            tail = reader.read(b"", last=True)
            if not heard and not tail.any():
                raise ValueError
            if tail.size:
                yield tail
            return
        except Exception as exc:
            # 只传递固定分类，避免在错误或日志中回显原文、账号或令牌。
            problem = _problem(exc, preparing)
        finally:
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.cancel()
        raise VoiceProblem(f"Google Cloud {problem}。")
