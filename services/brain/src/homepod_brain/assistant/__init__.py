"""问答助手：全家一个 Pi 进程和会话，同时问的排队；文字边出来边交给调用方去念。

助手跟着服务走，不跟着设置走：网页上改设置会重建业务对象，但正在进行的会话不能因此断掉；
涉及地址、密钥、模型、工具或提示词的改动，会在当前这轮完成后重启进程生效。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from ..config import Assistant as AssistantConfig
from ..config import secret
from ..logs import event
from ..usage import Usage
from . import tools as tool_box
from .pi import PiError, PiProcess

__all__ = ["Assistant", "Reply"]

log = logging.getLogger(__name__)
WEEKDAYS = "一二三四五六日"
_BRIDGE = Path(__file__).with_name("bridge.ts")
_PROVIDER = "homepod"
_TOKEN_ENV = "HOMEPOD_ASSISTANT_TOKEN"
_ABORT_S = 5
_INTERRUPTED = "（上一个回答说到一半被打断了）"


@dataclass
class Reply:
    text: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    problem: str | None = None


class Assistant:
    def __init__(
        self, config: AssistantConfig, data_dir: Path, timezone: str, http: aiohttp.ClientSession, usage: Usage
    ):
        self._root = data_dir / "assistant"
        self._zone = ZoneInfo(timezone)
        self._http, self._usage = http, usage
        self._pi: PiProcess | None = None
        self._lock = asyncio.Lock()
        self._last = 0.0  # -1 表示配置或密钥改动，下一轮重建工具接口和进程
        self._interrupted: set[str] = set()
        self._server: tool_box.ToolServer | None = None
        self.config = config
        self._setup = self._fingerprint(config)

    @property
    def ready(self) -> bool:
        return self.config.ready

    def configure(self, config: AssistantConfig) -> None:
        """设置或密钥改了：影响启动方式的，正在进行的说完后换新的进程。"""
        self.config = config
        if (setup := self._fingerprint(config)) != self._setup:
            self._setup = setup
            self._last = -1.0

    async def ask(
        self, key: str, text: str, context: dict[str, str], on_text: Callable[[str], None] | None = None
    ) -> Reply:
        reply = Reply()
        async with self._lock:
            started = time.monotonic()
            try:
                pi = await self._ready()
                while not pi.events.empty():
                    pi.events.get_nowait()
                note = _INTERRUPTED if key in self._interrupted else ""
                self._interrupted.discard(key)
                await pi.request({"type": "prompt", "message": f"[{self._stamp(key, context)}] {note}{text}"})
                async with asyncio.timeout(self.config.timeout_s):
                    await self._follow(pi, reply, on_text)
            except asyncio.CancelledError:
                self._interrupted.add(key)
                await asyncio.shield(self._abort())
                raise
            except TimeoutError:
                reply.problem = "超时没有说完"
                await self._abort()
            except (PiError, OSError) as exc:
                reply.problem = str(exc)
            finally:
                self._last = time.monotonic()
                self._usage.add("assistant", started, reply.problem)
        if reply.problem:
            event(log, logging.WARNING, "assistant_failed", error=reply.problem[:300])
        return reply

    async def close(self) -> None:
        if self._pi:
            await self._pi.close()
        if self._server:
            await self._server.close()

    async def _ready(self) -> PiProcess:
        pi = self._pi
        if self._last < 0:
            if pi and pi.alive:
                await pi.close()
            self._pi = None
            if self._server is not None:
                await self._server.close()
                self._server = None
        elif pi and pi.alive:
            if time.monotonic() - self._last > self.config.idle_reset_s:
                await pi.request({"type": "new_session"})
                self._interrupted.clear()
            return pi
        if self._server is None:
            self._server = tool_box.ToolServer(tool_box.build(self.config, self._http), self._usage)
            await self._server.start()
        self._pi = pi = PiProcess(*self._command())
        self._interrupted.clear()
        await pi.start()
        return pi

    async def _follow(self, pi: PiProcess, reply: Reply, on_text: Callable[[str], None] | None) -> None:
        running: dict[str, dict[str, Any]] = {}
        parts: list[str] = []
        while (record := await pi.events.get()) is not None:
            match record.get("type"):
                case "message_update":
                    update = record.get("assistantMessageEvent") or {}
                    if update.get("type") == "text_delta" and (delta := update.get("delta")):
                        parts.append(delta)
                        if on_text:
                            on_text(delta)
                case "message_end":
                    message = record.get("message") or {}
                    if message.get("role") == "assistant" and message.get("stopReason") == "error":
                        reply.problem = str(message.get("errorMessage") or "模型出错")
                case "tool_execution_start":
                    running[record["toolCallId"]] = {
                        "tool": record.get("toolName"),
                        "args": record.get("args"),
                        "said": "".join(parts)[:200],
                    }
                case "tool_execution_end":
                    call = running.pop(record.get("toolCallId"), {"tool": record.get("toolName")})
                    reply.tools.append(call | {"ok": not record.get("isError"), "ms": record.get("durationMs")})
                case "agent_settled":
                    reply.text = "".join(parts)
                    return
        reply.text = "".join(parts)
        raise PiError("Pi 中途退出了")

    async def _abort(self) -> None:
        pi = self._pi
        if pi is None or not pi.alive:
            return
        try:
            async with asyncio.timeout(_ABORT_S):
                await pi.request({"type": "abort"})
        except (TimeoutError, PiError):
            await pi.close()
            self._pi = None

    def _stamp(self, key: str, context: dict[str, str]) -> str:
        """时间和哪台 HomePod 说的：代理给了房间名用房间名，没有就用设备编号。"""
        now = datetime.now(self._zone)
        where = context.get("room") or f"设备 {key}"
        return f"{now.year}年{now.month}月{now.day}日 星期{WEEKDAYS[now.weekday()]} {now:%H:%M}，{where}"

    def _fingerprint(self, config: AssistantConfig) -> str:
        tokens = "|".join(
            secret(name) or "" for name in (config.token_env, config.search.token_env, config.fetch.token_env)
        )
        token_digest = hashlib.sha256(tokens.encode("utf-8")).hexdigest()[:16]
        body = config.model_dump_json(
            include={
                "base_url",
                "token_env",
                "model",
                "thinking",
                "command",
                "prompt",
                "context_window",
                "compact_at_tokens",
                "keep_recent_tokens",
                "notes_max_chars",
                "search_limit",
                "fetch_limit",
                "page_chars",
                "search",
                "fetch",
            }
        )
        return f"{body}#{token_digest}"

    def _command(self) -> tuple[list[str], dict[str, str], Path]:
        config, server = self.config, self._server
        assert server is not None
        files, home = self._root / "files", self._root / "pi"
        files.mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True)
        _write_json(home / "models.json", self._models())
        _write_json(
            home / "settings.json",
            {
                "quietStartup": True,
                "cacheWarming": "off",
                "retry": {"maxRetries": 1, "baseDelayMs": 500},
                "compaction": {
                    "enabled": True,
                    "reserveTokens": max(1000, config.context_window - config.compact_at_tokens),
                    "keepRecentTokens": config.keep_recent_tokens,
                },
            },
        )
        names = ["read", "write", "edit", "ls", *server.tools]
        args = [
            config.command,
            "--mode", "rpc",
            "--no-session",
            "--no-builtin-tools",
            "--no-extensions", "--extension", str(_BRIDGE),
            "--no-skills", "--no-prompt-templates", "--no-themes", "--no-context-files", "--no-mcp",
            "--no-approve",
            "--offline",
            "--tools", ",".join(names),
            "--provider", _PROVIDER,
            "--model", config.model,
            "--thinking", config.thinking,
            "--system-prompt", config.prompt,
        ]  # fmt: skip
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "PI_CODING_AGENT_DIR": str(home),
            "PI_OFFLINE": "1",
            _TOKEN_ENV: secret(config.token_env) or "",
            "HOMEPOD_TOOLS": json.dumps(
                [
                    {"name": t.name, "description": t.description, "parameters": t.parameters}
                    for t in server.tools.values()
                ],
                ensure_ascii=False,
            ),
            "HOMEPOD_TOOL_LIMITS": json.dumps({t.name: t.limit for t in server.tools.values() if t.limit is not None}),
            "HOMEPOD_TOOL_URL": server.url,
            "HOMEPOD_TOOL_TOKEN": server.token,
            "HOMEPOD_NOTES_MAX": str(config.notes_max_chars),
        }
        return args, env, files

    def _models(self) -> dict[str, Any]:
        config = self.config
        model: dict[str, Any] = {
            "id": config.model,
            "name": config.model,
            "reasoning": True,
            "contextWindow": config.context_window,
            "maxTokens": 8192,
        }
        if config.model.startswith("deepseek"):
            model["compat"] = {
                "thinkingFormat": "deepseek",
                "supportsReasoningEffort": True,
                "requiresReasoningContentOnAssistantMessages": True,
            }
            model["thinkingLevelMap"] = {
                "minimal": None,
                "medium": None,
                "xhigh": None,
                "low": "low",
                "high": "high",
                "max": "max",
            }
        return {
            "providers": {
                _PROVIDER: {
                    "baseUrl": config.base_url,
                    "api": "openai-completions",
                    "apiKey": f"${_TOKEN_ENV}",
                    "models": [model],
                }
            }
        }


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
