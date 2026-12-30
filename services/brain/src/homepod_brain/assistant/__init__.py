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
import re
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
from .ass_tools import AssTools
from .ass_transport import AssError
from .oauth import PROVIDER as CODEX_PROVIDER
from .oauth import ChatGPTAuth
from .pi import PiError, PiProcess

__all__ = ["Assistant", "Reply"]

log = logging.getLogger(__name__)
WEEKDAYS = "一二三四五六日"
_BRIDGE = Path(__file__).with_name("bridge.ts")
_PROVIDER = "homepod"
_TOKEN_ENV = "HOMEPOD_ASSISTANT_TOKEN"
_ABORT_S = 5
_INTERRUPTED = "（上一个回答说到一半被打断了）"


# 仅匹配支持文本问答和函数调用的官方模型。兼容网关可以有同名模型，不改它们的协议。
# 空元组表示非推理模型。Pi 根据 thinkingLevelMap 把不可用的档位限制到模型支持的范围。
_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_STANDARD = ("off", "low", "medium", "high", "xhigh")
_PRO = ("medium", "high", "xhigh")
_FULL = (*_STANDARD, "max")
_REQUIRED = _FULL[1:]
_OPENAI_LEVELS = {
    "chat-latest": ("medium",),
    "gpt-4o": (),
    "gpt-4o-mini": (),
    "gpt-4.1": (),
    "gpt-4.1-mini": (),
    "gpt-5.1": _STANDARD[:-1],
    "gpt-5.2": _STANDARD,
    "gpt-5.2-pro": _PRO,
    "gpt-5.3-codex": _STANDARD,
    "gpt-5.4": _STANDARD,
    "gpt-5.4-mini": _STANDARD,
    "gpt-5.4-nano": _STANDARD,
    "gpt-5.4-pro": _PRO,
    "gpt-5.5": _STANDARD,
    "gpt-5.5-pro": _PRO,
    "gpt-5.6-luna": _FULL,
    "gpt-5.6-terra": _FULL,
    "gpt-5.6-sol": _FULL,
    "gpt-6-astra": _REQUIRED,
    "gpt-6-luna": _FULL,
    "gpt-6-sol": _FULL,
    "gpt-6.1-sol": _REQUIRED,
    "gpt-6.1-terra": _FULL,
    "gpt-6.2-astra": _REQUIRED,
    "gpt-6.2-sol": _REQUIRED,
    "gpt-6.3-astra": _REQUIRED,
}


def _openai_profile(base_url: str, model: str) -> dict[str, Any] | None:
    if base_url not in ("https://api.openai.com/v1", "https://api.openai.com/v1/"):
        return None
    name = re.sub(r"-20[0-9]{2}-[0-9]{2}-[0-9]{2}\Z", "", model)
    levels = _OPENAI_LEVELS.get(name)
    if levels is None:
        return None
    if not levels:
        return {"reasoning": False}
    mapping = {level: level if level in levels else None for level in _LEVELS}
    if "off" in levels:
        mapping["off"] = "none"
    return {"reasoning": True, "thinkingLevelMap": mapping}


@dataclass
class Reply:
    text: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    memory_stats: dict[str, int] = field(default_factory=dict)
    problem: str | None = None


