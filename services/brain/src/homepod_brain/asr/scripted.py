"""测试用的识别：只认内容本身就是文字的 test-text 音频，不会对真实录音给出结果。"""

from __future__ import annotations

from ..audio import AudioError
from ..models import AudioClip
from .base import NoSpeech, Transcript


class ScriptedAsr:
    async def transcribe(self, clip: AudioClip, language: str) -> Transcript:
        if clip.encoding != "test-text":
            raise AudioError("测试识别只接受 test-text 编码")
        text = clip.data.decode("utf-8")
        if not text:
            raise NoSpeech
        return Transcript(text, confidence=1.0)
