"""识别后端共用的数据和预处理。"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..audio import level_dbfs, to_pcm
from ..models import AsrSegment, AudioClip

ASR_RATE = 16000
_QUIET = (
    200  # HomePod 录音里没人说话时的峰值在 82 以内，说话在 900 以上，开口的那一下 145 到 416（2026-12-23 书房录音）
)


class NoSpeech(Exception):
    """音频里没有说话声。"""


@dataclass(frozen=True)
class Transcript:
    text: str
    confidence: float | None = None
    segments: tuple[AsrSegment, ...] = ()


def speech_pcm(clip: AudioClip, silence_dbfs: float) -> np.ndarray:
    pcm = to_pcm(clip, ASR_RATE)
    if level_dbfs(pcm) < silence_dbfs:
        raise NoSpeech
    return trim_start(pcm)


def has_sound(pcm: np.ndarray) -> bool:
    return bool((np.abs(pcm.astype(np.int32)) > _QUIET).any())


def trim_start(pcm: np.ndarray) -> np.ndarray:
    """去掉开头的安静，只留 80 毫秒；一直安静时原样返回。

    实测开头静音过长（如 0.3 秒）容易导致识别开头错字，过短（如 50 毫秒）容易切掉唤醒词，80 毫秒最稳。
    """
    first = int(np.argmax(np.abs(pcm.astype(np.int32)) > _QUIET)) if has_sound(pcm) else 0
    return pcm[max(0, first - ASR_RATE * 80 // 1000) :]
