"""Streaming form of the voice-service transport: GET /v1/stream, one WebSocket per turn.

Runs on the proxy's asyncio event loop. The proxy sends start (the audio format only:
the service, as of 2026-12-24, takes packets only from audio messages), then the
batches gathered while connecting and each later batch as audio, in order, then end
at the HomePod's FinishSpeech; cancel (or closing) before a plan makes the service drop
the turn. The service answers plan (no packets), audio batches, then done; or error.
Nothing is ever resent: a failed or closed connection is not reopened.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import ssl
from typing import Any, Callable
from urllib.parse import urlsplit

from wsproto import ConnectionType, WSConnection
from wsproto.connection import ConnectionState
from wsproto.events import (
    AcceptConnection,
    CloseConnection,
    Ping,
    RejectConnection,
    Request,
    TextMessage,
)
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from .brain_client import BrainClient, BrainError, decode_packets
from .brain_transport import USER_SAMPLE_RATE, ResultCallback, Runner, TurnMeta, TurnSink, report_via

logger = logging.getLogger(__name__)
READ_SIZE = 65536


def _b64(packets: list[bytes]) -> list[str]:
    return [base64.b64encode(p).decode("ascii") for p in packets]


class StreamTransport:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_s: float,
        client: BrainClient,
        runner: Runner,
        loop: asyncio.AbstractEventLoop,
        guard: Callable[[Callable[[], None]], None],
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"invalid voice service URL: {base_url!r}")
        self.tls = parts.scheme == "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.tls else 80)
        default_port = parts.port is None or parts.port == (443 if self.tls else 80)
        self.host_header = self.host if default_port else f"{self.host}:{self.port}"
        self.path = parts.path.rstrip("/") + "/v1/stream"
        self.token = token
        self.timeout_s = timeout_s
        self.client = client
        self.runner = runner
        self.loop = loop
        self.guard = guard

    def open_turn(self, meta: TurnMeta, sink: TurnSink) -> "StreamChannel":
        return StreamChannel(self, meta, sink)


class StreamChannel:
    streams_audio = True

    def __init__(self, transport: StreamTransport, meta: TurnMeta, sink: TurnSink) -> None:
        self.transport = transport
        self.meta = meta
        self.sink = sink
        self._early_audio: list[list[bytes]] = []  # batches gathered while connecting
        self._queued: list[dict[str, Any]] = []
        self._ws: WSConnection | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._open = False  # start has been sent
        self._finished = False
        self._plan_seen = False
        self._done = False  # on_end or a failed on_plan was delivered
        self._closed = False  # by us: no more sending, no more callbacks
        self._task = transport.loop.create_task(self._run())

    # ---- TurnChannel -----------------------------------------------------------------

    def send_audio(self, packets: list[bytes]) -> None:
        if self._closed or self._finished:
            return
        if not self._open:
            self._early_audio.append(list(packets))
        else:
            self._send({"type": "audio", "packets_base64": _b64(packets)})

    def finish(self, times: dict[str, int]) -> None:
        if self._closed or self._finished:
            return
        self._finished = True
        message = {"type": "end", "times": times}
        if self._open:
            self._send(message)
        else:
            self._queued.append(message)

    def cancel(self) -> None:
        if self._closed:
            return
        if self._open and not self._plan_seen:
            self._send({"type": "cancel"})
        self._shutdown()

    def report(self, body: dict[str, Any], on_done: ResultCallback) -> None:
        report_via(self.transport.client, self.transport.runner, self.meta.request_id, body, on_done)

    # ---- connection ------------------------------------------------------------------

    async def _run(self) -> None:
        t = self.transport
        try:
            context = ssl.create_default_context() if t.tls else None
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(t.host, t.port, ssl=context,
                                        server_hostname=t.host if t.tls else None),
                t.timeout_s,
            )
            self._writer = writer
            self._ws = WSConnection(ConnectionType.CLIENT)
            writer.write(self._ws.send(Request(
                host=t.host_header, target=t.path,
                extra_headers=[(b"authorization", f"Bearer {t.token}".encode())],
            )))
            await self._handshake(reader)
            start = self.meta.request_fields()
            start["type"] = "start"
            start["audio"] = {"encoding": "opus", "sample_rate": USER_SAMPLE_RATE, "channels": 1}
            self._open = True
            self._send(start)
            for batch in self._early_audio:
                self._send({"type": "audio", "packets_base64": _b64(batch)})
            self._early_audio = []
            for message in self._queued:
                self._send(message)
            self._queued = []
            await self._receive(reader)
        except asyncio.CancelledError:
            pass
        except (OSError, asyncio.TimeoutError, LocalProtocolError, RemoteProtocolError, BrainError) as exc:
            detail = exc if isinstance(exc, BrainError) else f"{type(exc).__name__}: {exc}"
            self._lost(str(detail) or type(exc).__name__)
        finally:
            if self._writer is not None:
                self._writer.close()

    async def _handshake(self, reader: asyncio.StreamReader) -> None:
        assert self._ws is not None
        while True:
            data = await asyncio.wait_for(reader.read(READ_SIZE), self.transport.timeout_s)
            if not data:
                raise BrainError("stream closed during handshake")
            self._ws.receive_data(data)
            for event in self._ws.events():
                if isinstance(event, AcceptConnection):
                    return
                if isinstance(event, RejectConnection):
                    raise BrainError(f"stream rejected HTTP {event.status_code}")

    async def _receive(self, reader: asyncio.StreamReader) -> None:
        assert self._ws is not None
        parts: list[str] = []
        while not self._closed:
            # No limit while the HomePod may still be speaking or the plan is pending:
            # the bridge's own wait limit cancels the turn. Gaps in the reply audio are limited.
            timeout = self.transport.timeout_s if self._plan_seen else None
            data = await asyncio.wait_for(reader.read(READ_SIZE), timeout)
            if not data:
                self._lost("stream closed")
                return
            self._ws.receive_data(data)
            for event in self._ws.events():
                if isinstance(event, TextMessage):
                    parts.append(event.data)
                    if event.message_finished:
                        self._on_message("".join(parts))
                        parts = []
                elif isinstance(event, Ping):
                    self._write(self._ws.send(event.response()))
                elif isinstance(event, CloseConnection):
                    if self._ws.state is ConnectionState.REMOTE_CLOSING:
                        self._write(self._ws.send(event.response()))
                    self._lost(f"stream closed by service ({event.code})")
                    return
                if self._closed:
                    return

    def _on_message(self, text: str) -> None:
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            message = None
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "plan" and not self._plan_seen:
            self._plan_seen = True
            plan = {k: v for k, v in message.items() if k != "type"}
            self._deliver(lambda: self.sink.on_plan(plan))
        elif kind == "audio" and self._plan_seen and not self._done:
            packets = decode_packets(message.get("packets_base64"))
            if packets is None:
                self._lost("unreadable audio message")
            elif packets:
                listen = message.get("listen_after")
                listen_after = listen if isinstance(listen, bool) else None
                self._deliver(lambda: self.sink.on_audio(packets, listen_after))
        elif kind == "done" and self._plan_seen:
            self._done = True
            self._deliver(lambda: self.sink.on_end(True))
            self._shutdown()
        elif kind == "error":
            error = message.get("error") if isinstance(message.get("error"), dict) else {}
            self._lost(f"service error {error.get('code', '?')}: {str(error.get('message', ''))[:200]}")
        elif kind is None or (kind == "done" and not self._plan_seen):
            self._lost("unreadable message")

    def _lost(self, reason: str) -> None:
        """The connection ended or failed: no plan means Apple's reply stands; after a plan
        the reply audio is cut off where it is."""
        if self._closed:
            return
        logger.warning("bridge stream request=%s ended: %s", self.meta.request_id, reason)
        if not self._done:
            self._done = True
            if self._plan_seen:
                self._deliver(lambda: self.sink.on_end(False))
            else:
                self._deliver(lambda: self.sink.on_plan(BrainError(reason)))
        self._shutdown()

    def _deliver(self, fn: Callable[[], None]) -> None:
        if not self._closed:
            self.transport.guard(fn)

    def _send(self, message: dict[str, Any]) -> None:
        if self._ws is None or self._ws.state is not ConnectionState.OPEN:
            return
        self._write(self._ws.send(TextMessage(data=json.dumps(message, ensure_ascii=False))))

    def _write(self, data: bytes) -> None:
        if self._writer is not None and not self._writer.is_closing():
            self._writer.write(data)

    def _shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._ws is not None and self._ws.state is ConnectionState.OPEN:
            try:
                self._write(self._ws.send(CloseConnection(code=1000)))
            except LocalProtocolError:
                pass
        if self._writer is not None:
            self._writer.close()
        if self._task is not asyncio.current_task(self.transport.loop):
            self._task.cancel()
