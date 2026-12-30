"""一次请求的完整流程：识别 → 分流 → 执行 → 回复计划。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

import aiohttp

from . import asr, home, tts
from .assistant import Assistant, Reply
from .config import Config
from .intent import RuleClassifier, build_jev
from .logs import event
from .models import (
    ActionResult,
    AsrResult,
    AsrStatus,
    Category,
    DecidedBy,
    Decision,
    DeviceCommand,
    LaterNews,
    ReplyMode,
    ReplyPlan,
    SpeechAudio,
    Step,
    VoiceRequest,
)
from .planner import ReplyPlanner
from .text import Sentences, normalize, sayings, speakable, without_wake_word
from .usage import Usage

log = logging.getLogger(__name__)


class Brain:
    def __init__(
        self, config: Config, http: aiohttp.ClientSession, spoken: tts.Spoken, usage: Usage, assistant: Assistant
    ) -> None:
        self._config = config
        self.recognizer = asr.build(config.asr, http, usage)
        self.home = home.build(config, http, usage)
        self.assistant = assistant
        self.speaker = tts.build(config.tts, http, spoken, usage, config.assistant)
        self.planner = ReplyPlanner(config.reply, self.speaker)
        self.jev = build_jev(config.jev, http, usage)
        self.classifier = RuleClassifier(
            config.classifier, config.devices, config.classifier.rules, has_jev=self.jev is not None
        )
        self._stop = sayings(config.assistant.stop_phrases)

    def status(self) -> dict[str, object]:
        """各项能力是否配置好；不访问外部服务。"""
        return {
            "asr": self.recognizer.order,
            "apple_send": self._config.apple.send,
            "jev": self.jev is not None,
            "home_assistant": self._config.home_assistant.backend if self.home else None,
            "assistant": self.assistant.ready,
            "tts": self.speaker.backends,
        }

    async def prepare_replies(self) -> None:
        """提前合成自定义回复语。带家庭名称的命令混在其他命令里时也可能朗读。"""
        # 设置改动不应触发计费，也不应把设备名批量交给外部云服务。
        if self.speaker.cloud_enabled:
            return
        await self.speaker.prepare_notice()
        texts = [
            self.planner.action_text(ActionResult(command, ok=True))
            for command in self.classifier.all_commands()
            if command.say
        ]
        spoken = []
        for text in dict.fromkeys(texts):
            spoken.append(await self.speaker.say(text))
            if spoken[-1]:
                await spoken[-1].done()
        ready = [audio for audio in spoken if audio and not audio.cut]
        event(log, logging.INFO, "replies_prepared", wanted=len(spoken), ready=len(ready))

    async def handle(
        self,
        request: VoiceRequest,
        hearing: asr.Hearing | None = None,
        ended_at: float | None = None,
        on_ready: Callable[[ReplyPlan], None] | None = None,
        on_heard: Callable[[ReplyPlan], None] | None = None,
    ) -> ReplyPlan:
        """计划里有声音时，出声就返回，后面的还在合成。on_heard 在听出文字、还没有判断时调用。"""
        plan = ReplyPlan(request.request_id, request.session_id, ReplyMode.PASSTHROUGH)
        plan.siri, plan.times, plan.follow_up = request.siri, dict(request.times), request.follow_up
        arrived, started = _now_ms(), time.monotonic()
        try:
            await self._run(request, plan, hearing, ended_at, on_ready, on_heard)
        except Exception:
            log.exception("request_crashed", extra={"fields": {"request_id": request.request_id}})
            plan.degraded.append("internal_error")
            if plan.audio is None:
                self.planner.passthrough(plan)
            elif not plan.text:
                plan.text = self.planner.no_answer_text
        plan.steps.append(Step("total", arrived, _ms_since(started)))
        _log_plan(plan)
        return plan

    async def add_news(self, plan: ReplyPlan, news: LaterNews) -> None:
        """上游后来补报的事。归 Siri 回答、要换声音的，等的就是 Siri 的这份回复。"""
        plan.times |= news.times
        if news.siri is None:
            return
        plan.siri = news.siri
        if plan.asr and plan.asr.status.usable and news.siri.transcript:
            plan.transcript_conflict = normalize(news.siri.transcript) != normalize(plan.asr.text)
        if plan.replace_siri_voice and news.siri.reply_text != plan.text:
            with _timed(plan, "siri_tts"):
                await self.planner.rewrite(plan, news.siri)

    async def decide(self, text: str, plan: ReplyPlan, ask_jev: bool = True) -> Decision:
        """这句话交给谁；只判断，不执行。用时和没做到的记在 plan 里。"""
        with _timed(plan, "classify"):
            ass = self.assistant.ass_tools
            if ass and ass.save_request(text) is not None:
                return Decision(text, Category.COMPLEX_QUESTION, 1.0, "明确记入共享记忆", matched=("ass_save",))
            decision = self.classifier.classify(text)
            if ass and decision.by is DecidedBy.DEFAULT and ass.route(text):
                return Decision(text, Category.COMPLEX_QUESTION, 0.9, "ASS 查询", matched=("ass_query",))
        if self.jev and ask_jev and decision.by is DecidedBy.DEFAULT:
            with _timed(plan, "jev"):
                decision = await self.jev.judge(decision)
            if decision.jev.status in ("timeout", "failed"):
                plan.degraded.append(f"jev_{decision.jev.status}")
        return decision

    def stops(self, text: str) -> bool:
        """整句是“不要说了”“闭嘴”这类话。"""
        return self._stop.fullmatch(normalize(without_wake_word(text))) is not None

    async def _run(
        self,
        request: VoiceRequest,
        plan: ReplyPlan,
        hearing: asr.Hearing | None,
        ended_at: float | None,
        on_ready: Callable[[ReplyPlan], None] | None,
        on_heard: Callable[[ReplyPlan], None] | None,
    ) -> None:
        if request.forced_mode is ReplyMode.PASSTHROUGH:
            return
        if request.forced_mode is ReplyMode.REWRITE_TEXT_OWN_TTS:
            with _timed(plan, "tts"):
                await self.planner.rewrite(plan, request.siri)
            return

        earlier = request.earlier
        if earlier and earlier.kind == "siri":
            # 上一轮是 Siri 答的（地图、“还有什么可以帮你”），苹果那边有上下文；听不听照上一轮
            plan.listen_after = earlier.listen
            await self._leave_to_siri(request, plan)
            return
        text = await self._hear(request, plan, hearing)
        if text is None:
            await self._leave_to_siri(request, plan)
            return
        if on_heard:
            on_heard(plan)
        if self.stops(text):
            # 还在说的那一轮，服务收到这一句时已经停掉了
            self.planner.stopped(plan)
            plan.listen_after = False
            return
        answered = earlier and earlier.kind == "answered"
        plan.decision = await self.decide(text, plan, ask_jev=not answered)
        if answered and plan.decision.by is DecidedBy.DEFAULT:
            plan.decision = replace(plan.decision, category=earlier.category, reason="追问：接着上一轮的问答")
        plan.listen_after = self._listens(plan.decision)
        match plan.decision.category:
            case Category.PASS_TO_SIRI:
                await self._leave_to_siri(request, plan)
            case Category.LOCAL_HOME_CONTROL:
                await self._control_home(request, plan)
            case category:
                await self._assist(request, plan, category, ended_at, on_ready)

    def _listens(self, decision: Decision) -> bool:
        """说完要不要接着听。Jev 选的看那一项（听不清交给助手也不听）；其余自己回答的都听，设备命令不听，
        规则交给 Siri 的看规则。

        分流时就定下来，慢问答提前发出的计划里也带着：代理收到第一批声音就定下听不听。
        """
        if decision.by is DecidedBy.JEV and decision.jev and decision.jev.status == "ok":
            return self._config.jev.options[decision.jev.choice].listen_after
        match decision.category:
            case Category.FAST_QA | Category.COMPLEX_QUESTION:
                return True
            case Category.LOCAL_HOME_CONTROL:
                return False
        if decision.by is DecidedBy.RULE:
            rule = self._config.classifier.rules.get(decision.matched[0])
            return bool(rule and rule.listen_after)
        return False

    async def _hear(self, request: VoiceRequest, plan: ReplyPlan, hearing: asr.Hearing | None) -> str | None:
        if request.text:
            plan.asr, plan.text_source = AsrResult(AsrStatus.PROVIDED, request.text), "provided"
        else:
            with _timed(plan, "asr"):
                plan.asr = await self.recognizer.recognize(request.audio, request.language, hearing)
            plan.text_source = "own_asr"
        siri = request.siri.transcript
        if plan.asr.status.usable:
            plan.transcript_conflict = bool(siri) and normalize(siri) != normalize(plan.asr.text)
            return plan.asr.text
        plan.degraded.append(f"asr_{plan.asr.status}")
        # 追问时多半是没人接着说，Siri 会自己结束
        if siri and self._config.asr.on_failure == "use_siri_text" and not request.follow_up:
            plan.text_source = "siri"
            return siri
        plan.text_source = None
        return None

    async def _leave_to_siri(self, request: VoiceRequest, plan: ReplyPlan) -> None:
        with _timed(plan, "tts"):
            await self.planner.siri_answers(plan, request.siri)

    async def _control_home(self, request: VoiceRequest, plan: ReplyPlan) -> None:
        commands = plan.decision.commands
        homekit = [action for command in commands if (action := command.homekit_action)]
        if commands and len(homekit) == len(commands):
            self.planner.homepod_control(plan, commands, homekit)
            return
        if self.home is None:
            plan.degraded.append("home_assistant_not_configured")
            await self._leave_to_siri(request, plan)
            return
        with _timed(plan, "actions"):
            plan.actions = list(await asyncio.gather(*map(self.execute, commands)))
        all_ok = all(action.ok for action in plan.actions)
        if not all_ok:
            plan.degraded.append("action_failed")
        with _timed(plan, "tts"):
            spoken = [action for action in plan.actions if not action.ok or action.command.say]
            if not spoken:
                self.planner.chime(plan, self.planner.action_summary(plan.actions))
            elif any(action.ok for action in plan.actions):
                await self.planner.own_answer(plan, Category.LOCAL_HOME_CONTROL, self.planner.action_summary(spoken))
            else:
                await self.planner.failure(plan, self.planner.action_summary(spoken))

    async def execute(self, command: DeviceCommand) -> ActionResult:
        """一台设备出意外时只算它失败，不能丢掉其他设备已经完成的结果。"""
        try:
            return await self.home.execute(command)
        except Exception:
            log.exception("action_crashed", extra={"fields": {"device": command.device_id}})
            return ActionResult(command, ok=False, reason="rejected")

    async def _assist(
        self,
        request: VoiceRequest,
        plan: ReplyPlan,
        category: Category,
        ended_at: float | None,
        on_ready: Callable[[ReplyPlan], None] | None,
    ) -> None:
        """交给助手。边说边送时边想边说，整轮做完才返回；整段送时等它说完再合成。"""
        if not self.assistant.ready:
            plan.degraded.append("assistant_not_configured")
            await self._leave_to_siri(request, plan)
            return
        assert plan.decision is not None
        key = request.context.get("device") or request.session_id
        if (
            ended_at is None
            or on_ready is None
            or self._config.reply.modes[category] is not ReplyMode.OWN_REPLY_OWN_TTS
            or not self.speaker.backends
        ):
            with _timed(plan, "assistant"):
                reply = await self.assistant.ask(key, plan.decision.text, request.context)
            with _timed(plan, "tts"):
                await self._answered(plan, category, reply)
            return

        def on_start(audio: SpeechAudio) -> None:
            self.speaker.remember(audio)
            plan.mode, plan.audio = ReplyMode.OWN_REPLY_OWN_TTS, audio
            on_ready(replace(plan, text="好的。", language="zh-CN"))

        talk = tts.Talk(
            self.speaker, self._config.tts.opus_bitrate, ended_at + self._config.reply.silence_after_s, on_start
        )
        sentences, said = Sentences(), []

        def say(sentence: str) -> None:
            said.append(sentence)
            plan.text = "".join(said)
            talk.say(sentence)

        def on_text(delta: str) -> None:
            for sentence in sentences.feed(delta):
                say(sentence)

        talk.arm()
        try:
            with _timed(plan, "assistant"):
                reply = await self.assistant.ask(key, plan.decision.text, request.context, on_text)
            for sentence in sentences.flush() or ([] if said else [self.planner.no_answer_text]):
                say(sentence)
            talk.close()
            self._note(plan, reply)
            plan.language = "zh-CN"
            audio = await talk.started()
            if audio is None:
                await self._answered(plan, category, reply)
            else:
                await audio.done()  # 念完才算这一轮结束：插话取消的是这个任务，要能停下还在合成的句子
                plan.voice_timing = talk.voice_timing(ended_at)
        except (Exception, asyncio.CancelledError):
            talk.stop()
            plan.text = "".join(talk.said)  # 记录里写念到了哪里，模型多写的没念出来
            raise

    async def _answered(self, plan: ReplyPlan, category: Category, reply: Reply) -> None:
        self._note(plan, reply)
        if text := speakable(reply.text, self._config.reply.max_chars):
            await self.planner.own_answer(plan, category, text)
        else:
            await self.planner.failure(plan, self.planner.no_answer_text)

    def _note(self, plan: ReplyPlan, reply: Reply) -> None:
        plan.connector, plan.connector_attempts = "assistant", reply.tools
        plan.memory_stats = reply.memory_stats
        if reply.problem and "assistant_failed" not in plan.degraded:
            plan.degraded.append("assistant_failed")


@contextmanager
def _timed(plan: ReplyPlan, stage: str) -> Iterator[None]:
    at, started = _now_ms(), time.monotonic()
    try:
        yield
    finally:
        plan.steps.append(Step(stage, at, _ms_since(started)))


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _ms_since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _log_plan(plan: ReplyPlan) -> None:
    decision, heard = plan.decision, plan.asr
    event(
        log,
        logging.INFO,
        "request",
        request_id=plan.request_id,
        session_id=plan.session_id,
        own_text=heard.text if heard else None,
        asr_backend=heard.backend if heard else None,
        asr_status=heard.status if heard else None,
        asr_confidence=heard.confidence if heard else None,
        siri_text=plan.siri.transcript,
        text_source=plan.text_source,
        transcript_conflict=plan.transcript_conflict,
        category=decision.category if decision else None,
        confidence=decision.confidence if decision else None,
        reason=decision.reason if decision else None,
        device_note=decision.device_note if decision else None,
        jev=decision.jev.probabilities if decision and decision.jev else None,
        actions=[
            {"device": a.command.device_id, "action": a.command.action, "ok": a.ok, "reason": a.reason}
            for a in plan.actions
        ],
        connector_attempts=plan.connector_attempts,
        mode=plan.mode,
        reply_text=plan.text,
        tts_backend=plan.audio.backend if plan.audio else None,
        degraded=plan.degraded,
        timings_ms=plan.timings_ms,
    )
