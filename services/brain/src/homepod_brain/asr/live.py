"""边说边识别：录音一到就转给识别服务，说完时文字基本已经出来。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from .base import Transcript

Batches = asyncio.Queue[Sequence[bytes] | None]  # 一批一批的裸 Opus 包，None 表示说完了


class Hearing:
    def __init__(self, source: str, listen: Callable[[Batches, int], Awaitable[Transcript]], channels: int) -> None:
        self.source = source
        self._batches: Batches = asyncio.Queue()
        self._task = asyncio.ensure_future(listen(self._batches, channels))
        # 用户中途取消时没人来取结果，这里取走出错的原因，免得日志里多一条没人处理的错误
        self._task.add_done_callback(lambda task: task.cancelled() or task.exception())

    def feed(self, packets: Sequence[bytes]) -> None:
        self._batches.put_nowait(packets)

    def finish(self) -> None:
        self._batches.put_nowait(None)

    async def result(self) -> Transcript:
        # 不直接等：超时的时候，要等识别服务答应断开才会返回，那可能又是十秒
        return await asyncio.shield(self._task)

    def close(self) -> None:
        self._task.cancel()
