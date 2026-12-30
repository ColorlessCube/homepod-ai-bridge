"""助手能用的工具，在大脑里执行。Pi 那边的扩展按这张表注册，调用时转到这里的本机接口。

支持多种公开联网搜索（generic / tavily / brave / searxng）以及内置网页正文抓取（direct）或外部抓取接口（generic）。
"""

from __future__ import annotations

import hmac
import html
import ipaddress
import logging
import re
import secrets
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from ..config import Assistant, secret
from ..logs import event
from ..usage import Usage, explain
from ..web import fill

log = logging.getLogger(__name__)
_RESULT_CHARS = 1200
_FOOTNOTE = re.compile(r"\[(?:\d+|注 ?\d+|note \d+|编辑|edit)\]")
_SCRIPT_STYLE = re.compile(r"<(?:script|style|noscript|svg)[^>]*>.*?</(?:script|style|noscript|svg)>", re.S | re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_BLOCK_TAG = re.compile(r"</?(?:p|div|br|li|h[1-6]|tr|section|article|blockquote)[^>]*>", re.I)
_ANY_TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[[dict[str, Any]], Awaitable[str]]
    limit: int | None = None


def _search_token(config: Assistant) -> str | None:
    return secret(config.search.token_env) or config.api_key


def _fetch_token(config: Assistant) -> str | None:
    return secret(config.fetch.token_env) or config.api_key


def search_configured(config: Assistant) -> bool:
    if not config.search.url:
        return False
    if config.search.provider in ("tavily", "brave"):
        return bool(_search_token(config))
    return True


def fetch_configured(config: Assistant) -> bool:
    if config.fetch.provider == "direct":
        return config.fetch.enabled
    return bool(config.fetch.url)


def build(config: Assistant, http: aiohttp.ClientSession) -> list[Tool]:
    tools = []
    if search_configured(config):
        tools.append(
            Tool(
                "web_search",
                "联网搜索，返回几条带日期的结果。",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "搜索关键词"}},
                    "required": ["query"],
                },
                lambda args: search(config, http, str(args.get("query") or "")),
                config.search_limit,
            )
        )
    if fetch_configured(config):
        tools.append(
            Tool(
                "web_fetch",
                f"打开一个网页读正文，只给前 {config.page_chars} 字。",
                {
                    "type": "object",
                    "properties": {"url": {"type": "string", "description": "完整的网址"}},
                    "required": ["url"],
                },
                lambda args: fetch(config, http, str(args.get("url") or "")),
                config.fetch_limit,
            )
        )
    return tools


def _format_results(found: list[dict[str, Any]]) -> str:
    if not found:
        return "没有搜到结果。"
    lines = []
    for item in found:
        date = str(item.get("published_at") or item.get("publishedDate") or item.get("age") or "日期不明")[:10]
        title = str(item.get("title") or "")
        url = str(item.get("url") or "")
        summary = str(item.get("summary") or item.get("snippet") or item.get("content") or item.get("description") or "")
        lines.append(f"[{date}] {title}\n{url}\n{summary[:_RESULT_CHARS]}")
    return "\n\n".join(lines)


async def search(config: Assistant, http: aiohttp.ClientSession, query: str) -> str:
    """支持通用 JSON 搜索接口、Tavily、Brave Search 与 SearXNG。"""
    if not query.strip():
        raise ValueError("没有搜索关键词")
    provider = config.search.provider
    token = _search_token(config)
    if provider == "tavily":
        payload = {"api_key": token or "", "query": query, "max_results": 5}
        async with http.post(config.search.url, json=payload) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        return _format_results(data.get("results") or [])
    if provider == "brave":
        headers = {"Accept": "application/json"}
        if token:
            headers["X-Subscription-Token"] = token
        async with http.get(config.search.url, params={"q": query, "count": 5}, headers=headers) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        found = (data.get("web") or {}).get("results") or []
        return _format_results(found)
    if provider == "searxng":
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with http.get(
            config.search.url, params={"q": query, "format": "json"}, headers=headers
        ) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        return _format_results((data.get("results") or [])[:5])
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    body = fill(config.search.body, {"query": query})
    async with http.post(config.search.url, json=body, headers=headers) as response:
        response.raise_for_status()
        found = (await response.json(content_type=None))["results"]
    return _format_results(found)


