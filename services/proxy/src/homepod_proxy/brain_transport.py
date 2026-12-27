"""How speech goes up to the voice service and the reply comes back, per turn.

The bridge feeds a TurnChannel as the HomePod speaks (send_audio), tells it when the
HomePod has finished (finish) or when the turn is abandoned (cancel), and sends
follow-up reports. Results come back to a TurnSink on the proxy's event loop.

Two forms implement it: UtteranceTransport (here) buffers the packets and makes one
POST /v1/process at finish, its plan carrying the whole reply audio; StreamTransport
(brain_stream.py) sends each batch at once over one WebSocket per turn, and the reply
audio follows its plan in batches. Either way the speech is submitted at most once.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from .brain_client import BrainClient, BrainError, opus_audio_field

ResultCallback = Callable[[Any], None]
USER_SAMPLE_RATE = 16000


@dataclass(frozen=True)
class TurnMeta:
    request_id: str
    session_id: str
    language: str
    reply_mode: str | None  # "passthrough" in test modes: the service records, never acts
    follow_up: bool = False  # the HomePod listens on after the last reply (origin ServerGenerated)
    device: str = ""  # the HomePod's id (speechId, else assistantId), the same on every turn

    def request_fields(self) -> dict[str, Any]:
        """The fields both forms send with the speech."""
        body: dict[str, Any] = {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "language": self.language,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        }
        if self.reply_mode:
            body["reply_mode"] = self.reply_mode
        if self.follow_up:
            body["follow_up"] = True
        if self.device:
            body["context"] = {"device": self.device}
        return body


class TurnSink(Protocol):
    def on_plan(self, result: Any) -> None:
        """The plan (a JSON object) or the BrainError that means there will be none."""

    def on_audio(self, packets: list[bytes], listen_after: bool | None = None) -> None:
        """Streamed form only: the next reply packets, in order; listen_after when the
        message carries it."""

    def on_end(self, complete: bool) -> None:
        """Streamed form only: the reply audio ended, completely or cut off."""


class Runner(Protocol):
    def run_brain(self, fn: Callable[[], Any], on_done: ResultCallback, kind: str) -> None: ...


class TurnChannel(Protocol):
    streams_audio: bool  # the plan's audio arrives through on_audio/on_end

    def send_audio(self, packets: list[bytes]) -> None: ...

    def finish(self, times: dict[str, int]) -> None:
        """The HomePod finished speaking: the service may act from here on. At most once."""

    def cancel(self) -> None:
        """Before a plan: the service must drop the request (if it has not gone out yet,
        it never does). After a plan: just stop receiving."""

    def report(self, body: dict[str, Any], on_done: ResultCallback) -> None: ...


class BrainTransport(Protocol):
    def open_turn(self, meta: TurnMeta, sink: TurnSink) -> TurnChannel: ...


class UtteranceTransport:
    def __init__(self, client: BrainClient, runner: Runner) -> None:
        self.client = client
        self.runner = runner

    def open_turn(self, meta: TurnMeta, sink: TurnSink) -> "UtteranceChannel":
        return UtteranceChannel(self.client, self.runner, meta, sink)


def report_via(client: BrainClient, runner: Runner, request_id: str, body: dict[str, Any],
               on_done: ResultCallback) -> None:
    runner.run_brain(lambda: client.report(request_id, body), on_done, "report")


class UtteranceChannel:
    streams_audio = False

    def __init__(self, client: BrainClient, runner: Runner, meta: TurnMeta, sink: TurnSink) -> None:
        self.client = client
        self.runner = runner
        self.meta = meta
        self.sink = sink
        self.packets: list[bytes] = []
        self.sent = False
        self.abandoned = threading.Event()

    def send_audio(self, packets: list[bytes]) -> None:
        if not self.sent:
            self.packets.extend(packets)

    def finish(self, times: dict[str, int]) -> None:
        if self.sent or self.abandoned.is_set():
            return
        self.sent = True
        body = self.meta.request_fields()
        body["audio"] = opus_audio_field(self.packets, USER_SAMPLE_RATE)
        body["times"] = times
        client, abandoned = self.client, self.abandoned

        def send() -> Any:
            # Queued behind other calls: by now Apple's reply may already have gone out.
            if abandoned.is_set():
                raise BrainError("not sent: the turn was abandoned")
            return client.process(body)

        self.runner.run_brain(send, self.sink.on_plan, "process")

    def cancel(self) -> None:
        self.abandoned.set()
        self.packets = []

    def report(self, body: dict[str, Any], on_done: ResultCallback) -> None:
        report_via(self.client, self.runner, self.meta.request_id, body, on_done)
