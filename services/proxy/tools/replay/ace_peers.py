"""Fake HomePod client and fake Apple ACE server that replay a captured session.

Both sides re-create frames from a management-API events export
(data/live_capture/<id>.events.json). The server answers each request frame with the
response frames that followed it in the capture, after the same delay; the client sends
request frames on the captured timeline. Neither reacts to content, so what the client
receives shows exactly what the proxy changed.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import plistlib
import select
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from homepod_proxy.ace import AceStreamDecoder, AceStreamEncoder, Frame


def from_jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$base64"}:
            return base64.b64decode(value["$base64"])
        if set(value) == {"$datetime"}:
            return dt.datetime.fromisoformat(value["$datetime"])
        if set(value) == {"$uid"}:
            return plistlib.UID(value["$uid"])
        return {k: from_jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_jsonable(v) for v in value]
    return value


def event_frame(event: dict[str, Any]) -> Frame:
    if event["type"] in (3, 4):
        return Frame(event["type"], event["value"])
    if "plist" in event:
        payload = plistlib.dumps(from_jsonable(event["plist"]), fmt=plistlib.FMT_BINARY, sort_keys=False)
    else:
        payload = base64.b64decode(event["payload_b64"])
    return Frame(event["type"], len(payload), payload)


@dataclass
class Capture:
    request: list[tuple[float, Frame]]  # (offset seconds, frame)
    response: list[tuple[int, float, Frame]]  # (anchor request index, delay seconds, frame)

    @classmethod
    def load(cls, path: Path, max_gap_s: float = 1.5) -> "Capture":
        events = json.loads(path.read_text("utf-8"))["events"]
        request: list[tuple[float, Frame]] = []
        response: list[tuple[int, float, Frame]] = []
        clock = 0.0
        last_ts: float | None = None
        anchor_ts = events[0]["ts"]
        for event in events:
            if event["direction"] == "request":
                if last_ts is not None:
                    clock += min(event["ts"] - last_ts, max_gap_s)
                last_ts = anchor_ts = event["ts"]
                request.append((clock, event_frame(event)))
            else:
                delay = min(max(event["ts"] - anchor_ts, 0.0), max_gap_s)
                response.append((len(request) - 1, delay, event_frame(event)))
        return cls(request, response)


@dataclass
class Received:
    t: float
    frame: Frame


def _pump(conn: ssl.SSLSocket, timeout: float) -> bytes | None:
    """Read what is available within timeout; b"" if nothing, None once the peer closed.

    One thread does all reads and writes: an SSLSocket must not be used from two at once.
    """
    if not conn.pending():
        readable, _, _ = select.select([conn], [], [], max(timeout, 0.0))
        if not readable:
            return b""
    try:
        data = conn.recv(65536)
    except ssl.SSLWantReadError:
        return b""
    except (OSError, ssl.SSLError):
        return None
    return data or None


class FakeAppleServer:
    """close_at / garbage_at: seconds after the connection starts at which Apple's side
    closes, or sends bytes that are not ACE; the time it did so is kept in event_at.
    first_early: send the first recorded response frame before any request frame arrives."""

    def __init__(self, capture: Capture, certfile: str, keyfile: str,
                 close_at: float | None = None, garbage_at: float | None = None,
                 first_early: bool = False) -> None:
        self.capture = capture
        self.first_early = first_early
        self.close_at = close_at
        self.garbage_at = garbage_at
        self.event_at: float | None = None
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(certfile, keyfile)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.request_frames: list[Frame] = []
        self.error: str | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            raw, _ = self.sock.accept()
            started = time.monotonic()
            conn = self.ctx.wrap_socket(raw, server_side=True)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            data: bytes | None = head.split(b"\r\n\r\n", 1)[1]
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            encoder = AceStreamEncoder()
            decoder = AceStreamDecoder()
            pending = list(self.capture.response)
            if self.first_early and pending:
                conn.sendall(encoder.encode([pending.pop(0)[2]]))
            arrivals: dict[int, float] = {}
            while data is not None:
                if data:
                    for frame in decoder.feed(data):
                        arrivals[len(self.request_frames)] = time.monotonic()
                        self.request_frames.append(frame)
                due = []
                now = time.monotonic()
                while pending and pending[0][0] in arrivals and arrivals[pending[0][0]] + pending[0][1] <= now:
                    due.append(pending.pop(0)[2])
                if due:
                    conn.sendall(encoder.encode(due))
                if self.garbage_at is not None and self.event_at is None and now - started >= self.garbage_at:
                    conn.sendall(b"\xff" * 64)
                    self.event_at = time.monotonic()
                if self.close_at is not None and now - started >= self.close_at:
                    self.event_at = time.monotonic()
                    conn.shutdown(socket.SHUT_RDWR)  # wrap_socket took over raw's descriptor
                    break
                data = _pump(conn, 0.005)
            conn.close()
        except Exception as exc:  # reported by the runner
            self.error = repr(exc)


@dataclass
class FakeHomePod:
    proxy_port: int
    target_port: int
    capture: Capture
    received: list[Received] = field(default_factory=list)
    error: str | None = None
    started_at: float = 0.0
    closed_at: float | None = None  # when the proxy closed the connection
    first_delay_s: float = 0.0  # pause between the request head and the first frame

    def run(self, linger_s: float = 4.0) -> None:
        sock = socket.create_connection(("127.0.0.1", self.proxy_port), timeout=30)
        sock.sendall(
            f"CONNECT 127.0.0.1:{self.target_port} HTTP/1.1\r\nHost: 127.0.0.1:{self.target_port}\r\n\r\n".encode()
        )
        reply = b""
        while b"\r\n\r\n" not in reply:
            reply += sock.recv(4096)
        if b" 200" not in reply.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"CONNECT refused: {reply[:80]!r}")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn = ctx.wrap_socket(sock)
        conn.sendall(
            b"ACE /ace HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Length: 2000000000\r\n"
            b"User-Agent: replay\r\n\r\n"
        )
        time.sleep(self.first_delay_s)
        start = self.started_at = time.monotonic()
        encoder = AceStreamEncoder()
        decoder = AceStreamDecoder()
        head = b""
        queue = list(self.capture.request)
        end_at: float | None = None
        while True:
            now = time.monotonic()
            while queue and start + queue[0][0] <= now:
                conn.sendall(encoder.encode([queue.pop(0)[1]]))
            if not queue and end_at is None:
                end_at = now + linger_s
            if end_at is not None and now >= end_at:
                break
            next_send = start + queue[0][0] if queue else end_at
            data = _pump(conn, min(0.01, max(0.0, (next_send or now) - now)))
            if data is None:
                self.closed_at = time.monotonic()
                self.error = "connection closed by proxy"
                break
            if not data:
                continue
            if end_at is not None:  # a long reply may still be streaming in
                end_at = max(end_at, time.monotonic() + 2.0)
            if head is not None:
                head += data
                if b"\r\n\r\n" not in head:
                    continue
                data = head.split(b"\r\n\r\n", 1)[1]
                head = None
            t = time.monotonic() - start
            for frame in decoder.feed(data):
                self.received.append(Received(t, frame))
        conn.close()