class Assistant:
    def __init__(
        self, config: AssistantConfig, data_dir: Path, timezone: str, http: aiohttp.ClientSession, usage: Usage
    ):
        self._root = data_dir.resolve() / "assistant"
        self._zone = ZoneInfo(timezone)
        self._http, self._usage = http, usage
        self._pi: PiProcess | None = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._restart = False
        self.oauth = ChatGPTAuth(self._root / "pi-chatgpt", self._install_login)
        self._interrupted: set[str] = set()
        self._server: tool_box.ToolServer | None = None
        self.ass_tools: AssTools | None = None
        try:
            self.ass_tools = AssTools.configured(http, self._zone)
        except AssError:
            event(log, logging.WARNING, "ass_mcp_unavailable")
        self.config = config
        self._setup = self._fingerprint(config)

    @property
    def ready(self) -> bool:
        return self.config.ready and (not self.config.use_oauth or self.oauth.authorized)

    async def _install_login(self, candidate: Path | None) -> None:
        # 和问答串行，先等 Pi 写回可能轮换过的令牌。切换账号时不能复用旧的会话。
        async with self._lock:
            if self._pi and self._pi.oauth:
                await self._pi.close()
                self._pi = None
                self._interrupted.clear()
            self.oauth.commit(candidate)

    def configure(self, config: AssistantConfig) -> None:
        """设置或密钥改了：影响启动方式的，正在进行的说完后换新的进程。"""
        self.config = config
        if (setup := self._fingerprint(config)) != self._setup:
            self._setup = setup
            self._restart = True

    async def ask(
        self, key: str, text: str, context: dict[str, str], on_text: Callable[[str], None] | None = None
    ) -> Reply:
        reply = Reply()
        async with self._lock:
            if not self.ready:
                return Reply(problem="问答助手尚未配置或正在退出")
            started = time.monotonic()
            if self.ass_tools and (value := self.ass_tools.save_request(text)) is not None:
                # 保存采用当前原话，既不拼入模型上下文，也不让模型构造写入参数。
                return await self._save_memory(value, on_text)
            using_oauth = self.config.use_oauth
            preload = None
            try:
                if self.ass_tools:
                    self.ass_tools.begin_turn(text)
                    preload = asyncio.create_task(self._preload(reply))
                pi = await self._ready()
                if preload is not None and self._server:
                    self._server.memory_snapshot = await preload
                using_oauth = pi.oauth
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
                if self._server:
                    self._server.memory_snapshot = ""
                if preload and not preload.done():
                    preload.cancel()
                    await asyncio.gather(preload, return_exceptions=True)
                if self.ass_tools:
                    reply.memory_stats = self.ass_tools.end_turn()
                if using_oauth or (self._pi is not None and self._pi.oauth):
                    if reply.problem and any(
                        word in reply.problem.lower()
                        for word in ("oauth", "invalid_grant", "401", "unauthorized", "authentication", "api key")
                    ):
                        self.oauth.refresh_failed = True
                        self._restart = True
                    elif reply.text and not reply.problem:
                        self.oauth.refresh_failed = False
                    # 不向日志、对话记录或控制台转发供应商原始错误。
                    if reply.problem and reply.problem != "超时没有说完":
                        reply.problem = "请检查 ChatGPT 授权" if self.oauth.refresh_failed else "ChatGPT 请求失败"
                self._last = time.monotonic()
                self._usage.add("assistant", started, reply.problem)
        if reply.problem:
            event(log, logging.WARNING, "assistant_failed", error=reply.problem[:300])
        return reply

    async def _preload(self, reply: Reply) -> str:
        assert self.ass_tools is not None
        start = time.monotonic()
        try:
            result = await self.ass_tools.prefetch()
            if result is None:
                return ""
            ok = True
        except Exception:
            # 记忆库超时或不可用时不阻塞整轮问答，也不向日志转发原文。
            ok, result = False, ""
        self._usage.add("assistant.ass_memory_search", start, None if ok else "预取未完成")
        reply.tools.append(
            {
                "tool": "ass_memory_search",
                "source": "prefetch",
                "ok": ok,
                "ms": round((time.monotonic() - start) * 1000),
            }
        )
        return result

    async def _save_memory(self, value: str, on_text: Callable[[str], None] | None) -> Reply:
        started = time.monotonic()
        assert self.ass_tools is not None
        problem = None
        try:
            async with asyncio.timeout(self.config.timeout_s):
                answer = await self.ass_tools.save(value)
        except ValueError:
            problem = "内容不合适"
            answer = "没有保存。请说一条简短且不含密码或令牌的内容。"
        except (AssError, TimeoutError):
            problem = "未确认保存"
            answer = "没能确认是否写入共享记忆，请先查一下记录。"
        self._usage.add("assistant.ass_memory_save", started, problem)
        self._usage.add("assistant", started, problem)
        if on_text:
            on_text(answer)
        call = {"tool": "ass_memory_save", "ok": not problem, "ms": int((time.monotonic() - started) * 1000)}
        return Reply(text=answer, tools=[call])

    async def close(self) -> None:
        await self.oauth.close()
        if self._pi:
            await self._pi.close()
        if self._server:
            await self._server.close()

    async def _ready(self) -> PiProcess:
        pi = self._pi
        if self._restart:
            # 语音打断可能取消任何 await。旧进程和工具均清理完成后，才能清除重启标志。
            if pi and pi.alive:
                await pi.close()
            self._pi = None
            if self._server is not None:
                await self._server.close()
                self._server = None
            self._restart = False
        elif pi and pi.alive:
            if time.monotonic() - self._last > self.config.idle_reset_s:
                await pi.request({"type": "new_session"})
                self._interrupted.clear()
            return pi
        config = self.config
        try:
            if self._server is None:
                available = tool_box.build(config, self._http)
                if self.ass_tools:
                    available.extend(self.ass_tools.tools())
                self._server = tool_box.ToolServer(available, self._usage)
                await self._server.start()
            if self._restart or not self.ready:
                raise PiError("助手设置已经变更，请重新提问")
            self._pi = pi = PiProcess(*self._command(config), oauth=config.use_oauth)
            self._interrupted.clear()
            await pi.start()
            return pi
        except (Exception, asyncio.CancelledError):
            self._restart = True
            raise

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
                    name = record.get("toolName") or ""
                    running[record["toolCallId"]] = {"tool": name}
                    if not name.startswith("ass_"):
                        running[record["toolCallId"]].update(args=record.get("args"), said="".join(parts)[:200])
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
                "auth_mode",
                "oauth_model",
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

    def _command(self, config: AssistantConfig) -> tuple[list[str], dict[str, str], Path]:
        server = self._server
        assert server is not None
        files = self._root / "files"
        home = self.oauth.home if config.use_oauth else self._root / "pi"
        files.mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if config.use_oauth:
            if not self.oauth.authorized:
                raise PiError("ChatGPT OAuth 尚未授权")
            # Pi 从独立的 auth.json 读取凭据，在每次模型请求前按需加锁刷新。
            # 内置的 Codex 提供方使用固定的地址和协议，不能复用自定义 API Key 接口。
            provider, model = CODEX_PROVIDER, config.oauth_model
        else:
            _write_json(home / "models.json", self._models(config))
            provider, model = _PROVIDER, config.model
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
            "--provider", provider,
            "--model", model,
            "--thinking", config.thinking,
            "--system-prompt", config.prompt + (self.ass_tools.prompt() if self.ass_tools else ""),
        ]  # fmt: skip
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "PI_CODING_AGENT_DIR": str(home),
            "PI_OFFLINE": "1",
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
        if not config.use_oauth:
            env[_TOKEN_ENV] = config.api_key or ""
        return args, env, files

    @staticmethod
    def _models(config: AssistantConfig) -> dict[str, Any]:
        model: dict[str, Any] = {
            "id": config.model,
            "name": config.model,
            "reasoning": True,
            "contextWindow": config.context_window,
            "maxTokens": 8192,
        }
        profile = _openai_profile(config.base_url, config.model)
        if profile is not None:
            model.update(profile)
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
                    "api": "openai-responses" if profile is not None else "openai-completions",
                    "apiKey": f"${_TOKEN_ENV}",
                    "models": [model],
                }
            }
        }


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
