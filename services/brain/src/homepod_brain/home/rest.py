"""通过 Home Assistant 的 REST 接口控制设备。"""

from __future__ import annotations

import time

import aiohttp

from ..config import HomeAssistant
from ..models import ActionResult, DeviceCommand
from ..usage import Usage
from .base import Entity, HomeUnreachable

# 这几种原因说明 Home Assistant 本身有问题，其余的只是这个设备有问题
_BROKEN = {"unauthorized": "不接受令牌", "unreachable": "连不上", "timeout": "超时没有回应"}


class HomeAssistantRest:
    def __init__(self, config: HomeAssistant, token: str, http: aiohttp.ClientSession, usage: Usage) -> None:
        self._url = config.url
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = aiohttp.ClientTimeout(total=config.timeout_s)
        self._domains = config.allowed_domains
        self._http = http
        self._usage = usage

    async def execute(self, command: DeviceCommand) -> ActionResult:
        started = time.monotonic()
        # 实体不存在或离线时，服务接口照样返回 200 和空列表（2026.12.3 实测），只能先查状态
        state, problem = await self._read_state(command.entity_id)
        if state == "unavailable":
            problem = "unavailable"
        problem = problem or await self._call_service(command)
        self._usage.add("home_assistant", started, _BROKEN.get(problem))
        return ActionResult(command, ok=problem is None, reason=problem)

    async def state(self, entity_id: str) -> str | None:
        return (await self._read_state(entity_id))[0]

    async def entities(self) -> list[Entity]:
        started = time.monotonic()
        try:
            found = await self._list_entities()
        except HomeUnreachable as exc:
            self._usage.add("home_assistant", started, _BROKEN.get(str(exc), "返回的内容不对"))
            raise
        self._usage.add("home_assistant", started)
        return found

    async def _list_entities(self) -> list[Entity]:
        try:
            async with self._http.get(
                f"{self._url}/api/states", headers=self._headers, timeout=self._timeout, allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise HomeUnreachable(_refusal(response.status))
                return [
                    Entity(item["entity_id"], item["attributes"].get("friendly_name", ""), item["state"])
                    for item in await response.json()
                    if item["entity_id"].split(".")[0] in self._domains
                ]
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HomeUnreachable("unreachable") from exc

    async def _read_state(self, entity_id: str) -> tuple[str | None, str | None]:
        """返回状态和取不到的原因。"""
        try:
            async with self._http.get(
                f"{self._url}/api/states/{entity_id}",
                headers=self._headers,
                timeout=self._timeout,
                allow_redirects=False,
            ) as response:
                if response.status == 404:
                    return None, "not_found"
                if response.status != 200:
                    return None, _refusal(response.status)
                body = await response.json()
                if not isinstance(body, dict) or not isinstance(body.get("state"), str):
                    return None, "unreachable"
                return body["state"], None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None, "unreachable"

    async def _call_service(self, command: DeviceCommand) -> str | None:
        domain, service = command.service.split(".", 1)
        try:
            async with self._http.post(
                f"{self._url}/api/services/{domain}/{service}",
                json={**command.data, "entity_id": command.entity_id},
                headers=self._headers,
                timeout=self._timeout,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return _refusal(response.status)
                # 成功时返回状态有变化的实体列表，可以是空的；反向代理的登录页也是 200，但不是列表
                return None if isinstance(await response.json(), list) else "rejected"
        except (aiohttp.ContentTypeError, ValueError):
            return "rejected"
        except aiohttp.ClientConnectorError:
            return "unreachable"
        except (aiohttp.ClientError, TimeoutError):
            # 请求已经送出，动作可能已经生效；不重试，免得喂两次
            return "timeout"


def _refusal(status: int) -> str:
    return "unauthorized" if status in (401, 403) else "rejected"
