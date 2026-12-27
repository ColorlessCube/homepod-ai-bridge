from __future__ import annotations

import base64
import json
import os
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any

from .ace import (
    AceFormatError,
    AceStreamDecoder,
    Frame,
    decode_plist_frame,
    to_jsonable,
)


class AceSession:
    def __init__(
        self,
        session_id: str,
        host: str,
        path: str,
        client: str,
        max_events: int,
        max_event_bytes: int,
    ) -> None:
        self.id = session_id
        self.host = host
        self.path = path
        self.client = client
        self.started_at = time.time()
        self.updated_at = self.started_at
        self.max_events = max_events
        self.max_event_bytes = max_event_bytes
        self._lock = threading.RLock()
        self._decoders = {
            "request": AceStreamDecoder(),
            "response": AceStreamDecoder(),
        }
        self._disabled: dict[str, bool] = {"request": False, "response": False}
        self._events: list[dict[str, Any]] = []
        self._event_bytes = 0
        self._total_events = 0
        self._direction_frames = {"request": 0, "response": 0}
        self._classes: Counter[str] = Counter()
        self.error: str | None = None
        self.truncated = False
        self.closed_at: float | None = None

    def feed(self, direction: str, data: bytes) -> list[Frame]:
        with self._lock:
            if self._disabled[direction]:
                return []
            decoder = self._decoders[direction]
            try:
                frames = decoder.feed(data)
            except AceFormatError as exc:
                self._disabled[direction] = True
                message = f"{direction}: {exc}"
                if self.error is None:
                    self.error = message
                return []
            for frame in frames:
                self._record_frame_locked(direction, frame)
            return frames

    def _record_frame_locked(self, direction: str, frame: Frame) -> None:
        now = time.time()
        self.updated_at = now
        self._direction_frames[direction] += 1
        total = self._total_events + 1
        self._total_events = total
        event: dict[str, Any] = {
            "seq": total,
            "ts": round(now, 3),
            "direction": direction,
            "type": frame.type,
        }
        if frame.type in (3, 4):
            event["value"] = frame.value
        else:
            payload = frame.payload or b""
            event["size"] = len(payload)
            if frame.type == 2:
                try:
                    plist = decode_plist_frame(frame)
                except AceFormatError as exc:
                    event["payload_b64"] = base64.b64encode(payload).decode("ascii")
                    event["plist_error"] = str(exc)
                else:
                    event["plist"] = to_jsonable(plist)
                    if isinstance(plist, dict):
                        cls = plist.get("$class")
                        if isinstance(cls, str) and cls:
                            self._classes[cls] += 1
            else:
                event["payload_b64"] = base64.b64encode(payload).decode("ascii")

        try:
            encoded = json.dumps(event, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            encoded = json.dumps(
                {"seq": total, "direction": direction, "type": frame.type, "error": "unserializable"},
                ensure_ascii=False,
            ).encode("utf-8")
            event = json.loads(encoded)
        size = len(encoded)
        if (
            len(self._events) >= self.max_events
            or self._event_bytes + size > self.max_event_bytes
        ):
            self.truncated = True
            return
        self._events.append(event)
        self._event_bytes += size

    def mark_error(self, message: str) -> None:
        with self._lock:
            if self.error is None:
                self.error = message
            self.updated_at = time.time()

    def mark_closed(self) -> None:
        with self._lock:
            if self.closed_at is None:
                self.closed_at = time.time()
                self.updated_at = self.closed_at

    def summary(self) -> dict[str, Any]:
        with self._lock:
            req_dec = self._decoders["request"]
            resp_dec = self._decoders["response"]
            return {
                "id": self.id,
                "host": self.host,
                "path": self.path,
                "client": self.client,
                "started_at": round(self.started_at, 3),
                "updated_at": round(self.updated_at, 3),
                "closed_at": round(self.closed_at, 3) if self.closed_at else None,
                "request_frames": self._direction_frames["request"],
                "response_frames": self._direction_frames["response"],
                "request_bytes": req_dec.input_bytes,
                "response_bytes": resp_dec.input_bytes,
                "events_total": self._total_events,
                "events_retained": len(self._events),
                "truncated": self.truncated,
                "classes": dict(self._classes),
                "error": self.error,
            }

    def filtered_events(
        self,
        direction: str | None = None,
        frame_type: int | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        with self._lock:
            result: list[dict[str, Any]] = []
            total = 0
            for event in self._events:
                if direction is not None and event["direction"] != direction:
                    continue
                if frame_type is not None and event["type"] != frame_type:
                    continue
                if total >= offset and (limit is None or len(result) < limit):
                    result.append(event)
                total += 1
            return total, result


class SessionStore:
    def __init__(
        self,
        max_sessions: int = 50,
        max_events: int = 4000,
        max_event_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        self.max_sessions = max_sessions
        self.max_events = max_events
        self.max_event_bytes = max_event_bytes
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, AceSession] = OrderedDict()

    def create(self, session_id: str, host: str, path: str, client: str) -> AceSession:
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None:
                return existing
            session = AceSession(
                session_id,
                host,
                path,
                client,
                self.max_events,
                self.max_event_bytes,
            )
            self._sessions[session_id] = session
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            return session

    def get(self, session_id: str) -> AceSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def feed(self, session_id: str, direction: str, data: bytes) -> list[Frame]:
        session = self.get(session_id)
        if session is None:
            return []
        return session.feed(direction, data)

    def mark_error(self, session_id: str, message: str) -> None:
        session = self.get(session_id)
        if session is not None:
            session.mark_error(message)

    def mark_closed(self, session_id: str) -> None:
        session = self.get(session_id)
        if session is not None:
            session.mark_closed()

    def list_summaries(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())[-max(0, limit):]
        return [session.summary() for session in reversed(sessions)]

    def summary(self, session_id: str) -> dict[str, Any] | None:
        session = self.get(session_id)
        return session.summary() if session else None

    def events(
        self,
        session_id: str,
        direction: str | None = None,
        frame_type: int | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[dict[str, Any], int, list[dict[str, Any]]] | None:
        session = self.get(session_id)
        if session is None:
            return None
        total, events = session.filtered_events(direction, frame_type, offset, limit)
        return session.summary(), total, events


class RawCapture:
    def __init__(self, directory: str, enabled: bool) -> None:
        self.directory = Path(directory)
        self.enabled = enabled

    def path_for(self, flow_id: str, direction: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in flow_id)
        return self.directory / f"{safe}.{direction}.bin"

    def write(self, flow_id: str, direction: str, data: bytes) -> None:
        if not self.enabled or not data:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path_for(flow_id, direction)
        with open(path, "ab") as handle:
            handle.write(data)
