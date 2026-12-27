"""测试用的合成：每个字一个固定音高，同一句话每次结果都相同。"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import numpy as np

from ..audio import OPUS_RATE
from ..config import ToneTts

_PER_CHAR = OPUS_RATE * 60 // 1000


class ToneTtsBackend:
    def __init__(self, config: ToneTts) -> None:
        self._fail = config.fail

    async def synthesize(self, text: str, language: str) -> AsyncGenerator[np.ndarray]:
        if self._fail:
            raise ConnectionError("模拟的失败")
        time = np.arange(_PER_CHAR) / OPUS_RATE
        for char in text:
            yield (np.sin(2 * np.pi * (300 + ord(char) % 500) * time) * 12000).astype(np.int16)
