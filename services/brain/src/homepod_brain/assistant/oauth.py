"""Pi 的 ChatGPT 设备码登录。设备码仅在本次授权期间留在内存中，令牌由 Pi 管理。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

PROVIDER = "openai-codex"
VERIFY_URL = "https://auth.openai.com/codex/device"
_SCRIPT = Path(__file__).with_suffix(".mjs")


def _expiry(path: Path) -> int | None:
    """只向外暴露到期秒数。过期的 access token 仍可在下次问答前由 Pi 自动刷新。"""
    try:
        credential = json.loads(path.read_text(encoding="utf-8"))[PROVIDER]
        if credential["type"] == "oauth" and credential["access"] and credential["refresh"]:
            return int(credential["expires"]) // 1000
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def _sdk_directory(command: str) -> Path:
    executable = shutil.which(command)
    if not executable:
        raise FileNotFoundError("Pi")
    return Path(executable).resolve().parent


async def _launch(command: str, home: Path) -> asyncio.subprocess.Process:
    # Pi 的 npm 安装包含同版本 SDK。进程不继承主服务中的 API Key 或管理员令牌。
    return await asyncio.create_subprocess_exec(
        "node",
        "--input-type=module",
        "-e",
        await asyncio.to_thread(_SCRIPT.read_text, encoding="utf-8"),
        cwd=await asyncio.to_thread(_sdk_directory, command),
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "PI_CODING_AGENT_DIR": str(home),
            "PI_OFFLINE": "1",
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4096,
    )


class ChatGPTAuth:
    def __init__(self, home: Path, install: Callable[[Path | None], Awaitable[None]]):
        self.home = home.resolve()
        self.path = self.home / "auth.json"
        self._install = install
        self._actions = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._progress: dict[str, Any] = {}
        self.refresh_failed = False

    @property
    def authorized(self) -> bool:
        return not self.signing_out and _expiry(self.path) is not None

    @property
    def signing_out(self) -> bool:
        return self._progress.get("status") == "signing_out"

    def status(self) -> dict[str, Any]:
        if self.signing_out:
            return {"status": "signing_out", "authorized": False}
        expires = _expiry(self.path)
        result: dict[str, Any] = {"authorized": expires is not None, "status": "signed_out"}
        if expires is not None:
            result.update(status="authorized", expires_at=expires)
        if self.refresh_failed:
            result.update(status="error", message="ChatGPT 授权暂时不可用，下次提问时会重试。也可重新授权。")
        return result | self._progress

    def commit(self, candidate: Path | None) -> None:
        """在助手停止使用旧会话后，原子切换或移除这一个账号的凭据。"""
        if candidate is None:
            self.path.unlink(missing_ok=True)
        else:
            candidate.replace(self.path)
        self.refresh_failed = False

    async def action(self, action: str, command: str) -> dict[str, Any]:
        async with self._actions:
            if self.signing_out:
                return self.status()
            if action == "start":
                if not self._task or self._task.done():
                    self._progress = {"status": "starting"}
                    self._task = asyncio.create_task(self._login(command))
            else:
                await self._cancel()
                if action == "logout":
                    # 避免等候正在回答的请求导致前端超时。退出期间不再接受新的 OAuth 问答。
                    self._progress = {"status": "signing_out"}
                    self._task = asyncio.create_task(self._logout())
                    await asyncio.wait({self._task}, timeout=0.2)
            return self.status()

    async def _logout(self) -> None:
        try:
            await self._install(None)
            self._progress = {}
        except (OSError, RuntimeError):
            self._progress = {"status": "error", "message": "退出失败，请检查数据目录权限后重试。"}

    async def close(self) -> None:
        async with self._actions:
            if self.signing_out and self._task:
                await self._task
            else:
                await self._cancel()

    async def _cancel(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._progress = {}

    async def _login(self, command: str) -> None:
        try:
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            # 重新授权期间保留已有账号，取消或失败不能覆盖它。临时目录与最终文件同盘。
            with tempfile.TemporaryDirectory(dir=self.home, prefix=".login-") as directory:
                home = Path(directory)
                proc = await _launch(command, home)
                try:
                    await self._wait_for_login(proc)
                finally:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()
                candidate = home / "auth.json"
                if _expiry(candidate) is None:
                    raise ValueError("invalid credentials")
                candidate.chmod(0o600)
                self._progress = {"status": "finishing"}
                await self._install(candidate)
                self._progress = {}
        except TimeoutError:
            self._progress = {"status": "expired", "message": "设备码已过期，请重新登录。"}
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            self._progress = {"status": "error", "message": "登录未完成，请检查网络、Pi 安装和设备码登录权限后重试。"}

    async def _wait_for_login(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            async with asyncio.timeout(30):
                event = json.loads(await proc.stdout.readline())
        except TimeoutError:
            raise ValueError("no prompt") from None
        code, seconds = event["user_code"], event["expires_in"]
        if event["verification_uri"] != VERIFY_URL or not re.fullmatch(r"[0-9A-Za-z-]{4,32}", code):
            raise ValueError("invalid prompt")
        if type(seconds) is not int or not 0 < seconds <= 1800:
            raise ValueError("invalid timeout")
        deadline = time.time() + seconds
        self._progress = {
            "status": "pending",
            "user_code": code,
            "verification_uri": VERIFY_URL,
            "device_expires_at": int(deadline),
        }
        async with asyncio.timeout(seconds):
            if await proc.wait() != 0:
                if time.time() >= deadline - 1:
                    raise TimeoutError
                raise ValueError("login failed")
