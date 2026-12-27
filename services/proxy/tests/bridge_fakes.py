"""Shared test doubles for the bridge tests: a voice-service client, both transports'
fakes and a host with a manual clock."""

import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import ace_builders as ab  # noqa: E402
from homepod_proxy.brain_transport import TurnMeta, TurnSink, UtteranceTransport  # noqa: E402
from homepod_proxy.bridge import BridgeSession  # noqa: E402
from homepod_proxy.bridge_control import BridgeConfig, BridgeControl  # noqa: E402

SAMPLES = json.loads((ROOT / "tests" / "fixtures" / "brain_samples.json").read_text("utf-8"))
ACE = "REQ-1111"
EXEC = "exec-callbacks-1"
USER_PACKETS = [b"\x48" + bytes([i]) * 20 for i in range(6)]


class FakeClient:
    def __init__(self) -> None:
        self.process_calls: list[dict[str, Any]] = []
        self.report_calls: list[tuple[str, dict[str, Any]]] = []
        self.process_result: Any = None
        self.report_result: Any = None

    def process(self, body: dict[str, Any]) -> Any:
        self.process_calls.append(body)
        if isinstance(self.process_result, BaseException):
            raise self.process_result
        return self.process_result

    def report(self, request_id: str, body: dict[str, Any]) -> Any:
        self.report_calls.append((request_id, body))
        if isinstance(self.report_result, BaseException):
            raise self.report_result
        return self.report_result


class FakeStreamChannel:
    streams_audio = True

    def __init__(self, meta: TurnMeta, sink: TurnSink) -> None:
        self.meta = meta
        self.sink = sink
        self.batches: list[list[bytes]] = []
        self.finished: dict[str, int] | None = None
        self.finish_calls = 0
        self.canceled = False
        self.reports: list[dict[str, Any]] = []

    def send_audio(self, packets: list[bytes]) -> None:
        self.batches.append(list(packets))

    def finish(self, times: dict[str, int]) -> None:
        self.finish_calls += 1
        self.finished = times

    def cancel(self) -> None:
        self.canceled = True

    def report(self, body: dict[str, Any], on_done: Callable[[Any], None]) -> None:
        self.reports.append(body)
        on_done(None)


class FakeStreamTransport:
    def __init__(self) -> None:
        self.channels: list[FakeStreamChannel] = []

    def open_turn(self, meta: TurnMeta, sink: TurnSink) -> FakeStreamChannel:
        channel = FakeStreamChannel(meta, sink)
        self.channels.append(channel)
        return channel


class FakeHost:
    def __init__(self, stream: bool = False) -> None:
        self.client = FakeClient()
        self.stream = FakeStreamTransport() if stream else None
        self.deferred = False  # True: speech submissions wait in the queue until run_queued()
        self.now = 1_000_000
        self.timers: list[list[Any]] = []
        self.queued: list[tuple[Callable[[], Any], Callable[[Any], None]]] = []
        self.pending: list[tuple[Any, Callable[[Any], None]]] = []
        self.wakes = 0

    @property
    def transport(self) -> Any:
        return self.stream if self.stream is not None else UtteranceTransport(self.client, self)

    def now_ms(self) -> int:
        return self.now

    def call_later(self, delay_s: float, fn: Callable[[], None]) -> Callable[[], None]:
        timer = [self.now + int(delay_s * 1000), fn, True]
        self.timers.append(timer)

        def cancel() -> None:
            timer[2] = False

        return cancel

    def advance(self, ms: int) -> None:
        self.now += ms
        for timer in list(self.timers):
            if timer[2] and timer[0] <= self.now:
                timer[2] = False
                timer[1]()

    def run_brain(self, fn: Callable[[], Any], on_done: Callable[[Any], None], kind: str) -> None:
        if self.deferred and kind == "process":
            self.queued.append((fn, on_done))
            return
        self._run(fn, on_done)

    def run_queued(self) -> None:
        while self.queued:
            self._run(*self.queued.pop(0))

    def _run(self, fn: Callable[[], Any], on_done: Callable[[Any], None]) -> None:
        # The call goes out at once (as on a worker thread); its answer arrives on deliver().
        try:
            result = fn()
        except Exception as exc:
            result = exc
        self.pending.append((result, on_done))

    def deliver(self) -> None:
        while self.pending:
            result, on_done = self.pending.pop(0)
            on_done(result)

    def wake(self, session: Any) -> None:
        self.wakes += 1


def make(mode: str = "on", devices: tuple[str, ...] = (ab.SPEECH_ID,), hold_ms: int = 8000,
         test_hold_ms: int = 2000, stream: bool = False):
    host = FakeHost(stream=stream)
    control = BridgeControl(
        BridgeConfig(mode=mode, devices=frozenset(devices), hold_ms=hold_ms,
                     test_hold_ms=test_hold_ms, brain_configured=True)
    )
    return host, control, BridgeSession(host, control, "flow-1")


def speak(session: BridgeSession, ace: str = ACE, finish: bool = True, load: bool = True,
          origin: str = "VoiceTrigger") -> None:
    if load:
        session.on_request_frame(ab.load_assistant())
    session.on_request_frame(ab.start_speech(ace, origin=origin))
    session.on_request_frame(ab.update_audio(ace))
    session.on_request_frame(ab.speech(ace, USER_PACKETS[:2], 2))
    session.on_request_frame(ab.speech(ace, USER_PACKETS[2:6], 6))
    if finish:
        session.on_request_frame(ab.finish_speech(ace))


def feed(session: BridgeSession, frames: list) -> list:
    for frame in frames:
        session.on_response_frame(frame)
    return session.drain()


def plan(name: str) -> dict[str, Any]:
    return json.loads(json.dumps(SAMPLES[name]))


def all_object_classes(frames: list) -> list[str]:
    out = []
    for frame in frames:
        obj = ab.decode(frame) or {}
        out.append(obj.get("$class"))
        out += [o.get("$class") for o in obj.get("objects", []) if isinstance(o, dict)]
    return out
