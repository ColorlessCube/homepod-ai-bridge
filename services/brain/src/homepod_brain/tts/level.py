"""音量：各个声音差别很大，统一到同样的峰值。"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

_FADE = 480  # 放大倍数变化时用 10 毫秒过渡，免得听到咔嗒声


class Level:
    """调一句话的音量。声音是一段段来的，后面会有多响，照这个声音最近几句的峰值估计；遇到更响的就调低。"""

    def __init__(self, peak_dbfs: float, recent: Iterable[int]) -> None:
        self._target = 32767 * 10 ** (peak_dbfs / 20)
        self._peak = max(recent, default=0)
        self._gain: float | None = None
        self.heard = 0  # 这句话到现在为止的峰值，调整之前的

    def adjust(self, pcm: np.ndarray) -> np.ndarray:
        self.heard = max(self.heard, int(np.abs(pcm.astype(np.int32)).max(initial=0)))
        self._peak = max(self._peak, self.heard)
        gain = self._target / self._peak if self._peak else 1.0
        gains = np.full(len(pcm), gain)
        if self._gain is not None:
            fade = min(_FADE, len(pcm))
            gains[:fade] = np.linspace(self._gain, gain, fade)
        self._gain = gain
        return np.clip(pcm * gains, -32768, 32767).astype(np.int16)
