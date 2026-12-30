"""与上游接入代理之间的约定，第 1 版：JSON 请求进来，JSON 回复计划出去；可以整段送，也可以边说边送。

真实代理的接口确定后，只改这个文件或在旁边加一个同样有 parse 和 render 的适配器；
业务代码只认识 models.py 里的 VoiceRequest 和 ReplyPlan。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import asdict
from itertools import batched
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError, model_validator

from .audio import FRAME_MS, OPUS_RATE
from .models import AudioClip, Decision, LaterNews, ReplyMode, ReplyPlan, SiriResult, SpeechAudio, VoiceRequest
from .problems import problems
from .web import BadRequest


def _decode_base64(value: Any) -> Any:
    if not isinstance(value, str):
        raise ValueError("要是 base64 字符串")
    try:
        return base64.b64decode(value, validate=True)
    except binascii.Error as exc:
        raise ValueError("不是合法的 base64") from exc


Base64 = Annotated[bytes, BeforeValidator(_decode_base64)]


class _Message(BaseModel):
    # 上游多给的字段忽略，代理先加字段时本服务不用同时升级
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


class _Audio(_Message):
    encoding: str
    data_base64: Base64 = b""
    packets_base64: list[Base64] = []
    sample_rate: int = 16000
    channels: Literal[1, 2] = 1

    @model_validator(mode="after")
    def _has_content(self) -> _Audio:
        if self.encoding == "opus" and not self.packets_base64:
            raise ValueError("opus 裸包要放在 packets_base64 里；有 Ogg 容器的请用 ogg")
        if self.encoding != "opus" and not self.data_base64:
            raise ValueError("缺少 data_base64")
        return self

    def clip(self) -> AudioClip:
        return AudioClip(self.encoding, self.data_base64, tuple(self.packets_base64), self.sample_rate, self.channels)


# Siri 的文字里会有给它自己的合成用的记号，例如 \x1b\pause=500\（2026-12-24 书房录制）
_LEAD_S = 3  # 边合成边送时，送出去的声音最多比播放早这么多秒
_SPEECH_MARK = re.compile(r"\x1b\\[^\\]*\\")


class _Siri(_Message):
    transcript: str | None = None
    reply_text: str | None = None
    summary: Any = None
    audio: _Audio | None = None

    def result(self) -> SiriResult:
        reply = self.reply_text and _SPEECH_MARK.sub("", self.reply_text)
        return SiriResult(self.transcript, reply, self.summary, self.audio and self.audio.clip())


# 上游能看到、本服务看不到的时刻，Unix 毫秒
_Times = dict[
    Literal["speech_start", "speech_end", "apple_sent", "apple_replied", "playback_start", "playback_end"], int
]


class _Request(_Message):
    request_id: str = ""
    session_id: str = ""
    timestamp: str | None = None
    language: str = "zh-CN"
    audio: _Audio | None = None
    text: str | None = None
    siri: _Siri = _Siri()
    context: dict[str, str] = {}
    reply_mode: Literal["passthrough", "rewrite_text_own_tts"] | None = None
    times: _Times = {}
    include_audio: bool = True
    follow_up: bool = False


class _LiveAudio(_Message):
    encoding: Literal["opus"] = "opus"
    channels: Literal[1, 2] = 1


class _LiveStart(_Request):
    audio: _LiveAudio = _LiveAudio()


class _Batch(_Message):
    packets_base64: list[Base64]


class _LaterNews(_Message):
    siri: _Siri | None = None
    times: _Times = {}
    include_audio: bool = True


def _validate[M: _Message](model: type[M], body: Any) -> M:
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        lines = [f"{'.'.join(map(str, place)) or '整体'}：{reason}" for place, reason in problems(exc)]
        raise BadRequest("；".join(lines)) from None


def parse_clip(audio: Any) -> AudioClip:
    return _validate(_Audio, audio).clip()


def parse_siri(siri: Any) -> SiriResult:
    return _validate(_Siri, siri).result()


def parse_news(body: Any) -> tuple[LaterNews, bool]:
    """返回补报的内容，以及是否要在回复里直接带上音频包。"""
    message = _validate(_LaterNews, body)
    return LaterNews(message.siri and message.siri.result(), dict(message.times)), message.include_audio


def parse(body: Any) -> tuple[VoiceRequest, bool]:
    """返回请求，以及是否要在回复里直接带上音频包。"""
    message = _validate(_Request, body)
    request = VoiceRequest(
        request_id=message.request_id or uuid.uuid4().hex,
        session_id=message.session_id or uuid.uuid4().hex,
        language=message.language,
        timestamp=message.timestamp,
        audio=message.audio and message.audio.clip(),
        text=(message.text or "").strip() or None,
        siri=message.siri.result(),
        context=message.context,
        forced_mode=ReplyMode(message.reply_mode) if message.reply_mode else None,
        times=dict(message.times),
        follow_up=message.follow_up,
    )
    return request, message.include_audio


class LiveRequest:
    """边说边送的一句话，收齐之后和整段送来的请求一样。"""

    def __init__(self, start: dict[str, Any]) -> None:
        self._start = start
        self._packets: list[str] = []
        self.channels = _validate(_LiveStart, start).audio.channels

    def add(self, message: dict[str, Any]) -> list[bytes]:
        packets = _validate(_Batch, message).packets_base64
        self._packets += message["packets_base64"]
        return packets

    def finish(self, end: dict[str, Any]) -> dict[str, Any]:
        """end 里可以带 start 时还不知道的内容。"""
        body = self._start | end
        body["times"] = (self._start.get("times") or {}) | (end.get("times") or {})
        body["audio"] = {"encoding": "opus", "channels": self.channels, "packets_base64": self._packets}
        del body["type"]
        return body


async def render_live(plan: ReplyPlan, include_audio: bool, *, early: bool = False) -> AsyncIterator[dict[str, Any]]:
    """声音合成出一点就送一点。

    还在合成时，送出去的最多比播放早 _LEAD_S 秒：一下子全送出去的话，那边存着好几秒没播的声音，
    这边不补空白，下一句又合成得慢，就会很久没有消息，超过代理要求的 8 秒（2026-12-24 实测 8.3 秒）。
    """
    first = render(plan, include_audio=False)
    if early and (audio := first["audio"]):
        audio.pop("duration_ms", None)
        audio.pop("packet_count", None)
    yield {"type": "plan", **first}
    if plan.audio and include_audio:
        began, sent = time.monotonic(), 0
        async for ready in plan.audio.follow():
            for packets in batched(render_packets(ready), 1000 // FRAME_MS):
                ahead = sent * FRAME_MS / 1000 - (time.monotonic() - began)
                if ahead > _LEAD_S and not plan.audio.finished:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(plan.audio.done(), ahead - _LEAD_S)
                yield {"type": "audio", "packets_base64": packets}
                sent += len(packets)
    yield {"type": "done"}


def render(plan: ReplyPlan, include_audio: bool) -> dict[str, Any]:
    decision, heard = plan.decision, plan.asr
    return {
        "version": 1,
        "request_id": plan.request_id,
        "session_id": plan.session_id,
        "mode": plan.mode,
        "text": plan.text,
        "language": plan.language,
        "apple_reply": plan.apple_reply,
        "listen_after": plan.listen_after,
        "homekit": [{"name": item.name, "action": item.action} for item in plan.homekit],
        "audio": _render_audio(plan.audio, include_audio) if plan.audio else None,
        "degraded": [*plan.degraded, "tts_cut"] if plan.audio and plan.audio.cut else plan.degraded,
        "actions": [
            {
                "device": action.command.device_id,
                "device_name": action.command.device_name,
                "action": action.command.action,
                "entity_id": action.command.entity_id,
                "service": action.command.service,
                "ok": action.ok,
                "reason": action.reason,
            }
            for action in plan.actions
        ],
        "debug": {
            "own_text": heard.text if heard else None,
            "asr_backend": heard.backend if heard else None,
            "asr_status": heard.status if heard else None,
            "asr_confidence": heard.confidence if heard else None,
            "asr_detail": heard.detail if heard else None,
            "asr_attempts": [asdict(attempt) for attempt in heard.attempts] if heard else [],
            "follow_up": plan.follow_up,
            "siri_transcript": plan.siri.transcript,
            "siri_reply_text": plan.siri.reply_text,
            "text_source": plan.text_source,
            "transcript_conflict": plan.transcript_conflict,
            **render_decision(decision),
            "connector": plan.connector,
            "connector_attempts": plan.connector_attempts,
            **({"memory_stats": plan.memory_stats} if plan.memory_stats else {}),
            "tts_backend": plan.audio.backend if plan.audio else None,
            "timings_ms": plan.timings_ms,
            **({"voice_timing": plan.voice_timing} if plan.voice_timing else {}),
            "steps": [asdict(step) for step in plan.steps],
            "times": plan.times,
        },
    }


def render_decision(decision: Decision | None) -> dict[str, Any]:
    return {
        "category": decision.category if decision else None,
        "confidence": decision.confidence if decision else None,
        "reason": decision.reason if decision else None,
        "decided_by": decision.by if decision else None,
        "matched": decision.matched if decision else [],
        "device_note": decision.device_note if decision else None,
        "jev": asdict(decision.jev) if decision and decision.jev else None,
        "highlights": [asdict(highlight) for highlight in decision.highlights] if decision else [],
    }


def render_packets(packets: Iterable[bytes]) -> list[str]:
    return [base64.b64encode(packet).decode() for packet in packets]


def _render_audio(audio: SpeechAudio, include_audio: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": audio.audio_id,
        "url": f"/v1/audio/{audio.audio_id}",
        "codec": "opus",
        "sample_rate": OPUS_RATE,
        "channels": 1,
        "frame_ms": FRAME_MS,
        "pre_skip": audio.pre_skip,
    }
    if audio.finished:
        body |= {"duration_ms": len(audio.packets) * FRAME_MS, "packet_count": len(audio.packets)}
    if include_audio:
        body["packets_base64"] = render_packets(audio.packets)
    return body
