"""通用的 HTTP 合成：Fish Audio 和各种兼容 OpenAI 的服务共用，请求内容由配置决定。"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator
from urllib.parse import quote

import aiohttp
import numpy as np

from ..audio import OPUS_RATE, PcmReader, to_pcm
from ..config import HttpTts
from ..models import AudioClip
from ..web import auth_headers, dig, fill


class HttpTtsBackend:
    def __init__(self, config: HttpTts, http: aiohttp.ClientSession) -> None:
        self._config = config
        self._headers = config.headers | auth_headers(config.token_env, config.auth_header, config.auth_scheme)
        self._http = http

    async def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        config = self._config
        voice = config.voices.get(language) or config.voices.get("zh", "")
        body = fill(config.body, {"text": text, "voice": voice, "language": language})
        body = {key: value for key, value in body.items() if value != ""}
        async with self._http.post(config.url, json=body, headers=self._headers) as response:
            response.raise_for_status()
            if config.pcm_sample_rate:
                reader = PcmReader(config.pcm_sample_rate)
                async for data in response.content.iter_any():
                    yield reader.read(data)
                yield reader.read(b"", last=True)
                return
            if config.response_path:
                encoded = dig(await response.json(content_type=None), config.response_path)
                if not isinstance(encoded, str):
                    raise ValueError("回应里没有音频")
                data = base64.b64decode(encoded)
            else:
                data = await response.read()
        yield await asyncio.to_thread(to_pcm, AudioClip("container", data), OPUS_RATE)

    async def voice_name(self, voice: str) -> str | None:
        """这个编号的声音叫什么，没有这个声音时返回 None。照 Fish Audio 的回应写的（2026-12-24）。"""
        async with (
            asyncio.timeout(self._config.timeout_s),
            self._http.get(f"{self._config.voice_url}/{quote(voice, safe='')}", headers=self._headers) as response,
        ):
            if response.status == 404:
                return None
            response.raise_for_status()
            return (await response.json(content_type=None))["title"]
