"""语音识别：按顺序尝试后端，统一处理超时、静音、低置信度和失败。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from dataclasses import replace
from typing import Protocol

import aiohttp

from ..audio import AudioError
from ..config import Asr, HttpAsr
from ..config import AsrBackend as AsrOptions
from ..logs import event
from ..models import AsrAttempt, AsrResult, AsrStatus, AudioClip
from ..text import without_wake_word
from ..usage import Usage, explain
from .base import NoSpeech, Transcript
from .http import HttpAsrBackend
from .live import Hearing
from .scripted import ScriptedAsr

__all__ = ["AsrBackend", "Hearing", "NoSpeech", "Recognizer", "Transcript", "build"]

log = logging.getLogger(__name__)


class AsrBackend(Protocol):
    async def transcribe(self, clip: AudioClip, language: str) -> Transcript: ...


class Recognizer:
    def __init__(self, config: Asr, backends: dict[str, tuple[AsrBackend, AsrOptions]], usage: Usage) -> None:
        self._config = config
        self._usage = usage
        self._backends = backends
        self.order = [name for name in config.order if name in backends]  # 没列出的来源不会收到语音

    def listen(self, channels: int) -> Hearing | None:
        """让排在最前的来源边听边识别。它不支持时返回 None，等说完再把整段交给它。"""
        for name in self.order[:1]:
            backend, options = self._backends[name]
            if isinstance(options, HttpAsr) and options.live:
                return Hearing(name, backend.listen, channels)
        return None

    async def recognize(self, clip: AudioClip | None, language: str, hearing: Hearing | None = None) -> AsrResult:
        if clip is None:
            return AsrResult(AsrStatus.UNAVAILABLE, detail="请求里没有音频")
        result, attempts = AsrResult(AsrStatus.UNAVAILABLE, detail="没有可用的识别后端"), []
        for name in self.order:
            backend, options = self._backends[name]
            started = time.monotonic()
            live = hearing is not None and hearing.source == name
            heard = hearing.result() if live else backend.transcribe(clip, language)
            result = await self._try(name, heard, options.timeout_s)
            attempts.append(AsrAttempt(name, result.status, round((time.monotonic() - started) * 1000)))
            # 听清了，或者确实没人说话，都不用再问下一个
            if result.status in (AsrStatus.OK, AsrStatus.NO_SPEECH):
                break
        return replace(result, attempts=tuple(attempts))

    async def _try(self, name: str, hearing: Awaitable[Transcript], timeout_s: float) -> AsrResult:
        started = time.monotonic()
        try:
            async with asyncio.timeout(timeout_s):
                heard = await hearing
        except NoSpeech:
            return AsrResult(AsrStatus.NO_SPEECH, backend=name)
        except AudioError as exc:
            return AsrResult(AsrStatus.FAILED, detail=str(exc), backend=name)
        except Exception as exc:  # 识别出任何错都只影响这一个后端
            event(log, logging.WARNING, "asr_failed", backend=name, error=type(exc).__name__)
            self._usage.add(f"asr.{name}", started, explain(exc))
            status = AsrStatus.TIMEOUT if isinstance(exc, TimeoutError) else AsrStatus.FAILED
            return AsrResult(status, detail=type(exc).__name__, backend=name)
        self._usage.add(f"asr.{name}", started)
        text = without_wake_word(heard.text.strip())
        status = AsrStatus.OK
        if not text:
            status = AsrStatus.NO_SPEECH
        elif heard.confidence is not None and heard.confidence < self._config.min_confidence:
            status = AsrStatus.LOW_CONFIDENCE
        return AsrResult(status, text, heard.confidence, heard.segments, backend=name)


def build(config: Asr, http: aiohttp.ClientSession, usage: Usage) -> Recognizer:
    backends: dict[str, tuple[AsrBackend, AsrOptions]] = {}
    for name, options in config.backends.items():
        if not isinstance(options, HttpAsr):
            if name in config.order:
                backends[name] = (ScriptedAsr(), options)
        elif options.url:
            backends[name] = (HttpAsrBackend(options, config.silence_dbfs, http), options)
    return Recognizer(config, backends, usage)
