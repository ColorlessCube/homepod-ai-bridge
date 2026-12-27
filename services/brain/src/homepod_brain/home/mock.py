"""演练用的家：设备就是配置里写的那些，记住状态，不连接任何设备。"""

from __future__ import annotations

import time
from collections.abc import Iterable
from datetime import UTC, datetime

from ..config import Device
from ..models import ActionResult, DeviceCommand
from ..usage import Usage
from .base import Entity

_AFTER = {"turn_on": "on", "turn_off": "off"}


class MockHome:
    def __init__(self, devices: Iterable[Device], usage: Usage) -> None:
        self._names = {device.entity_id: device.name for device in devices}
        self._states: dict[str, str] = {}
        self._usage = usage

    async def execute(self, command: DeviceCommand) -> ActionResult:
        self._usage.add("home_assistant", time.monotonic())
        pressed_at = datetime.now(UTC).isoformat()  # 按钮的状态是最后一次按下的时刻
        self._states[command.entity_id] = _AFTER.get(command.service.split(".")[1], pressed_at)
        return ActionResult(command, ok=True)

    async def state(self, entity_id: str) -> str | None:
        return self._states.get(entity_id, "unknown" if entity_id.startswith(("button.", "scene.")) else "off")

    async def entities(self) -> list[Entity]:
        return [Entity(entity_id, name, await self.state(entity_id)) for entity_id, name in self._names.items()]
