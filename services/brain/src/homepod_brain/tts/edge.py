"""微软 Edge 在线朗读。只在首个有效音频块之前允许重试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing

import aiohttp
import edge_tts
import numpy as np

from ..audio import Mp3Reader
from ..config import EdgeTts
from . import azure

# 正常约一秒。首个请求仍没有声音时，在总超时预算内加一条备用连接。
_FIRST_AUDIO_S = 2.4


class EdgeTtsBackend:
    def __init__(self, config: EdgeTts, http: aiohttp.ClientSession | None = None) -> None:
        self._config = config
        self._backup = azure.configured(http, config.voices.get("zh", ""), config.rate) if http else None

    async def _pcm(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        # 重试时重新创建解码器，避免把上个连接的残帧拼进来。
        speech = edge_tts.Communicate(text, self._config.voices[language], rate=self._config.rate, max_retries=0)
        reader = Mp3Reader()
        async with aclosing(speech.stream()) as chunks:
            async for chunk in chunks:
                if chunk["type"] == "audio":
                    yield reader.read(chunk["data"])
        yield reader.read(b"", last=True)

    @staticmethod
    async def _head(stream: AsyncGenerator[np.ndarray]) -> np.ndarray:
        async for pcm in stream:
            if pcm.any():
                return pcm
        raise ValueError("Edge 未返回有效语音")

    async def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        # 正常只开一条连接。慢请求三四秒后仍可能成功，备用连接就绪前保留原请求。
        delay = min(_FIRST_AUDIO_S, self._config.timeout_s * 0.3)
        streams: dict[asyncio.Task[np.ndarray], AsyncGenerator[np.ndarray]] = {}
        async with AsyncExitStack() as stack:

            async def start() -> asyncio.Task[np.ndarray]:
                # 只有已经明确授权 Azure 且晓晓主请求延迟或失败，才向 Azure 发送待朗读的文字。
                if streams and language == "zh" and self._backup is not None:
                    source = self._backup.synthesize(text)
                else:
                    source = self._pcm(text, language)
                stream = await stack.enter_async_context(aclosing(source))
                task = asyncio.create_task(self._head(stream))
                streams[task] = stream
                return task

            try:
                async with asyncio.timeout(min(3.2 * delay, self._config.timeout_s * 0.95)):
                    pending = {await start()}
                    while True:
                        done, pending = await asyncio.wait(
                            pending, timeout=delay if len(streams) == 1 else None, return_when=asyncio.FIRST_COMPLETED
                        )
                        winner = next((t for t in streams if t in done and t.exception() is None), None)
                        if winner is not None:
                            break
                        if len(streams) == 1:
                            pending.add(await start())
                        elif not pending:
                            # 两条连接均报错，向上游传递最后一次失败。
                            next(iter(done)).result()
            finally:
                for task in streams:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*streams, return_exceptions=True)

            # 始终只播一条音频，未采用的连接立即关闭。开始播放后不再重试。
            for task, stream in streams.items():
                if task is not winner:
                    await stream.aclose()
            yield winner.result()
            async for pcm in streams[winner]:
                if pcm.size:
                    yield pcm
