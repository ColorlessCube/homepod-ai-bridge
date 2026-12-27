"""回复规划：决定用哪种回复模式，补上文字和声音，能力不足时给出降级后的计划。"""

from __future__ import annotations

from .config import Reply
from .models import ActionResult, Category, DeviceCommand, HomeKitAction, ReplyMode, ReplyPlan, SiriResult
from .text import has_cjk
from .tts import Speaker


class ReplyPlanner:
    def __init__(self, config: Reply, speaker: Speaker) -> None:
        self._config = config
        self._speaker = speaker

    def passthrough(self, plan: ReplyPlan) -> None:
        plan.mode, plan.text, plan.language, plan.audio = ReplyMode.PASSTHROUGH, None, None, None

    async def siri_answers(self, plan: ReplyPlan, siri: SiriResult) -> None:
        """这句话归 Siri 回答：原样放行，或按配置只换声音。"""
        if self._config.modes[Category.PASS_TO_SIRI] is ReplyMode.REWRITE_TEXT_OWN_TTS:
            await self.rewrite(plan, siri)
        else:
            self.passthrough(plan)

    async def rewrite(self, plan: ReplyPlan, siri: SiriResult) -> None:
        """文字一字不改，只换成自己的声音。Siri 还没回复时先放行，等上游补报了再换；合成失败就用 Siri 原来的声音。"""
        plan.replace_siri_voice = True
        if not siri.reply_text:
            self.passthrough(plan)
            return
        audio = await self._speaker.say(siri.reply_text)
        if audio is None:
            plan.degraded.append("tts_unavailable")
            plan.replace_siri_voice = False
            self.passthrough(plan)
            return
        plan.mode, plan.text, plan.audio = ReplyMode.REWRITE_TEXT_OWN_TTS, siri.reply_text, audio
        plan.language = _language(plan.text)

    async def own_answer(self, plan: ReplyPlan, category: Category, text: str) -> None:
        plan.mode, plan.text = self._config.modes[category], text
        plan.language = _language(plan.text)
        if plan.mode is ReplyMode.OWN_REPLY_KEEP_SIRI_TTS:
            return
        plan.audio = await self._speaker.say(text)
        if plan.audio is None:
            plan.degraded.append("tts_unavailable")
            if self._config.siri_tts_supported:
                plan.mode = ReplyMode.OWN_REPLY_KEEP_SIRI_TTS

    async def failure(self, plan: ReplyPlan, text: str) -> None:
        plan.mode, plan.text, plan.language = ReplyMode.ERROR, text, _language(text)
        plan.audio = await self._speaker.say(text)
        if plan.audio is None:
            plan.degraded.append("tts_unavailable")

    def stopped(self, plan: ReplyPlan) -> None:
        """用户叫停：一小段空白，HomePod 安静结束。文字不能空，空了代理不放后面的声音。"""
        plan.mode, plan.text, plan.language = ReplyMode.OWN_REPLY_OWN_TTS, "好的。", "zh-CN"
        plan.audio = self._speaker.blank()

    def homepod_control(
        self, plan: ReplyPlan, commands: tuple[DeviceCommand, ...], actions: list[HomeKitAction]
    ) -> None:
        """交给 HomePod 本机执行的开关控制：不经 Home Assistant，不发声音，文字只记进记录。"""
        plan.actions = [ActionResult(command, ok=True, reason="on_homepod") for command in commands]
        plan.homekit = actions
        plan.mode = ReplyMode.HOMEPOD_CONTROL
        plan.text = self.action_summary(plan.actions)
        plan.language = _language(plan.text)
        plan.audio = None

    def chime(self, plan: ReplyPlan, text: str) -> None:
        """经 Home Assistant 执行成功且没有自定义回复语时，送短提示音代替念字。"""
        plan.mode, plan.text, plan.language = ReplyMode.OWN_REPLY_OWN_TTS, text, _language(text)
        plan.audio = self._speaker.chime()

    def action_summary(self, results: list[ActionResult]) -> str:
        return "".join(dict.fromkeys(map(self.action_text, results)))

    def action_text(self, result: ActionResult) -> str:
        messages, command = self._config.messages, result.command
        if not result.ok:
            template = messages[result.reason or "rejected"]
        else:
            template = command.say or messages.get(command.action, messages["action_done"])
        return template.replace("{device}", command.device_name)

    @property
    def no_answer_text(self) -> str:
        return self._config.messages["no_answer"]


def _language(text: str) -> str:
    return "zh-CN" if has_cjk(text) else "en-US"
