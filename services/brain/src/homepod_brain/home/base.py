"""家庭设备控制共用的数据。"""

from __future__ import annotations

from dataclasses import dataclass


class HomeUnreachable(Exception):
    """连不上，或者令牌不被接受；内容是 ActionResult 用的那几种原因。"""


@dataclass(frozen=True)
class Entity:
    entity_id: str
    name: str
    state: str
