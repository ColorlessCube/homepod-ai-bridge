"""Runs bridge sessions inside mitmproxy: worker threads, timers and stream rewriting.

mitmproxy only calls a response stream function when Apple sends bytes. To release
held frames the moment a plan arrives, a wake is injected into the flow's HTTP stream
(stream_control.py); if that is unavailable, held frames go out with Apple's next bytes
(keep-alive replies arrive about once a second). When the bridge cannot go on with a
connection (unreadable stream, internal error), it aborts it: both sides close and the
HomePod reconnects at once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

from .ace import AceFormatError, AceStreamDecoder, AceStreamEncoder
from .brain_client import BrainClient
from .brain_stream import StreamTransport
from .brain_transport import BrainTransport, UtteranceTransport
from .bridge import BridgeSession
from .bridge_control import BridgeConfig, BridgeControl
from .config import Settings
from .stream_control import WAKE, StreamControl
from .stream_control import install as install_stream_control

logger = logging.getLogger(__name__)

# Apple's first bytes can come before the request's LoadAssistant is handled (device test
# 2026-12-24 18:30:15: response at .384, LoadAssistant at .415). They wait for it this long
# at most, then go out unchanged.
DEVICE_WAIT_S = 1.0
DEVICE_WAIT_BYTES = 64 * 1024


class FlowBridge:
    """Owns one ACE flow's bridge session and the re-encoding of its response stream."""

    def __init__(self, host: "BridgeHost", flow: Any, session_id: str) -> None:
        self.host = host
        self.flow = flow
        self.session = BridgeSession(host, host.control, session_id)
        self._request_decoder = AceStreamDecoder()
        self._response_decoder = AceStreamDecoder()
        self._encoder = AceStreamEncoder()
        self.state = "pending"  # pending -> rewrite | raw; rewrite -> aborted
        self.response_open = False
        self._unsent: bytearray | None = bytearray()  # Apple's bytes until our first output
        self._early = bytearray()  # Apple's bytes that came before the device was known
        self._early_timer: Callable[[], None] | None = None
        self._gave_up = False

    def request_chunk(self, chunk: bytes) -> None:
        if self.state == "raw" or not chunk:
            return
        try:
            frames = self._request_decoder.feed(chunk)
            for frame in frames:
                self.session.on_request_frame(frame)
            if self.state == "pending" and self._early and self.session.device_seen:
                self.host.wake(self.session)
        except AceFormatError as exc:
            logger.warning("bridge request stream unreadable: %s", exc)
            self._detach_or_abort(exc)
        except Exception as exc:
            logger.exception("bridge request handling failed")
            self._detach_or_abort(exc)

    def response_chunk(self, chunk: bytes) -> bytes:
        if self.state == "pending":
            if chunk and not self.session.device_seen and not self._gave_up:
                # Not known yet which device this is: keep Apple's bytes until LoadAssistant.
                if chunk is WAKE:
                    return b""
                self._early.extend(chunk)
                self.response_open = True
                if len(self._early) <= DEVICE_WAIT_BYTES:
                    if self._early_timer is None:
                        self._early_timer = self.host.call_later(DEVICE_WAIT_S, self._give_up)
                    return b""
                self._gave_up = True
                chunk = WAKE  # already kept: hand everything over below
            if self._early_timer is not None:
                self._early_timer()
                self._early_timer = None
            early, self._early = bytes(self._early), bytearray()
            # The stream is re-encoded only if this connection is bridged from its first byte.
            if self.session.device_matched and self.host.control.config().effective_mode != "off":
                self.state = "rewrite"
                self.response_open = True
                logger.info("bridge active session=%s device=%s",
                            self.session.session_id[:8], self.session.device_label)
            else:
                self.detach()
            if early:
                out = self._rewrite(early) if self.state == "rewrite" else early
                return out + self.response_chunk(chunk) if chunk is not WAKE else out
        if self.state == "raw":
            early, self._early = bytes(self._early), bytearray()
            return early + (b"" if chunk is WAKE else chunk)
        return self._rewrite(chunk)

    def _give_up(self) -> None:
        self._early_timer = None
        if self.state == "pending":
            logger.info("bridge session=%s: no LoadAssistant in time, passing through",
                        self.session.session_id[:8])
            self._gave_up = True
            self.host.wake(self.session)

    def _rewrite(self, chunk: bytes) -> bytes:
        if self.state == "aborted":
            return b""
        if chunk is WAKE:
            return self._encode(self.session.drain())
        if not chunk:
            # Apple's response ended: no wake may reach this stream any more.
            self.response_open = False
            try:
                self.session.close()
            except Exception as exc:
                self.session.fail(exc)
            out = self._encode(self.session.drain())
            self.close()
            return out
        if self._unsent is not None:
            self._unsent.extend(chunk)
        try:
            frames = self._response_decoder.feed(chunk)
        except AceFormatError as exc:
            if self._unsent is not None:
                # Not ACE after all and nothing of ours went out yet: hand over Apple's bytes.
                logger.warning("bridge response is not ACE, passing through: %s", exc)
                unsent, self._unsent = bytes(self._unsent), None
                self.detach()
                return unsent
            logger.error("bridge response stream unreadable: %s", exc)
            self._abort(exc)
            return b""
        for frame in frames:
            try:
                self.session.on_response_frame(frame)
            except Exception as exc:
                logger.exception("bridge response handling failed")
                self._abort(exc)
                return b""
        return self._encode(self.session.drain())

    def detach(self) -> None:
        """Not bridged (any more): pass bytes unchanged, end any turn without output."""
        if self.state == "pending" and self._early:
            self.host.wake(self.session)  # the next call hands the kept bytes over
        self.state = "raw"
        try:
            self.session.close()
        except Exception:
            logger.exception("bridge close failed")
        self.session.drain()
        self.close()

    def close(self) -> None:
        self.response_open = False
        self.host.forget(self)

    def _encode(self, frames: list[Any]) -> bytes:
        out = self._encoder.encode(frames)
        if out:
            self._unsent = None
        return out

    def _detach_or_abort(self, exc: BaseException) -> None:
        if self.state == "pending":
            self.detach()
        else:
            self._abort(exc)

    def _abort(self, exc: BaseException) -> None:
        """Close both sides; nothing more of this connection reaches the HomePod. Turns
        already discarded stay discarded (fail), in case the close cannot be delivered."""
        if self.state == "aborted":
            return
        self.session.fail(exc)
        self.session.drain()
        self.state = "aborted"
        self.response_open = False
        logger.warning("bridge closing connection session=%s so the HomePod reconnects",
                       self.session.session_id[:8])
        self.host.abort(self)


