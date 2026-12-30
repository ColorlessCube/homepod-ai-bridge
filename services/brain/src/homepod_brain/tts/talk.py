"""助手边想边说：整轮用同一段音频、同一个编码器，句子合成出来就接上，没话说时按播放的速度补空白。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np

from ..audio import FRAME_MS, FRAME_SAMPLES, OpusWriter
from ..models import SpeechAudio

if TYPE_CHECKING:
    from . import Speaker

_LEAD_FRAMES = 8  # 先垫 160 毫秒，免得播放端断流，提前量不超过 0.3 秒
_STEP_FRAMES = 2  # 缓冲快空时每 40 毫秒补 2 包
_INITIAL_SILENCE = np.zeros(_LEAD_FRAMES * FRAME_SAMPLES, np.int16)
_SILENCE_STEP = np.zeros(_STEP_FRAMES * FRAME_SAMPLES, np.int16)


class Talk:
    """开始的时机：第一句出声，或者到了 deadline 还没出声就先送空白，两者取早的。开始时调用 on_start。"""

    def __init__(self, speaker: Speaker, bitrate: int, deadline: float, on_start: Callable[[SpeechAudio], None]):
        self._speaker = speaker
        self._bitrate = bitrate
        self._deadline = deadline
        self._on_start = on_start
        self.audio: SpeechAudio | None = None
        self.said: list[str] = []  # 念出来了的句子
        self.failed = False  # 有句子没合成出来或者断了
        self._notice_only = False
        self._writer: OpusWriter | None = None
        self._began = 0.0
        self._sentences: asyncio.Queue[str | None] = asyncio.Queue()
        self._ready = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def arm(self) -> None:
        self._tasks += [asyncio.create_task(self._wait()), asyncio.create_task(self._work())]

    def say(self, sentence: str) -> None:
        self._sentences.put_nowait(sentence)

    def close(self) -> None:
        """后面没有话了：念完已有的就结束这段音频。"""
        self._sentences.put_nowait(None)

    async def started(self) -> SpeechAudio | None:
        """等到开始送声音；什么都没送就结束了时返回 None。"""
        await self._ready.wait()
        return self.audio

    def voice_timing(self, ended_at: float) -> dict[str, int]:
        """流式回答的首个有效采样时间及其在音频中的位置。并非设备播放回执。"""
        writer = self._writer
        if self._notice_only or not writer or writer.voice_at is None or writer.voice_offset_ms is None:
            return {}
        return {
            "ready_ms": round((writer.voice_at - ended_at) * 1000),
            "offset_ms": writer.voice_offset_ms,
        }

    def stop(self) -> None:
        """被打断：马上结束，没念的不念了。不算合成断了，记录里另有“被打断”。"""
        for task in self._tasks:
            task.cancel()
        self._end(cut=self.failed)

    # 给 Speaker 用：句子接进这段音频
    def open(self, audio_id: str, backend: str) -> tuple[SpeechAudio, OpusWriter, bool]:
        audio, writer = self._begin()
        audio.backend = backend
        return audio, writer, True

    def done(self, audio: SpeechAudio, writer: OpusWriter, cut: bool) -> None:
        self.failed = self.failed or cut

    def _begin(self, lead: bool = False) -> tuple[SpeechAudio, OpusWriter]:
        if self.audio is None or self._writer is None:
            self._writer = OpusWriter(self._bitrate)
            self.audio = SpeechAudio(uuid.uuid4().hex, "silence", self._writer.pre_skip)
            self._began = time.monotonic()
            if lead:
                self.audio.add(self._writer.write(_INITIAL_SILENCE))
            self._on_start(self.audio)
            self._ready.set()
            self._tasks.append(asyncio.create_task(self._fill(self.audio, self._writer)))
        return self.audio, self._writer

    async def _wait(self) -> None:
        delay = self._deadline - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._begin(lead=True)

    async def _work(self) -> None:
        sentence = await self._sentences.get()
        while sentence is not None:
            # Edge 每次调用都要握手。把几乎同时到达的短句合并，长回答仍然分段播。
            if self._speaker.edge_first and len(sentence) < 48:
                try:
                    async with asyncio.timeout(0.07):
                        while len(sentence) < 48:
                            following = await self._sentences.get()
                            if following is None:
                                self._sentences.put_nowait(None)
                                break
                            sentence += following
                except TimeoutError:
                    pass
            audio = await self._speaker.say(sentence, self)
            if audio is None:
                self.failed = True
            if self.failed and self._speaker.streaming_first:
                # 跳过失败的句子可能反转原意。停止后续播报，保留完整文本供查看。
                self._notice_only = not (self._writer and self._writer.voice_at is not None)
                await self._speaker.play_notice(self)
                break
            if audio is not None:
                self.said.append(sentence)
            sentence = await self._sentences.get()
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._end(cut=self.failed)  # 有句子没念出来，记录里显示“话没有说完”

    async def _fill(self, audio: SpeechAudio, writer: OpusWriter) -> None:
        """缓冲里不到 160 毫秒时补空白；还有没播完的声音时不补，免得下一句被推迟。"""
        while not audio.finished:
            ahead = len(audio.packets) * FRAME_MS / 1000 - (time.monotonic() - self._began)
            if ahead < _LEAD_FRAMES * FRAME_MS / 1000:
                audio.add(writer.write(_SILENCE_STEP))
            await asyncio.sleep(_STEP_FRAMES * FRAME_MS / 1000)

    def _end(self, cut: bool) -> None:
        if self.audio and self._writer and not self.audio.finished:
            rest, ogg = self._writer.close()
            self.audio.add(rest)
            self.audio.finish(ogg, cut)
        self._ready.set()
