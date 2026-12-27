"""微软 Edge 的在线朗读，直接连接，不需要密钥，也不需要另外部署转发服务。"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import edge_tts
import numpy as np

from ..audio import Mp3Reader
from ..config import EdgeTts


class EdgeTtsBackend:
    def __init__(self, config: EdgeTts) -> None:
        self._config = config

    async def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        speech, reader = edge_tts.Communicate(text, self._config.voices[language], rate=self._config.rate), Mp3Reader()
        async for chunk in speech.stream():
            if chunk["type"] == "audio":
                yield reader.read(chunk["data"])
        yield reader.read(b"", last=True)
