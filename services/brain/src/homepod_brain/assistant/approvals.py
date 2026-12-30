"""单事件循环、进程内的手机审批。密钥由管理员在服务外用 secrets.token_urlsafe(32) 生成。"""

import asyncio
import hmac
import json
import math
import re
import secrets
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiohttp import web

from .ass_transport import AssError

_ACTIVE = 8
_HISTORY = 32
_KEEP_S = 300
_REPEAT_S = 30
_RUN_S = 30
_PATH = "/approval/requests"
_Invoke = Callable[[], Awaitable[str]]


def _reply(status: int, /, **data) -> web.Response:
    return web.json_response(
        data,
        status=status,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


def _freeze(arguments: dict) -> str:
    return json.dumps(arguments, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _group(question: str) -> str:
    return "".join(unicodedata.normalize("NFKC", question).casefold().split())


@dataclass
class _Request:
    tool: str
    frozen: str
    question: str
    created: float
    until: float
    arguments: dict | None
    invoke: _Invoke | None
    status: str = "pending"
    summary: str | None = None

    def finish(self, status: str, summary: str | None = None) -> None:
        self.status = status
        self.summary = summary
        self.arguments = self.invoke = None
        self.until = time.monotonic() + _KEEP_S

    def view(self, request_id: str, now: float) -> dict:
        return {
            "id": request_id,
            "tool": self.tool,
            "arguments": json.loads(self.frozen),
            "question": self.question,
            "expires_in": max(0, math.ceil(self.until - now)) if self.status == "pending" else 0,
            "status": self.status,
            "summary": self.summary,
        }


class Approvals:
    def __init__(self, key: str, ttl: int = 180):
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_~.+/-]{32,512}={0,2}", key) or len(set(key)) < 8:
            raise ValueError("请配置独立的随机手机审批密钥")
        if type(ttl) is not int or ttl < 1:
            raise ValueError("审批期限必须为正整数")
        self._key = key
        self._ttl = ttl
        self._items: dict[str, _Request] = {}
        self._tasks: set[asyncio.Task] = set()
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False

    def install(self, app: web.Application) -> None:
        app.router.add_get(_PATH, self._list, allow_head=False)
        app.router.add_post(_PATH + "/{id}", self._decide)
        app.on_cleanup.append(self.close)

    async def close(self, app: web.Application | None = None) -> None:
        self._closed = True
        if self._timer:
            self._timer.cancel()
        self._items.clear()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _prune(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        now = time.monotonic()
        for rid, item in list(self._items.items()):
            if item.status == "running" or now < item.until:
                continue
            if item.status == "pending":
                item.finish("expired")
            else:
                del self._items[rid]
        deadlines = [item.until for item in self._items.values() if item.status != "running"]
        if deadlines:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return  # 允许同步入队。审批前始终重新检查期限。
            self._timer = loop.call_later(max(0, min(deadlines) - now), self._prune)

    def submit(self, tool: str, arguments: dict, question: str, invoke: _Invoke) -> str:
        """仅给模型返回固定提示。invoke 应绑定与 arguments 一致的独立参数快照。"""
        self._prune()
        invalid = "未能提交手机审批，操作未执行。"
        if (
            self._closed
            or not callable(invoke)
            or not isinstance(arguments, dict)
            or not isinstance(tool, str)
            or not 1 <= len(tool) <= 256
            or not isinstance(question, str)
            or not question.strip()
            or len(question) > 2000
        ):
            return invalid
        try:
            frozen = _freeze(arguments)
            if len(frozen.encode()) > 16384 or any(self._key in value for value in (frozen, tool, question)):
                return invalid
        except (TypeError, ValueError, RecursionError):
            return invalid
        now = time.monotonic()
        active = 0
        for item in self._items.values():
            busy = item.status in {"pending", "running"}
            active += busy
            if (busy or now - item.created < _REPEAT_S) and _group(question) == _group(item.question):
                return "该问题已有审批记录，请在手机查看，没有重复提交。"
        if active >= _ACTIVE:
            return "待处理的手机审批较多，本次未提交。"
        if len(self._items) >= _HISTORY:
            oldest = next(rid for rid, row in self._items.items() if row.status not in {"pending", "running"})
            del self._items[oldest]
        self._items[secrets.token_urlsafe(18)] = _Request(
            tool, frozen, question, now, now + self._ttl, arguments, invoke
        )
        self._prune()
        return "操作尚未执行，请在手机上核对并批准。"

    def _check(self, request: web.Request) -> web.Response | None:
        auth = request.headers.getall("Authorization", [])
        if self._closed or len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), f"Bearer {self._key}".encode()):
            return _reply(401, error="unauthorized")
        origins = request.headers.getall("Origin", [])
        site = request.headers.getall("Sec-Fetch-Site", [])
        if (
            "Cookie" in request.headers
            or request.query_string
            or (origins and origins != [f"{request.scheme}://{request.host}"])
            or (site and site != ["same-origin"])
        ):
            return _reply(403, error="forbidden")
        return None

    async def _list(self, request: web.Request) -> web.Response:
        if (error := self._check(request)) is not None:
            return error
        self._prune()
        now = time.monotonic()
        return _reply(200, requests=[item.view(rid, now) for rid, item in reversed(self._items.items())])

    async def _decide(self, request: web.Request) -> web.Response:
        if (error := self._check(request)) is not None:
            return error
        if request.content_type != "application/json" or (request.content_length or 0) > 512:
            return _reply(400, error="invalid")
        raw = bytearray()
        async for chunk in request.content.iter_chunked(513):
            if len(raw) + len(chunk) > 512:
                return _reply(400, error="invalid")
            raw.extend(chunk)
        try:
            # 保留重复的键以便拒绝歧义决定。
            pairs = json.loads(raw.decode(), object_pairs_hook=list)
        except ValueError:
            return _reply(400, error="invalid")
        if pairs not in ([("decision", "approve")], [("decision", "deny")]):
            return _reply(400, error="invalid")

        # 读完请求体再检查有效期。检查、消费回调和状态转换之间没有 await。
        self._prune()
        item = self._items.get(request.match_info["id"])
        if not item:
            return _reply(404, error="not_found")
        if item.status != "pending":
            return _reply(410 if item.status == "expired" else 409, status=item.status)
        if pairs[0][1] == "deny":
            item.finish("denied")
            self._prune()
            return _reply(200, status="denied")
        try:
            unchanged = _freeze(item.arguments) == item.frozen
        except (TypeError, ValueError, RecursionError):
            unchanged = False
        invoke = item.invoke
        if not unchanged or not invoke:
            item.finish("failed")
            self._prune()
            return _reply(409, status="failed")
        item.arguments = item.invoke = None
        item.status = "running"
        task = asyncio.create_task(self._execute(item, invoke))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return _reply(202, status="running")

    async def _execute(self, item: _Request, invoke: _Invoke) -> None:
        try:
            async with asyncio.timeout(_RUN_S) as timeout:
                result = await invoke()
            if timeout.expired():
                item.finish("unknown")
            else:
                summary = " ".join(result.split())[:200] if isinstance(result, str) else ""
                item.finish("succeeded", summary if summary and self._key not in result else None)
        except (TimeoutError, AssError):
            # 请求发出后丢失回执，无法判断上游是否写入。不自动重新执行。
            item.finish("unknown")
        except asyncio.CancelledError:
            item.finish("unknown")
            raise
        except Exception:
            item.finish("failed")
        finally:
            self._prune()
