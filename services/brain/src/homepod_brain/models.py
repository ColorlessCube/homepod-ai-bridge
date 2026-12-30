"""各模块之间传递的数据：请求、识别结果、分流决定、设备动作、回复计划。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal


class Category(StrEnum):
    PASS_TO_SIRI = "pass_to_siri"
    LOCAL_HOME_CONTROL = "local_home_control"
    COMPLEX_QUESTION = "complex_question"
    FAST_QA = "fast_qa"


class ReplyMode(StrEnum):
    PASSTHROUGH = "passthrough"
    REWRITE_TEXT_OWN_TTS = "rewrite_text_own_tts"
    OWN_REPLY_OWN_TTS = "own_reply_own_tts"
    OWN_REPLY_KEEP_SIRI_TTS = "own_reply_keep_siri_tts"
    HOMEPOD_CONTROL = "homepod_control"
    ERROR = "error"


class AsrStatus(StrEnum):
    OK = "ok"
    PROVIDED = "provided"  # 调用方直接给了文字，没有经过识别
    LOW_CONFIDENCE = "low_confidence"
    NO_SPEECH = "no_speech"
    TIMEOUT = "timeout"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"  # 没有配置识别，或请求里没有音频

    @property
    def usable(self) -> bool:
        return self in (AsrStatus.OK, AsrStatus.PROVIDED)


@dataclass(frozen=True)
class AudioClip:
    """一段原始编码的音频。

    encoding 为 "opus" 时内容在 packets 里（没有容器的裸包），其余编码在 data 里：
    "pcm_s16le" 是没有文件头的采样，"test-text" 是测试识别用的 UTF-8 文字，
    其他值（wav、ogg、mp3 等）只作说明，由解码器按内容识别容器。
    """

    encoding: str
    data: bytes = b""
    packets: tuple[bytes, ...] = ()
    sample_rate: int = 16000
    channels: int = 1


@dataclass(frozen=True)
class SiriResult:
    transcript: str | None = None
    reply_text: str | None = None
    summary: object = None
    audio: AudioClip | None = None


@dataclass(frozen=True)
class Turn:
    """同一台设备的上一轮由谁回答。kind 为 answered 时带着问答，追问时交给问答服务。"""

    kind: Literal["answered", "siri", "other"]
    category: Category | None = None
    question: str = ""
    answer: str = ""
    listen: bool = False  # 这一轮说完有没有接着听


@dataclass(frozen=True)
class VoiceRequest:
    request_id: str
    session_id: str
    language: str = "zh-CN"
    timestamp: str | None = None
    audio: AudioClip | None = None
    text: str | None = None
    siri: SiriResult = field(default_factory=SiriResult)
    context: dict[str, str] = field(default_factory=dict)
    # 上游可以直接要求放行或只换声音；这时不分流，也不执行任何动作
    forced_mode: ReplyMode | None = None
    times: dict[str, int] = field(default_factory=dict)
    follow_up: bool = False  # HomePod 说完上一轮后继续听到的话
    earlier: Turn | None = None  # 同一台设备的上一轮，只在追问时填


@dataclass(frozen=True)
class LaterNews:
    """一次请求处理完之后，上游才知道的事：Siri 的结果、播放开始的时刻等。"""

    siri: SiriResult | None = None
    times: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class AsrSegment:
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class AsrAttempt:
    backend: str
    status: AsrStatus
    ms: int


@dataclass(frozen=True)
class AsrResult:
    status: AsrStatus
    text: str = ""
    confidence: float | None = None
    segments: tuple[AsrSegment, ...] = ()
    detail: str | None = None
    backend: str | None = None
    attempts: tuple[AsrAttempt, ...] = ()


@dataclass(frozen=True)
class DeviceCommand:
    device_id: str
    device_name: str
    action: str
    entity_id: str
    service: str
    data: dict[str, object] = field(default_factory=dict)
    say: str | None = None
    homekit_name: str | None = None

    @property
    def homekit_action(self) -> HomeKitAction | None:
        if self.homekit_name and self.action in ("turn_on", "turn_off"):
            return HomeKitAction(self.homekit_name, "on" if self.action == "turn_on" else "off")
        return None


@dataclass(frozen=True)
class HomeKitAction:
    name: str
    action: Literal["on", "off"]


@dataclass(frozen=True)
class ActionResult:
    command: DeviceCommand
    ok: bool
    reason: str | None = None  # not_found、unavailable、timeout、unreachable、unauthorized、rejected


class DecidedBy(StrEnum):
    RULE = "rule"  # 命中了设备说法或固定规则
    JEV = "jev"
    DEFAULT = "default"  # 什么都没命中


@dataclass(frozen=True)
class JevAnswer:
    status: str  # ok、unsure、timeout、failed
    choice: str | None = None  # 合计最高的那一方里，概率最高的一项
    probabilities: dict[str, float] = field(default_factory=dict)
    share: float | None = None  # 交给同一方的几项合计，拿它跟门槛比


@dataclass(frozen=True)
class Highlight:
    """原话里起了作用的几个字，包含开头、不包含结尾。"""

    start: int
    end: int
    kind: str  # device、action、rule、blocker
    id: str
    name: str


@dataclass(frozen=True)
class Decision:
    text: str
    category: Category
    confidence: float
    reason: str
    commands: tuple[DeviceCommand, ...] = ()
    by: DecidedBy = DecidedBy.RULE
    matched: tuple[str, ...] = ()  # 命中的规则或设备的编号
    device_note: str | None = None  # 提到了设备却不执行的原因
    jev: JevAnswer | None = None
    highlights: tuple[Highlight, ...] = ()


@dataclass(frozen=True)
class Step:
    """流程里的一步；at 是开始的时刻，Unix 毫秒。"""

    name: str
    at: int
    ms: int


class SpeechAudio:
    """可以交给上游的语音：48 kHz 单声道、每包 20 毫秒的 Opus。合成的同时一点点变长，出声之后随时可以从头取。"""

    def __init__(self, audio_id: str, backend: str, pre_skip: int) -> None:
        self.audio_id = audio_id
        self.backend = backend
        self.pre_skip = pre_skip
        self.packets: list[bytes] = []
        self.ogg = b""  # 合成完才有
        self.finished = False
        self.cut = False  # 说到一半来源断了，后面的没有声音
        self._changed = asyncio.Event()

    def add(self, packets: list[bytes]) -> None:
        self.packets += packets
        self._tell()

    def finish(self, ogg: bytes, cut: bool) -> None:
        self.ogg, self.cut, self.finished = ogg, cut, True
        self._tell()

    async def begun(self) -> bool:
        """等到出声；一点声音都没有就结束了，返回 False。"""
        while not self.packets and not self.finished:
            await self._changed.wait()
        return bool(self.packets)

    async def done(self) -> None:
        while not self.finished:
            await self._changed.wait()

    async def follow(self) -> AsyncIterator[list[bytes]]:
        """从头开始，每次给出新合成好的几包。"""
        given = 0
        while True:
            if given < len(self.packets):
                yield self.packets[given : (given := len(self.packets))]
            elif self.finished:
                return
            else:
                await self._changed.wait()

    def _tell(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


@dataclass
class ReplyPlan:
    request_id: str
    session_id: str
    mode: ReplyMode
    text: str | None = None
    language: str | None = None
    audio: SpeechAudio | None = None
    # 与理想结果的差距，例如 asr_timeout、tts_unavailable
    degraded: list[str] = field(default_factory=list)
    actions: list[ActionResult] = field(default_factory=list)
    homekit: list[HomeKitAction] = field(default_factory=list)
    decision: Decision | None = None
    asr: AsrResult | None = None
    text_source: str | None = None  # own_asr、provided、siri
    siri: SiriResult = field(default_factory=SiriResult)
    transcript_conflict: bool = False
    replace_siri_voice: bool = False  # 归 Siri 回答，但要换成自己的声音
    listen_after: bool = False  # HomePod 说完继续听，下一句是追问
    follow_up: bool = False
    connector: str | None = None
    connector_attempts: list[dict[str, object]] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    voice_timing: dict[str, int] = field(default_factory=dict)
    memory_stats: dict[str, int] = field(default_factory=dict)
    times: dict[str, int] = field(default_factory=dict)  # 上游报来的时刻，Unix 毫秒

    @property
    def apple_reply(self) -> str:
        """上游怎样对待 Apple 的回复；丢弃时连同它要执行的设备动作一起丢弃。"""
        if self.mode not in (ReplyMode.PASSTHROUGH, ReplyMode.REWRITE_TEXT_OWN_TTS):
            return "discard"
        return "replace_voice" if self.replace_siri_voice else "use"

    @property
    def timings_ms(self) -> dict[str, int]:
        return {step.name: step.ms for step in self.steps}
