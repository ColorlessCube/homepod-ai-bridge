"""Scripted stand-in for the voice service on a loopback port: POST /v1/process,
POST /v1/requests/{id} and the GET /v1/stream WebSocket. Records what it was sent.

REST steps: {"plan": {...}, "delay": s, "status": n, "garbage": bool}.
Stream steps (one per connection): {"plan": {...} (full plan, packets included),
"delay": s before the plan, "batch": packets per audio message, "gap": s between
messages, "error": code instead of a plan, "reject": HTTP status for the handshake,
"close_before_plan": bool, "cut_after": packets sent before dropping the connection,
"handshake_delay": s before accepting the WebSocket, "first_audio": fields added to the
first audio message, such as listen_after}. Like the real service (2026-12-24),
speech packets count only from audio messages ("speech"), not from start.
"""

from __future__ import annotations

import json
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, CloseConnection, Request, TextMessage


class FakeBrain(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, script: list[dict[str, Any]] | None = None,
                 stream_script: list[dict[str, Any]] | None = None,
                 report: dict[str, Any] | None = None) -> None:
        self.script = script or [{"status": 500}]
        self.stream_script = stream_script or [{"error": "no_script"}]
        # Answer to every report: {"plan": {...}, "delay": s before the first of a request}.
        self.report = report or {"plan": {"apple_reply": "use", "mode": "passthrough"}}
        self.process_calls: list[dict[str, Any]] = []
        self.report_calls: list[tuple[str, dict[str, Any]]] = []
        self.stream_calls: list[dict[str, Any]] = []
        self.answered_at: list[float] = []
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: FakeBrain

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/process":
            index = len(self.server.process_calls)
            self.server.process_calls.append(body)
            step = self.server.script[min(index, len(self.server.script) - 1)]
        else:
            self.server.report_calls.append((self.path.rsplit("/", 1)[-1], body))
            first = all(rid != self.path.rsplit("/", 1)[-1] for rid, _ in self.server.report_calls[:-1])
            step = self.server.report if first else {"plan": self.server.report["plan"]}  # delay: first only
        time.sleep(step.get("delay", 0.0))
        raw = b"<html>" if step.get("garbage") else json.dumps(step.get("plan", {})).encode()
        self.send_response(step.get("status", 200))
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        if self.path == "/v1/process":
            self.server.answered_at.append(time.monotonic())

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/v1/stream":
            self.send_error(404)
            return
        index = len(self.server.stream_calls)
        call: dict[str, Any] = {"authorization": self.headers.get("Authorization"), "messages": [],
                                "canceled": False, "disconnected": False, "plan_sent": False,
                                "audio_sent": 0, "done_sent": False, "speech": []}
        self.server.stream_calls.append(call)
        step = self.server.stream_script[min(index, len(self.server.stream_script) - 1)]
        if step.get("reject"):
            self.send_response(step["reject"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.close_connection = True
        time.sleep(step.get("handshake_delay", 0.0))
        _Stream(self, call, step).run()


class _Stream:
    def __init__(self, handler: _Handler, call: dict[str, Any], step: dict[str, Any]) -> None:
        self.sock: socket.socket = handler.connection
        self.call = call
        self.step = step
        self.server = handler.server
        self.ws = WSConnection(ConnectionType.SERVER)
        raw = handler.raw_requestline + b"".join(
            f"{k}: {v}\r\n".encode() for k, v in handler.headers.items()) + b"\r\n"
        self.ws.receive_data(raw)
        for event in self.ws.events():
            if isinstance(event, Request):
                self.sock.sendall(self.ws.send(AcceptConnection()))

    def run(self) -> None:
        # Speech until end (or cancel / disconnect).
        while True:
            message = self._next_message(None)
            if message is None:
                self.call["disconnected"] = True
                return
            self.call["messages"].append(message)
            if message.get("type") == "audio":
                self.call["speech"] += message.get("packets_base64", [])
            if message.get("type") == "cancel":
                self.call["canceled"] = True
                return
            if message.get("type") == "end":
                break
        if not self._idle(self.step.get("delay", 0.0)):
            return
        if self.step.get("error"):
            self._send({"type": "error", "error": {"code": self.step["error"], "message": "scripted"}})
            self._close()
            return
        if self.step.get("close_before_plan"):
            self._close()
            return
        plan = json.loads(json.dumps(self.step["plan"]))
        audio = plan.get("audio") if isinstance(plan.get("audio"), dict) else None
        packets = audio.pop("packets_base64", []) if audio else []
        if audio:
            audio.pop("packet_count", None)
            audio.pop("duration_ms", None)
        self._send({"type": "plan", **plan})
        self.call["plan_sent"] = True
        self.server.answered_at.append(time.monotonic())
        batch = self.step.get("batch", 25)
        cut = self.step.get("cut_after")
        for start in range(0, len(packets), batch):
            if cut is not None and start >= cut:
                self.sock.close()  # dropped mid-reply, no close frame
                return
            extra = self.step.get("first_audio", {}) if start == 0 else {}
            self._send({"type": "audio", "packets_base64": packets[start:start + batch], **extra})
            self.call["audio_sent"] += len(packets[start:start + batch])
            if not self._idle(self.step.get("gap", 0.0)):
                return
        self._send({"type": "done"})
        self.call["done_sent"] = True
        self._close()

    def _idle(self, seconds: float) -> bool:
        """Wait, watching for a cancel or disconnect; False if the turn is over."""
        deadline = time.monotonic() + seconds
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            message = self._next_message(left)
            if message == {}:
                return True
            if message is None:
                self.call["disconnected"] = True
                return False
            self.call["messages"].append(message)
            if message.get("type") == "cancel":
                self.call["canceled"] = True
                return False

    def _next_message(self, timeout: float | None) -> dict[str, Any] | None:
        """The next message; {} on timeout; None when the proxy went away."""
        parts: list[str] = []
        self.sock.settimeout(timeout)
        try:
            while True:
                for event in self.ws.events():
                    if isinstance(event, TextMessage):
                        parts.append(event.data)
                        if event.message_finished:
                            return json.loads("".join(parts))
                    elif isinstance(event, CloseConnection):
                        return None
                data = self.sock.recv(65536)
                if not data:
                    return None
                self.ws.receive_data(data)
        except socket.timeout:
            return {}
        except OSError:
            return None
        finally:
            self.sock.settimeout(None)

    def _send(self, message: dict[str, Any]) -> None:
        self.sock.sendall(self.ws.send(TextMessage(data=json.dumps(message, ensure_ascii=False))))

    def _close(self) -> None:
        try:
            self.sock.sendall(self.ws.send(CloseConnection(code=1000)))
        except Exception:
            pass