def _is_public_host(hostname: str) -> bool:
    """直接抓取网页时拒绝内网与回环地址，避免 SSRF。"""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return False
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            return False
    return bool(infos)


def html_to_text(raw_html: str) -> tuple[str, str]:
    title_match = _TITLE.search(raw_html)
    title = html.unescape(_ANY_TAG.sub("", title_match.group(1))).strip() if title_match else ""
    cleaned = _SCRIPT_STYLE.sub(" ", raw_html)
    cleaned = _BLOCK_TAG.sub("\n", cleaned)
    cleaned = _ANY_TAG.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    return title, plain(cleaned)


async def fetch(config: Assistant, http: aiohttp.ClientSession, url: str) -> str:
    """读取网页正文：direct 模式直接抓取公网页面提取纯文本；generic 模式调用外部 JSON 抓取接口。"""
    if not url.startswith(("https://", "http://")):
        raise ValueError("要给完整的网址")
    timeout = aiohttp.ClientTimeout(total=config.fetch.timeout_s)
    if config.fetch.provider == "direct":
        host = urlsplit(url).hostname or ""
        if not host or not _is_public_host(host):
            raise ValueError("只能读取公开互联网网址")
        headers = {"User-Agent": "HomePod-AI-Bridge/1.0 (+https://github.com/)"}
        async with http.get(url, headers=headers, timeout=timeout) as response:
            response.raise_for_status()
            ctype = (response.headers.get("Content-Type") or "").lower()
            raw = await response.text(errors="replace")
        if "html" in ctype or "<html" in raw[:512].lower():
            title, text = html_to_text(raw)
        else:
            title, text = "", plain(raw)
        title = title or url
    else:
        token = _fetch_token(config)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        body = fill(config.fetch.body, {"url": url})
        async with http.post(config.fetch.url, json=body, headers=headers, timeout=timeout) as response:
            response.raise_for_status()
            page = await response.json(content_type=None)
        text = plain(page.get("content") or "")
        title = page.get("title") or url
    if not text:
        return "网页里没有文字。"
    if len(text) <= config.page_chars:
        return f"{title}\n{text}"
    return f"{title}\n{text[: config.page_chars]}\n（正文共 {len(text)} 字，只给了前 {config.page_chars} 字）"


def plain(markdown: str) -> str:
    """去掉脚注编号和空行，让朗读更干净。"""
    text = _FOOTNOTE.sub("", markdown)
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


class ToolServer:
    """只听 127.0.0.1 的小接口，口令每次启动随机生成。"""

    def __init__(self, tools: list[Tool], usage: Usage) -> None:
        self.tools = {tool.name: tool for tool in tools}
        self.token = secrets.token_urlsafe(32)
        self.url = ""
        self._usage = usage
        self._runner: web.AppRunner | None = None
        self.memory_snapshot = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/_recall", self._snapshot, allow_head=False)
        app.router.add_post("/{name}", self._call)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self.url = f"http://127.0.0.1:{port}"

    async def close(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def _snapshot(self, request: web.Request) -> web.Response:
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {self.token}".encode()):
            return web.Response(status=401)
        return web.Response(text=self.memory_snapshot, headers={"Cache-Control": "no-store"})

    async def _call(self, request: web.Request) -> web.Response:
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {self.token}".encode()):
            return web.Response(status=401, text="口令不对")
        tool = self.tools.get(request.match_info["name"])
        if tool is None:
            return web.Response(status=404, text="没有这个工具")
        started, problem = time.monotonic(), None
        try:
            return web.Response(text=await tool.run(await request.json()))
        except Exception as exc:
            problem = explain(exc)
            event(log, logging.WARNING, "tool_failed", tool=tool.name, error=type(exc).__name__)
            return web.Response(status=502, text=f"工具出错：{problem}")
        finally:
            self._usage.add(f"assistant.{tool.name}", started, problem)
