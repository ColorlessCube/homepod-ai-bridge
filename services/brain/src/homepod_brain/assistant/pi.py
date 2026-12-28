"""Pi 远程调用模式的客户端：标准输入写命令，标准输出读回应和事件，每条一行 JSON。格式见 Pi 1.11.0 的 docs/rpc.md。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from ..logs import event

log = logging.getLogger(__name__)
_LINE_LIMIT = 16 * 1024 * 1024  # 一条事件可能带整段工具结果


class PiError(Exception):
    """Pi 拒绝了命令，或者进程退出了。"""


class PiProcess:
    def __init__(self, args: list[str], env: dict[str, str], cwd: Path, *, oauth: bool = False) -> None:
        self.oauth = oauth
        self._args, self._env, self._cwd = args, env, cwd
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()  # None 表示进程退出了

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            *self._args,
            cwd=self._cwd,
            env=self._env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL if self.oauth else asyncio.subprocess.PIPE,
            limit=_LINE_LIMIT,
        )
        self._reader = asyncio.create_task(self._read())
        if not self.oauth:
            self._stderr = asyncio.create_task(self._drain_stderr())
        await self.request({"type": "get_state"})  # 等它启动好

    async def request(self, command: dict[str, Any]) -> dict[str, Any]:
        """发一条命令，等它的回应；失败时抛出 PiError。"""
        if not self.alive or self._process is None or self._process.stdin is None:
            raise PiError("Pi 没有在运行")
        key = uuid.uuid4().hex
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[key] = answer
        try:
            self._process.stdin.write(json.dumps({**command, "id": key}, ensure_ascii=False).encode() + b"\n")
            await self._process.stdin.drain()
            response = await answer
        finally:
            self._waiting.pop(key, None)
        if not response.get("success"):
            raise PiError(str(response.get("error") or "Pi 拒绝了命令"))
        return response.get("data") or {}

    async def close(self) -> None:
        """先关标准输入让它自己退出，等不到再结束进程。"""
        process = self._process
        if process is None:
            return
        if process.returncode is None and process.stdin:
            process.stdin.close()
            try:
                # Pi 的 OAuth 刷新最长 15 秒，留时间让轮换后的凭据写回。
                async with asyncio.timeout(20 if self.oauth else 3):
                    await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()
        for task in (self._reader, self._stderr):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _read(self) -> None:
        assert self._process and self._process.stdout
        try:
            # readline 只按换行分；JSON 字符串里的 U+2028 不会被当成分隔
            while line := await self._process.stdout.readline():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("type") == "response" and (waiting := self._waiting.get(record.get("id"))):
                    if not waiting.done():
                        waiting.set_result(record)
                else:
                    self.events.put_nowait(record)
        finally:
            for waiting in self._waiting.values():
                if not waiting.done():
                    waiting.set_exception(PiError("Pi 退出了"))
            self.events.put_nowait(None)

    async def _drain_stderr(self) -> None:
        assert self._process and self._process.stderr
        while line := await self._process.stderr.readline():
            event(log, logging.WARNING, "pi_stderr", line=line.decode(errors="replace").rstrip()[:500])
