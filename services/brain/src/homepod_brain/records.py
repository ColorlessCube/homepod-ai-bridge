"""请求记录：最近每句话的经过和两边的录音，存在 data 目录的 SQLite 里，供界面查看和重放。"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_TABLE = """CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,  -- 收到请求的时刻，Unix 微秒
    outcome TEXT NOT NULL,   -- apple、ours、failed；working 是听清了、还没有回复
    matched TEXT NOT NULL,   -- 命中的规则和设备，写成 ,甲,乙,
    plan TEXT NOT NULL,
    request TEXT NOT NULL,   -- 上游发来的原文，可以重放
    siri TEXT NOT NULL,      -- Siri 的结果，和请求里的 siri 同一个格式
    reply BLOB               -- 我们合成的声音，Ogg
)"""


@dataclass
class Entry:
    id: int
    plan: dict[str, Any]
    request: dict[str, Any]
    siri: dict[str, Any]
    reply: bytes | None
    working: bool = False

    @property
    def outcome(self) -> str:
        if self.working:
            return "working"
        # 没人说话不算出错：误唤醒时常有
        if self.plan["mode"] == "error" or set(self.plan["degraded"]) - {"asr_no_speech"}:
            return "failed"
        return "ours" if self.plan["apple_reply"] == "discard" else "apple"


class Records:
    """方法都会读写硬盘，要放在线程里调用。"""

    def __init__(self, directory: Path, keep: int, with_audio: bool) -> None:
        self._keep = keep
        self._with_audio = with_audio
        self._lock = threading.Lock()
        path = directory / "records.db"
        directory.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.execute(_TABLE)
            # 处理到一半时服务重启了，这些再也等不到回复
            self._db.execute("DELETE FROM records WHERE outcome = 'working'")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def save(self, entry: Entry) -> None:
        """新增，或者用同一个编号更新。"""
        request, siri, reply = entry.request, entry.siri, entry.reply
        if not self._with_audio:
            request, siri, reply = _without_audio(request), _without_audio(siri), None
        matched = f",{','.join(entry.plan['debug']['matched'])},"
        row = (entry.id, entry.outcome, matched, _dump(entry.plan), _dump(request), _dump(siri), reply)
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?, ?, ?)", row)
            self._db.execute(
                "DELETE FROM records WHERE id <= (SELECT id FROM records ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (self._keep,),
            )

    def delete(self, record_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM records WHERE id = ?", (record_id,))

    def list(self, outcome: str | None, matched: str | None, before: int | None, limit: int) -> list[dict[str, Any]]:
        """从新到旧。"""
        wanted = {
            "outcome = ?": outcome,
            "instr(matched, ?)": f",{matched}," if matched else None,
            "id < ?": before,
        }
        used = {condition: value for condition, value in wanted.items() if value is not None}
        where = f"WHERE {' AND '.join(used)}" if used else ""
        with self._lock:
            rows = self._db.execute(
                f"SELECT id, outcome, plan FROM records {where} ORDER BY id DESC LIMIT ?", (*used.values(), limit)
            ).fetchall()
        return [{"id": row["id"], "outcome": row["outcome"], "plan": json.loads(row["plan"])} for row in rows]

    def get(self, record_id: int) -> Entry | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            return None
        plan, request, siri = (json.loads(row[name]) for name in ("plan", "request", "siri"))
        return Entry(row["id"], plan, request, siri, row["reply"])


def _without_audio(message: dict[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in message.items() if key != "audio"}
    if isinstance(kept.get("siri"), dict):
        kept["siri"] = _without_audio(kept["siri"])
    return kept


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
