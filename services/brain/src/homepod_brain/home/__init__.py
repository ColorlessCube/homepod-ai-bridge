"""家庭设备控制。没有配置时 build 返回 None，设备命令交还给 Siri。"""

from __future__ import annotations

from typing import Protocol

import aiohttp

from ..config import Config, secret
from ..models import ActionResult, DeviceCommand
from ..usage import Usage
from .base import Entity, HomeUnreachable
from .mock import MockHome
from .rest import HomeAssistantRest

__all__ = ["Entity", "HomeAssistantRest", "HomeController", "HomeUnreachable", "MockHome", "build"]


class HomeController(Protocol):
    async def execute(self, command: DeviceCommand) -> ActionResult: ...

    async def state(self, entity_id: str) -> str | None:
        """一个实体现在的状态，取不到时返回 None。"""
        ...

    async def entities(self) -> list[Entity]:
        """允许控制的全部实体；取不到时抛出 HomeUnreachable。"""
        ...


def build(config: Config, http: aiohttp.ClientSession, usage: Usage) -> HomeController | None:
    options = config.home_assistant
    if options.backend == "mock":
        return MockHome(config.devices.values(), usage)
    token = secret(options.token_env)
    return HomeAssistantRest(options, token, http, usage) if options.url and token else None
