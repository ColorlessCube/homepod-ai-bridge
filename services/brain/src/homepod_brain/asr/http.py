"""HTTP 识别：向兼容 OpenAI 音频转写接口的服务发送录音，或者边说边送。微信离线和豆包都由 asr-voicekey 容器提供。"""

from __future__ import annotations

import asyncio
import math

import aiohttp
import numpy as np
from yarl import URL

from ..audio import OpusReader, level_dbfs, to_wav
from ..config import HttpAsr
from ..models import AsrSegment, AudioClip
from ..web import auth_headers
from .base import ASR_RATE, NoSpeech, Transcript, has_sound, speech_pcm, trim_start
from .live import Batches


class HttpAsrBackend:
    def __init__(self, config: HttpAsr, silence_dbfs: float, http: aiohttp.ClientSession) -> None:
        self._config = config
        self._headers = auth_headers(config.token_env)
        self._silence_dbfs = silence_dbfs
        self._http = http

    async def transcribe(self, clip: AudioClip, language: str) -> Transcript:
        wav = await asyncio.to_thread(lambda: to_wav(speech_pcm(clip, self._silence_dbfs), ASR_RATE))
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="speech.wav", content_type="audio/wav")
        form.add_field("model", self._config.model)
        form.add_field("language", language.split("-")[0])
        form.add_field("response_format", "verbose_json")
        async with self._http.post(self._config.url, data=form, headers=self._headers) as response:
            response.raise_for_status()
            return _parse(await response.json(content_type=None))

    async def listen(self, batches: Batches, channels: int) -> Transcript:
        url = URL(self._config.url).with_name("stream").with_query(model=self._config.model)
        opus = OpusReader(channels, ASR_RATE)
        waiting: list[np.ndarray] = []  # 还没人开口的声音，等听到开口，去掉前面的安静再送
        heard: list[np.ndarray] = []
        async with self._http.ws_connect(url, headers=self._headers) as socket:
            speaking = True
            while speaking:
                packets = await batches.get()
                speaking = packets is not None
                pcm = opus.read(packets or (), last=not speaking)
                if not heard:
                    waiting.append(pcm)
                    if speaking and not has_sound(pcm):
                        continue
                    pcm = trim_start(np.concatenate(waiting))
                heard.append(pcm)
                await socket.send_bytes(pcm.astype("<i2").tobytes())
            if level_dbfs(np.concatenate(heard)) < self._silence_dbfs:
                raise NoSpeech
            await socket.send_str("end")
            return _parse(await socket.receive_json())


def _parse(body: dict) -> Transcript:
    if not isinstance(body.get("text"), str):
        raise ValueError("回应里没有识别文字")
    raw = body.get("segments") or []
    segments = tuple(AsrSegment(s["text"], float(s["start"]), float(s["end"])) for s in raw)
    scores = [s["avg_logprob"] for s in raw if s.get("avg_logprob") is not None]
    confidence = body.get("confidence")
    if confidence is None and scores:
        confidence = round(math.exp(sum(scores) / len(scores)), 3)
    return Transcript(body["text"], None if confidence is None else float(confidence), segments)
