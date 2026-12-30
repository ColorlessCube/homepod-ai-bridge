"""ASS 无状态 MCP 客户端。仅传输初始化、发现和单次调用，不重试或恢复流。"""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable
from itertools import count
from urllib.parse import urlsplit

import aiohttp

_VERSION = "2025-11-25"
_MAX_RESPONSE = 1024 * 1024
_MAX_PAGES = 8


class AssError(Exception):
    """只提供固定错误，不附带服务器响应、调用参数或认证信息。"""


def _endpoint(url: str) -> bool:
    if not isinstance(url, str) or not url.isascii() or re.search(r"[\s\x00-\x1f\x7f?#@\\%]", url):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and re.fullmatch(r"(?:[a-zA-Z0-9_.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?", parsed.netloc) is not None
            and parsed.port != 0
            and parsed.path == "/api/mcp"
        )
    except ValueError:
        return False


async def _response(response: aiohttp.ClientResponse) -> dict:
    # ASS 返回 JSON。兼容有界 SSE，忽略注释、心跳及通知，不接受反向请求。
    if response.status != 200 or response.content_type not in {"application/json", "text/event-stream"}:
        raise AssError()
    if (response.content_length or 0) > _MAX_RESPONSE:
        raise AssError()
    raw = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        if len(raw) + len(chunk) > _MAX_RESPONSE:
            raise AssError()
        raw.extend(chunk)
    if response.content_type == "application/json":
        return json.loads(raw.decode("utf-8"))

    result = None
    for event in raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip(" ") for line in event.split("\n") if line.startswith("data:"))
        if not data:
            continue
        message = json.loads(data)
        if "id" not in message and message.get("method", "").startswith("notifications/"):
            continue
        if result is not None:
            raise AssError()
        result = message
    if not isinstance(result, dict):
        raise AssError()
    return result


class AssClient:
    def __init__(self, http: aiohttp.ClientSession, url: str, token: str, timeout_s: float = 5.0):
        if (
            not _endpoint(url)
            or not isinstance(token, str)
            or not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,4096}={0,2}", token)
            or type(timeout_s) not in (int, float)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise AssError("ASS MCP 配置无效")
        self._http = http
        self._url = url
        self._token = token
        self._timeout = timeout_s
        self._ids = count(1)
        self._init_lock = asyncio.Lock()
        self._ready = False

    @property
    def initialized(self) -> bool:
        return self._ready

    async def _post(self, session: aiohttp.ClientSession, method: str, params: dict) -> dict:
        notification = method == "notifications/initialized"
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            request["id"] = next(self._ids)
        data = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(data) > 65536:
            raise AssError()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": _VERSION,
        }
        async with session.post(self._url, headers=headers, data=data, allow_redirects=False) as response:
            if notification:
                if response.status != 202:
                    raise AssError()
                return {}
            message = await _response(response)
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or type(message.get("id")) is not int
            or message["id"] != request["id"]
            or "error" in message
            or "method" in message
            or not isinstance(message.get("result"), dict)
        ):
            raise AssError()
        result = message["result"]
        # 即使上游把认证头反射进成功结果，也不允许凭据进入工具定义或回答。
        if self._token in json.dumps(result, ensure_ascii=False, allow_nan=False):
            raise AssError()
        return result

    async def _operation(self, run: Callable[[aiohttp.ClientSession], Awaitable[dict]]) -> dict:
        try:
            # 只共享连接池，不继承 Cookie、默认头、重试中间件或追踪回调。
            async with asyncio.timeout(self._timeout):
                if self._http.closed:
                    raise AssError()
                async with aiohttp.ClientSession(
                    connector=self._http.connector,
                    connector_owner=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    timeout=aiohttp.ClientTimeout(total=self._timeout),
                ) as session:
                    async with self._init_lock:
                        if not self._ready:
                            init = await self._post(
                                session,
                                "initialize",
                                {
                                    "protocolVersion": _VERSION,
                                    "clientInfo": {"name": "homepod-brain", "version": "1"},
                                    "capabilities": {},
                                },
                            )
                            if init.get("protocolVersion") != _VERSION or not isinstance(
                                init.get("capabilities", {}).get("tools"), dict
                            ):
                                raise AssError()
                            await self._post(session, "notifications/initialized", {})
                            self._ready = True
                    return await run(session)
        except Exception:
            # 不让 HTTP 异常中的请求头或响应内容进入上层日志，保留任务取消语义。
            pass
        raise AssError("ASS MCP 请求失败")

    async def tools(self) -> dict[str, dict]:
        async def collect(session: aiohttp.ClientSession) -> dict:
            tools, params, seen = {}, {}, set()
            for _ in range(_MAX_PAGES):
                result = await self._post(session, "tools/list", params)
                if not isinstance(result.get("tools"), list):
                    raise AssError()
                for tool in result["tools"]:
                    name = tool["name"]
                    if (
                        not isinstance(name, str)
                        or not name
                        or name in tools
                        or not isinstance(tool["inputSchema"], dict)
                    ):
                        raise AssError()
                    tools[name] = tool
                cursor = result.get("nextCursor")
                if cursor is None:
                    return tools
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    raise AssError()
                seen.add(cursor)
                params = {"cursor": cursor}
            raise AssError()

        return await self._operation(collect)

    async def call(self, name: str, args: dict) -> dict:
        async def invoke(session: aiohttp.ClientSession) -> dict:
            if not isinstance(name, str) or not name or not isinstance(args, dict):
                raise AssError()
            result = await self._post(session, "tools/call", {"name": name, "arguments": args})
            if result.get("isError", False) is not False or not isinstance(result.get("content"), list):
                raise AssError()
            return result

        return await self._operation(invoke)
