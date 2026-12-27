"""各项外部服务的使用情况：最近一次成功和失败，今天每次的用时。只在内存里，从服务启动算起。"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp


@dataclass(frozen=True)
class Call:
    at: int  # 开始的时刻，Unix 毫秒
    ms: int
    problem: str | None  # 成功时为空


@dataclass
class History:
    last_ok: Call | None = None
    last_problem: Call | None = None
    calls: deque[Call] = field(default_factory=lambda: deque(maxlen=1000))


class Usage:
    def __init__(self, timezone: str) -> None:
        self._zone = ZoneInfo(timezone)
        self._services: defaultdict[str, History] = defaultdict(History)

    def add(self, service: str, started: float, problem: str | None = None, ended: float | None = None) -> None:
        """started 和 ended 是 time.monotonic() 的读数，ended 默认是现在。"""
        now = time.monotonic()
        at = time.time_ns() // 1_000_000 - round((now - started) * 1000)
        call = Call(at, round(((ended or now) - started) * 1000), problem)
        history = self._services[service]
        history.calls.append(call)
        if problem:
            history.last_problem = call
        else:
            history.last_ok = call

    def history(self, service: str) -> History:
        return self._services[service]

    def today(self, service: str) -> list[Call]:
        midnight = datetime.now(self._zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
        return [call for call in self._services[service].calls if call.at >= midnight]


def explain(error: BaseException) -> str:
    """给人看的失败原因；不带地址和回应内容，免得把密钥带出来。"""
    match error:
        case TimeoutError():
            return "超时没有回应"
        case aiohttp.ClientResponseError(status=401 | 403):
            return "不接受密钥"
        case aiohttp.ClientResponseError(status=429):
            return "请求太频繁，被限制了"
        case aiohttp.ClientResponseError():
            return f"返回了错误 {error.status}"
        case aiohttp.ClientConnectionError():
            return "连不上"
        case _:
            return "返回的内容不对"
