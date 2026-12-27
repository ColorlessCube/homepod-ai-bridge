"""语音合成：按顺序尝试后端，一边合成一边编成 48 kHz、20 毫秒一包的 Opus，并缓存说过的话。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Protocol

import aiohttp
import numpy as np

from ..audio import FRAME_SAMPLES, OPUS_RATE, OpusWriter, chime_pcm, fade_in, to_pcm
from ..config import EdgeTts, HttpTts, Tts, TtsBackend
from ..logs import event
from ..models import AudioClip, SpeechAudio
from ..text import has_cjk, has_latin_word
from ..usage import Usage, explain
from .edge import EdgeTtsBackend
from .http import HttpTtsBackend
from .level import Level
from .talk import Talk
from .tone import ToneTtsBackend

__all__ = ["Speaker", "Spoken", "Talk", "TtsVoice", "build", "spoken_languages"]

log = logging.getLogger(__name__)
Spoken = OrderedDict[str, SpeechAudio]  # 合成过的语音；改设置会重建 Speaker，但这份一直留着


class TtsVoice(Protocol):
    def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        """合成一段给出一段，都是 48 kHz 单声道 int16 采样；做不到的一次全部给出。"""
        ...


def spoken_languages(text: str) -> set[str]:
    """一句话要用到哪些语言；只有数字和标点时按中文念。"""
    languages = {"en"} if has_latin_word(text) else set()
    return languages | {"zh"} if has_cjk(text) or not languages else languages


class Sink(Protocol):
    """合成出来的声音写到哪里：单独一段，或者接进助手正在说的那段。"""

    def open(self, audio_id: str, backend: str) -> tuple[SpeechAudio, OpusWriter, bool]:
        """开始出声时调用，返回要写的音频、编码器，以及开头要不要淡入。"""
        ...

    def done(self, audio: SpeechAudio, writer: OpusWriter, cut: bool) -> None: ...


class _Alone:
    def __init__(self, bitrate: int) -> None:
        self._bitrate = bitrate

    def open(self, audio_id: str, backend: str) -> tuple[SpeechAudio, OpusWriter, bool]:
        writer = OpusWriter(self._bitrate)
        return SpeechAudio(audio_id, backend, writer.pre_skip), writer, False

    def done(self, audio: SpeechAudio, writer: OpusWriter, cut: bool) -> None:
        _finish(audio, writer, cut)


class Speaker:
    def __init__(
        self, config: Tts, voices: dict[str, tuple[TtsVoice, TtsBackend]], spoken: Spoken, usage: Usage
    ) -> None:
        self._config = config
        self._usage = usage
        self._settings = config.model_dump_json(exclude={"backends": {"__all__": {"choices"}}})
        self._voices = voices
        self._spoken = spoken
        self._peaks: defaultdict[str, deque[int]] = defaultdict(lambda: deque(maxlen=10))
        self._working: set[asyncio.Task[None]] = set()
        self._chime = self._build("chime", chime_pcm())
        self._blank = self._build("blank", np.zeros(OPUS_RATE // 5, np.int16))

    @property
    def backends(self) -> list[str]:
        return list(self._voices)

    def chime(self) -> SpeechAudio:
        """设备执行成功时的短提示音，启动时已编好。"""
        self.remember(self._chime)
        return self._chime

    def blank(self) -> SpeechAudio:
        """0.2 秒空白，用户叫停时回这个。"""
        self.remember(self._blank)
        return self._blank

    def remember(self, audio: SpeechAudio) -> None:
        self._spoken[audio.audio_id] = audio
        self._spoken.move_to_end(audio.audio_id)
        if len(self._spoken) > self._config.cache_entries:
            self._spoken.popitem(last=False)

    def _build(self, name: str, pcm: np.ndarray) -> SpeechAudio:
        audio_id = hashlib.sha256(f"{name}\n{self._config.opus_bitrate}".encode()).hexdigest()[:32]
        if existing := self._spoken.get(audio_id):
            return existing
        writer = OpusWriter(self._config.opus_bitrate)
        audio = SpeechAudio(audio_id, name, writer.pre_skip)
        packets = writer.write(pcm)
        rest, ogg = writer.close()
        audio.add(packets + rest)
        audio.finish(ogg, cut=False)
        self.remember(audio)
        return audio

    async def say(self, text: str, sink: Sink | None = None) -> SpeechAudio | None:
        """出声就返回，后面的接着合成；所有后端都不行时返回 None。给了 sink 就接进它的那段音频。"""
        alone = sink is None
        sink = sink or _Alone(self._config.opus_bitrate)
        needed = spoken_languages(text)
        usable = [
            (self._audio_id(name, text), name, voice, options)
            for name, (voice, options) in self._voices.items()
            if needed <= set(options.languages)
        ]
        # 先找任何一个来源合成过的，免得排在前面的来源连不上时每次都等它超时
        for audio_id, *_ in usable:
            cached = self._spoken.get(audio_id)
            if cached and not cached.cut:
                if alone:
                    self._spoken.move_to_end(audio_id)
                    return cached
                await cached.done()
                if not cached.cut:
                    return await self._append_cached(cached, sink)
        for audio_id, name, voice, options in usable:
            pieces = voice.synthesize(text, "zh" if "zh" in needed else "en")
            ready: asyncio.Future[SpeechAudio | None] = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(self._synthesize(audio_id, name, pieces, options.timeout_s, sink, ready))
            self._working.add(task)
            task.add_done_callback(self._working.discard)
            try:
                audio = await ready
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if audio:
                if alone:
                    self.remember(audio)
                else:
                    await task  # 一句念完才轮到下一句
                return audio
        return None

    async def _append_cached(self, cached: SpeechAudio, sink: Sink) -> SpeechAudio:
        """要念的话刚好有缓存：解回采样，接进那段音频。"""
        audio, writer, fade = sink.open(cached.audio_id, cached.backend)
        pcm = to_pcm(AudioClip("ogg", cached.ogg), OPUS_RATE)
        cut = True
        try:
            await _encode(audio, writer, fade_in(pcm) if fade else pcm)
            cut = False
        finally:
            sink.done(audio, writer, cut)
        return audio

    async def _synthesize(
        self,
        audio_id: str,
        backend: str,
        pieces: AsyncGenerator[np.ndarray],
        timeout_s: float,
        sink: Sink,
        ready: asyncio.Future[SpeechAudio | None],
    ) -> None:
        """超过 timeout_s 没有新的声音就算失败。已经出声的不能换来源重说，就停在那里。"""
        peaks = self._peaks[backend]
        level = Level(self._config.peak_dbfs, peaks)
        # 第一次用这个声音，不知道它有多响，整句合成完再出声
        held: list[np.ndarray] | None = None if peaks else []
        started, first_sound, sounded, problem = time.monotonic(), None, False, "被取消"
        audio: SpeechAudio | None = None
        writer: OpusWriter | None = None
        pending = np.empty(0, np.int16)

        async def emit(pcm: np.ndarray, last: bool = False) -> None:
            nonlocal audio, writer, first_sound, pending
            if audio is None:
                pcm = np.concatenate([pending, pcm]) if pending.size else pcm
                if len(pcm) < FRAME_SAMPLES and not last:
                    pending = pcm
                    return
                audio, writer, fade = sink.open(audio_id, backend)
                if fade:
                    pcm = fade_in(pcm)
                audio.add(writer.write(pcm[:OPUS_RATE]))
                if audio.packets:
                    first_sound = time.monotonic()
                    if not ready.done():
                        ready.set_result(audio)
                await asyncio.sleep(0)
                await _encode(audio, writer, pcm[OPUS_RATE:])
            else:
                assert writer is not None
                await _encode(audio, writer, pcm)

        try:
            async with asyncio.timeout(timeout_s) as limit, aclosing(pieces):
                async for pcm in pieces:
                    limit.reschedule(asyncio.get_running_loop().time() + timeout_s)
                    sounded = sounded or bool(pcm.any())
                    if not sounded:  # 开头的静音不要
                        continue
                    if held is not None:
                        held.append(pcm)
                        continue
                    await emit(level.adjust(pcm))
            if not sounded:
                raise ValueError("合成结果没有声音")
            if held:
                await emit(level.adjust(np.concatenate(held)), last=True)
            elif pending.size:
                await emit(np.empty(0, np.int16), last=True)
            peaks.append(level.heard)
            problem = None
        except Exception as exc:  # 包括超时
            problem = explain(exc)
            event(log, logging.WARNING, "tts_failed", backend=backend, error=type(exc).__name__, cut=audio is not None)
        finally:
            self._usage.add(f"tts.{backend}", started, problem, None if problem else first_sound)
            try:
                if audio is not None and writer is not None:
                    sink.done(audio, writer, cut=problem is not None)
            finally:
                if not ready.done():
                    ready.set_result(audio if problem is None else None)

    def _audio_id(self, name: str, text: str) -> str:
        """合成设置改过就算另一段语音：调了来源的先后，或者试听没保存的设置，都不能取到按别的设置合成的。"""
        return hashlib.sha256(f"{name}\n{self._settings}\n{text}".encode()).hexdigest()[:32]


def _finish(audio: SpeechAudio, writer: OpusWriter, cut: bool) -> None:
    rest, ogg = writer.close()
    audio.add(rest)
    audio.finish(ogg, cut)


async def _encode(audio: SpeechAudio, writer: OpusWriter, pcm: np.ndarray) -> None:
    """一次编一秒的声音，约 10 毫秒，中间让别的请求也能处理。不能放到线程里：取消时线程还在编，关掉编码器进程会崩溃。"""
    for at in range(0, len(pcm), OPUS_RATE):
        audio.add(writer.write(pcm[at : at + OPUS_RATE]))
        await asyncio.sleep(0)


def build(config: Tts, http: aiohttp.ClientSession, spoken: Spoken, usage: Usage) -> Speaker:
    voices: dict[str, tuple[TtsVoice, TtsBackend]] = {}
    for name in config.order:
        options = config.backends[name]
        if isinstance(options, EdgeTts):
            voices[name] = (EdgeTtsBackend(options), options)
        elif isinstance(options, HttpTts):
            if options.url:
                voices[name] = (HttpTtsBackend(options, http), options)
        else:
            voices[name] = (ToneTtsBackend(options), options)
    return Speaker(config, voices, spoken, usage)
