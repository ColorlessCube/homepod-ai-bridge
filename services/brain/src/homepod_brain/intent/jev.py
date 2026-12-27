"""Jev：TypeSafe 的选择题模型，从固定选项里选一项并给出每一项的概率。只决定交给谁，不解析也不执行设备命令。"""

from __future__ import annotations

import logging
import time
from dataclasses import replace

import aiohttp

from ..config import Jev, secret
from ..logs import event
from ..models import DecidedBy, Decision, JevAnswer
from ..usage import Usage, explain

log = logging.getLogger(__name__)
_QUESTION = "kind"


class JevJudge:
    def __init__(self, config: Jev, token: str, http: aiohttp.ClientSession, usage: Usage) -> None:
        self._config = config
        self._usage = usage
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = aiohttp.ClientTimeout(total=config.timeout_s)
        self._question = {
            "type": "choice",
            "instructions": config.instructions,
            "criteria": {key: option.description for key, option in config.options.items()},
        }
        self._http = http

    async def judge(self, undecided: Decision) -> Decision:
        """把握不足、超时或出错时，按配置交给 unsure 指定的一方。"""
        answer = await self._ask(undecided.text)
        config = self._config
        if answer.choice is None or answer.share is None:
            category, confidence, reason = config.unsure, 0.0, f"JEV 没有给出结果：{answer.status}"
        else:
            option, confidence = config.options[answer.choice], answer.share
            sure = answer.status == "ok"
            category = option.then if sure else config.unsure
            own = answer.probabilities[answer.choice]
            added = f"，连同交给同一方的几项合计 {confidence:.0%}" if confidence - own >= 0.005 else ""
            reason = f"JEV：{option.name}，把握 {own:.0%}{added}" + ("" if sure else "，不够确定")
        return replace(undecided, category=category, confidence=confidence, reason=reason, by=DecidedBy.JEV, jev=answer)

    async def _ask(self, text: str) -> JevAnswer:
        body = {"model": self._config.model, "state": text, "questions": {_QUESTION: self._question}}
        started = time.monotonic()
        try:
            async with self._http.post(
                self._config.url, json=body, headers=self._headers, timeout=self._timeout, allow_redirects=False
            ) as response:
                response.raise_for_status()
                answer = (await response.json(content_type=None))["answers"][_QUESTION]
            chances = {key: float(answer["probabilities"][key]) for key in self._config.options}
        except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError) as exc:
            status = exc.status if isinstance(exc, aiohttp.ClientResponseError) else None
            event(log, logging.WARNING, "jev_failed", error=type(exc).__name__, status=status)
            self._usage.add("jev", started, explain(exc))
            return JevAnswer("timeout" if isinstance(exc, TimeoutError) else "failed")
        self._usage.add("jev", started)
        # 按交给谁合计：家电控制 0.89、音箱功能 0.08 都交给 Siri，合起来才是交给 Siri 的把握。
        # 快速问答和复杂问题都由助手回答，但 then 不同（复杂问题能搜索），不合在一起
        options, shares = self._config.options, {}
        for key, chance in chances.items():
            shares[options[key].then] = shares.get(options[key].then, 0.0) + chance
        then = max(shares, key=shares.__getitem__)
        choice = max((key for key in chances if options[key].then == then), key=chances.__getitem__)
        sure = shares[then] >= self._config.min_probability
        return JevAnswer("ok" if sure else "unsure", choice, chances, round(shares[then], 4))


def build(config: Jev, http: aiohttp.ClientSession, usage: Usage) -> JevJudge | None:
    token = secret(config.token_env)
    return JevJudge(config, token, http, usage) if config.url and config.model and token else None