class BridgeHost:
    def __init__(self, control: BridgeControl, settings: Settings) -> None:
        self.control = control
        self.settings = settings
        self.client: BrainClient | None = None
        if settings.brain_url and settings.brain_token:
            self.client = BrainClient(
                settings.brain_url, settings.brain_token, max(settings.brain_hold_ms, 1000) / 1000
            )
        # Speech submissions never wait behind reports (a queued one may already be too late).
        self._executors = {
            "process": ThreadPoolExecutor(max_workers=8, thread_name_prefix="brain-process"),
            "report": ThreadPoolExecutor(max_workers=4, thread_name_prefix="brain-report"),
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        self._transports: dict[str, BrainTransport] = {}
        self._flows: dict[int, FlowBridge] = {}
        self.stream: StreamControl | None = None
        control.add_listener(self._on_config_change)

    # ---- lifecycle -------------------------------------------------------------------

    def running(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self.client is not None:
            self._transports["utterance"] = UtteranceTransport(self.client, self)
            self._transports["stream"] = StreamTransport(
                self.settings.brain_url, self.settings.brain_token, self.client.timeout_s,
                self.client, self, self._loop, self._guard,
            )
        try:
            self.stream = install_stream_control()
        except Exception as exc:
            logger.warning("bridge stream control unavailable, using next Apple bytes: %r", exc)
            self.stream = None
        config = self.control.config()
        logger.info(
            "bridge mode=%s effective=%s transport=%s devices=%d hold_ms=%d test_hold_ms=%d service=%s",
            config.mode, config.effective_mode, config.transport, len(config.devices),
            config.hold_ms, config.test_hold_ms, "configured" if self.client else "not configured",
        )

    def open(self, flow: Any) -> FlowBridge | None:
        if self.control.config().effective_mode == "off":
            return None
        bridge = FlowBridge(self, flow, str(flow.id))
        self._flows[id(bridge)] = bridge
        return bridge

    def forget(self, bridge: FlowBridge) -> None:
        self._flows.pop(id(bridge), None)

    # ---- BridgeHost protocol used by BridgeSession -----------------------------------

    @property
    def transport(self) -> BrainTransport | None:
        return self._transports.get(self.control.config().transport)

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    def call_later(self, delay_s: float, fn: Callable[[], None]) -> Callable[[], None]:
        assert self._loop is not None
        handle = self._loop.call_later(delay_s, self._guard, fn)
        return handle.cancel

    def run_brain(self, fn: Callable[[], Any], on_done: Callable[[Any], None], kind: str) -> None:
        loop = self._loop
        assert loop is not None

        def finished(future: Future) -> None:
            exc = future.exception()
            result = exc if exc is not None else future.result()
            loop.call_soon_threadsafe(self._guard, lambda: on_done(result))

        self._executors[kind].submit(fn).add_done_callback(finished)

    def wake(self, session: BridgeSession) -> None:
        bridge = next((b for b in self._flows.values() if b.session is session), None)
        if bridge is None or not bridge.response_open or self.stream is None:
            return
        self.stream.wake(bridge.flow)

    def abort(self, bridge: FlowBridge) -> None:
        self.forget(bridge)
        if self.stream is not None:
            self.stream.abort(bridge.flow)

    # ---- internals -------------------------------------------------------------------

    def _guard(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            logger.exception("bridge callback failed")

    def _on_config_change(self, config: BridgeConfig) -> None:
        logger.info("bridge config changed mode=%s effective=%s transport=%s devices=%d",
                    config.mode, config.effective_mode, config.transport, len(config.devices))
        # Only switching off touches a turn in progress; other changes (mode hold/on,
        # wait limits, transport) apply from the next turn.
        if config.effective_mode == "off" and self._loop is not None:
            self._loop.call_soon_threadsafe(self._release_all, config.effective_mode)

    def _release_all(self, mode: str) -> None:
        for bridge in list(self._flows.values()):
            try:
                bridge.session.release_all(f"switched to {mode}")
            except Exception as exc:
                bridge.session.fail(exc)
