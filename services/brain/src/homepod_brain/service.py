"""运行中的服务：当前的设置和业务对象、最近的请求、请求记录。换设置时整套重建，正在处理的请求用旧的做完。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from typing import Any

import aiohttp

from . import secrets as secret_store
from . import upstream
from .asr import Hearing
from .assistant import Assistant
from .config import Config
from .logs import event
from .models import AudioClip, Category, DeviceCommand, LaterNews, ReplyMode, ReplyPlan, Turn, VoiceRequest
from .pipeline import Brain
from .records import Entry, Records
from .settings import Settings
from .tts import Spoken
from .tts.credentials import problem as voice_problem
from .usage import Usage
from .web import BadRequest

log = logging.getLogger(__name__)
_RECENT = 100  # 上游补报 Siri 的结果时、界面重发控制请求时，要找得到原来的那次
# HomePod 说完后等 10.8 秒没有回应，就断开重连，把同一段录音原样再送一遍，会话和编号都是新的（2026-12-24 书房实测）
_SENT_AGAIN_WITHIN = 30


@dataclass
class _Recent:
    record_id: int
    request: dict[str, Any]
    siri: dict[str, Any]
    brain: Brain  # 补报的也用当时的设置处理，中途改设置不影响已经答应上游的事
    audio: AudioClip | None  # 只记边说边送的：只有 HomePod 会重发，整段送的是工具和测试
    plan: ReplyPlan | None = None
    working: asyncio.Lock = field(default_factory=asyncio.Lock)  # 补报要等前面的做完，按到达的先后处理


@dataclass(frozen=True)
class ControlResult:
    ok: bool
    reason: str | None
    text: str  # 给人看的结果
    state: str | None  # 执行后的状态，取不到时为空


class Service:
    def __init__(self, settings: Settings, http: aiohttp.ClientSession) -> None:
        self.settings = settings
        self.spoken: Spoken = OrderedDict()
        self.http = http
        self.usage = Usage(settings.config.timezone)
        config = settings.config
        self.assistant = Assistant(config.assistant, settings.data_dir, config.timezone, http, self.usage)
        self.brain = self.new_brain(config)
        self.records = _open_records(settings)
        self._recent: OrderedDict[str, _Recent] = OrderedDict()
        self._controls: OrderedDict[str, tuple[str, str, asyncio.Task[ControlResult]]] = OrderedDict()
        self._turns: OrderedDict[str, Turn] = OrderedDict()  # 每台设备的上一轮
        self._talking: dict[str, asyncio.Task[Any]] = {}  # 每台设备正在处理的那一句
        self._last_id = 0
        self._changing = asyncio.Lock()
        self._preparing = asyncio.create_task(self.brain.prepare_replies())
        self._saving: set[asyncio.Task[None]] = set()
        self._writing = asyncio.Lock()  # 同一条先后存几次时，后一次要最后写进去
        self.version = 0  # 记录每存一次加一，界面靠它知道有没有新的
        self._stored = asyncio.Event()

    def new_brain(self, config: Config) -> Brain:
        return Brain(config, self.http, self.spoken, self.usage, self.assistant)

    async def close(self) -> None:
        self._preparing.cancel()
        await asyncio.gather(self._preparing, return_exceptions=True)
        await self.brain.speaker.close()
        await self.assistant.close()
        await asyncio.gather(*self._saving, return_exceptions=True)
        if self.records:
            await asyncio.to_thread(self.records.close)

    async def process(
        self,
        request: VoiceRequest,
        body: dict[str, Any],
        hearing: Hearing | None = None,
        ended_at: float | None = None,
        on_ready: Callable[[ReplyPlan], None] | None = None,
    ) -> ReplyPlan:
        """计划里有声音时，出声就返回，后面的还在合成。"""
        self._last_id = max(self._last_id + 1, time.time_ns() // 1000)
        record_id = self._last_id
        recent = _Recent(
            record_id, body, body.get("siri") or {}, self.brain, request.audio if ended_at is not None else None
        )
        earlier = self._sent_before(recent)
        # 先记下再处理：识别和问答要几秒，Siri 的结果可能先到
        self._recent[request.request_id] = recent
        if len(self._recent) > _RECENT:
            self._recent.popitem(last=False)
        device = request.context.get("device")
        if device:
            self.interrupt(device)
            if task := asyncio.current_task():
                self._talking[device] = task
        if request.follow_up and device:
            request = replace(request, earlier=self._turns.get(device))
        heard: list[ReplyPlan] = []
        sent: list[bool] = []

        def on_heard(plan: ReplyPlan) -> None:
            heard.append(plan)
            self._save(recent, plan, working=True)

        def ready(plan: ReplyPlan) -> None:
            sent.append(True)
            if on_ready:
                on_ready(plan)

        try:
            async with recent.working:
                recent.plan = await _same_plan(earlier, request) if earlier else None
                if recent.plan is None:
                    recent.plan = await recent.brain.handle(
                        request, hearing, ended_at, ready if on_ready else None, on_heard
                    )
                self._save(recent, recent.plan)
        except asyncio.CancelledError:
            if heard and sent:
                # 已经开始说了才被打断或断开：Apple 的回复已经丢弃，记下说到哪里
                heard[0].degraded.append("interrupted")
                recent.plan = heard[0]
                self._save(recent, heard[0])
            elif heard and self.records:
                # 代理没等到计划就走了，会放行 Apple 的回复，这一句不留记录
                self._spawn(self._forget(self.records, recent.record_id))
            raise
        finally:
            if device and self._talking.get(device) is asyncio.current_task():
                del self._talking[device]
        if device:
            self._turns[device] = _turn(recent.plan)
            self._turns.move_to_end(device)
            if len(self._turns) > _RECENT:
                self._turns.popitem(last=False)
        return recent.plan

    def interrupt(self, device: str) -> None:
        """同一台设备说了新的一句：还在进行的那一轮马上停下，助手中止，声音结束。"""
        task = self._talking.pop(device, None)
        if task and not task.done() and task is not asyncio.current_task():
            event(log, logging.INFO, "interrupted", device=device)
            task.cancel()

    def _sent_before(self, recent: _Recent) -> _Recent | None:
        since = recent.record_id - _SENT_AGAIN_WITHIN * 1_000_000
        for earlier in reversed(self._recent.values()):
            if recent.audio and earlier.audio == recent.audio and earlier.record_id > since:
                return earlier
        return None

    async def add_news(self, request_id: str, news: LaterNews, body: dict[str, Any]) -> ReplyPlan | None:
        """可以分几次补报，这次没提到的保持原样。不认识的请求返回 None：太久以前的，或者服务重启过。"""
        recent = self._recent.get(request_id)
        if recent is None:
            return None
        async with recent.working:
            if recent.plan is None:
                return None
            if news.siri:
                recent.siri = recent.siri | {key: value for key, value in body["siri"].items() if value is not None}
                news = replace(news, siri=upstream.parse_siri(recent.siri))
            await recent.brain.add_news(recent.plan, news)
            self._save(recent, recent.plan)
        return recent.plan

    async def control(self, request_id: str, device: str, action: str) -> ControlResult:
        """界面上直接控制设备。同一个编号只执行一次，再来就等着拿同一份结果：网络断了重发，不能多喂一次。"""
        if request_id in self._controls:
            *before, task = self._controls[request_id]
            if before != [device, action]:
                raise BadRequest("这个编号已经用来控制过别的，换一个")
        else:
            commands = self.brain.classifier.all_commands()
            command = next((c for c in commands if (c.device_id, c.action) == (device, action)), None)
            if command is None:
                raise BadRequest("设置里没有这个设备或动作，或者设备已经停用")
            if self.brain.home is None:
                raise BadRequest("没有配置 Home Assistant")
            task = asyncio.create_task(self._control(self.brain, command))
            self._controls[request_id] = (device, action, task)
            if len(self._controls) > _RECENT:
                self._controls.popitem(last=False)
        return await asyncio.shield(task)

    async def _control(self, brain: Brain, command: DeviceCommand) -> ControlResult:
        result = await brain.execute(command)
        event(
            log,
            logging.INFO,
            "control",
            device=command.device_id,
            action=command.action,
            ok=result.ok,
            why=result.reason,
        )
        state = None if result.reason == "unreachable" else await brain.home.state(command.entity_id)
        return ControlResult(result.ok, result.reason, brain.planner.action_text(result), state)

    async def _retire(self, brain: Brain) -> None:
        # 旧请求可能还在等 Pi，等这一轮的所有句子完成再关闭连接。
        for recent in list(self._recent.values()):
            if recent.brain is brain and recent.working.locked():
                async with recent.working:
                    pass
        await brain.speaker.close()

    async def change_settings(self, patch: dict[str, Any]) -> None:
        """先校验并保存设置（以及可选的 secrets），再热重建业务对象；任何一步失败保持原样。"""
        body = dict(patch)
        secret_patch = body.pop("secrets", None)
        if secret_patch is not None and not isinstance(secret_patch, dict):
            raise BadRequest("secrets 要是键值对")
        async with self._changing:
            changes, config = self.settings.with_patch(body) if body else (self.settings.changes, self.settings.config)
            for name in config.tts.order:
                if reason := voice_problem(config.tts.backends[name], config.assistant, secret_patch):
                    raise BadRequest(reason)
            if secret_patch:
                try:
                    await asyncio.to_thread(secret_store.update, secret_patch)
                except ValueError as exc:
                    raise BadRequest(str(exc)) from None
            brain = await asyncio.to_thread(self.new_brain, config)
            if body:
                await asyncio.to_thread(self.settings.save, changes, config)
            previous, self.brain = self.brain, brain
            if previous.speaker.cloud_enabled:
                self._spawn(self._retire(previous))
            self.assistant.configure(config.assistant)
            self._preparing.cancel()
            self._preparing = asyncio.create_task(brain.prepare_replies())
        event(
            log,
            logging.INFO,
            "settings_changed",
            patch=body,
            secrets_updated=sorted(secret_patch) if secret_patch else [],
        )

    async def change_secrets(self, patch: dict[str, Any]) -> None:
        await self.change_settings({"secrets": patch})

    async def changed_after(self, version: int, timeout_s: float) -> None:
        """记录还是这个版本时，等到再存一次或者超时。"""
        if version == self.version:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout_s):
                    await self._stored.wait()

    def _save(self, recent: _Recent, plan: ReplyPlan, *, working: bool = False) -> None:
        """放在后台存，不耽误回复。界面马上能看到现在的样子，声音合成完再存一次带上声音。"""
        if self.records is None:
            return
        self._spawn(self._write(self.records, recent, plan, working))
        if not working and plan.audio and not plan.audio.finished:
            self._spawn(self._write(self.records, recent, plan, after_audio=True))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._saving.add(task)
        task.add_done_callback(self._saving.discard)

    async def _write(
        self, records: Records, recent: _Recent, plan: ReplyPlan, working: bool = False, after_audio: bool = False
    ) -> None:
        if after_audio and plan.audio:
            await plan.audio.done()
        # 排上队再取内容：同一条的几次按先后写进去，后写的是最新的
        async with self._writing:
            if working and recent.plan is not None:
                return  # 回复已经有了，不用再显示处理中
            audio = plan.audio
            ogg = audio.ogg if audio and audio.finished else None
            entry = Entry(recent.record_id, upstream.render(plan, False), recent.request, recent.siri, ogg, working)
            try:
                await asyncio.to_thread(records.save, entry)
            except sqlite3.Error as exc:
                event(log, logging.WARNING, "record_not_saved", error=str(exc))
                return
        self._tell()

    async def _forget(self, records: Records, record_id: int) -> None:
        async with self._writing:
            with contextlib.suppress(sqlite3.Error):
                await asyncio.to_thread(records.delete, record_id)
        self._tell()

    def _tell(self) -> None:
        self.version += 1
        self._stored.set()
        self._stored = asyncio.Event()


def _turn(plan: ReplyPlan) -> Turn:
    """追问时怎样接上这一轮。"""
    if plan.apple_reply != "discard":
        return Turn("siri", listen=plan.listen_after)
    decision = plan.decision
    if plan.connector and decision and decision.category in (Category.FAST_QA, Category.COMPLEX_QUESTION):
        if plan.mode in (ReplyMode.OWN_REPLY_OWN_TTS, ReplyMode.OWN_REPLY_KEEP_SIRI_TTS):
            return Turn("answered", decision.category, decision.text, plan.text or "")
    return Turn("other")


async def _same_plan(earlier: _Recent, request: VoiceRequest) -> ReplyPlan | None:
    """同一段录音再送来时，设备已经动过就沿用上次的计划，不能多喂一次；没动过的重新处理。"""
    async with earlier.working:
        plan = earlier.plan
    if plan is None or not plan.actions or plan.homekit:
        return None
    event(log, logging.WARNING, "sent_again", request_id=request.request_id, earlier=plan.request_id)
    return replace(
        plan,
        request_id=request.request_id,
        session_id=request.session_id,
        siri=request.siri,
        times=dict(request.times),
        degraded=[*(code for code in plan.degraded if code != "sent_again"), "sent_again"],
    )


def _open_records(settings: Settings) -> Records | None:
    options = settings.config.records
    if not options.keep:
        return None
    try:
        return Records(settings.data_dir, options.keep, options.audio)
    except (OSError, sqlite3.Error) as exc:
        event(log, logging.WARNING, "records_unavailable", directory=str(settings.data_dir), error=str(exc))
        return None
