"""Per-connection bridge between one HomePod ACE session and the voice service.

Request frames are only observed: the speech goes to the service as it arrives, and the
HomePod's FinishSpeech marks the end. Response frames of a bridged turn are held from
Apple's first result frame until the service's plan arrives (or the wait limit passes),
then released in their original order as-is (use), with only the TTS audio swapped
(replace_voice), or replaced by our own spoken turn with every Apple result frame
dropped, device actions included (discard). Reply audio may arrive in batches; each
batch goes to the HomePod as it comes, as Apple's own long answers do.

All methods run on the proxy's event loop thread; the host delivers service results
and timers back onto that thread.
"""

from __future__ import annotations

import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .ace import AceFormatError, Frame, decode_plist_frame, parse_speech_packets
from .ace_reply import (
    STREAMING_BUFFER_S,
    SiriObservation,
    StreamTemplate,
    new_ace_id,
    own_reply_head,
    plist_to_frame,
    result_callback_ids,
    tts_begin_frame,
    tts_chunk_frames,
    tts_end_frame,
)
from .brain_client import BrainError, ReplyPlan, opus_audio_field, parse_plan
from .brain_transport import BrainTransport, TurnChannel, TurnMeta
from .bridge_control import BridgeControl, mask_id
from .homekit import handling_status_frame, home_control_frames, missing_templates

logger = logging.getLogger(__name__)

EXPECTED_CODEC = "OPUS_Mono_16000Hz"
MAX_SPEECH_PACKETS = 3000  # 60 s of 20 ms packets
# Endpointing signals keep flowing while results are held, so the HomePod stops listening.
EARLY_PASS = {"ServerEndpointFeatures", "ClientSetupInfo", "SpeechServerEndpointIdentified"}
KEEP_ON_DISCARD = EARLY_PASS | {"ResultCandidate", "VoiceIdentificationSignal"}
# Result classes dropped on discard even without a refId to this turn.
RESULT_CLASSES = {
    "AddResultObjects",
    "ExecuteCallbacks",
    "PreSynthesizeTTS",
    "ShowRequestHandlingStatus",
    "SiriKitPluginSignal",
    "AceDomainSignal",
    "SpeechSynthesisStreamingBegin",
    "SpeechSynthesisStreamingChunk",
    "SpeechSynthesisStreamingEnd",
}
SPEECH_DONE = {"FinishSpeech", "SpeechEndpointIdentified"}
# Reply audio up to this long starts with no playback buffer (Apple's short, all-at-once
# answers carry 0.0); a streamed reply with no text and no stated length waits this long
# for done, since the service's 0.35 s tones come that way.
SHORT_AUDIO_PACKETS = 50
DONE_WAIT_S = 0.1
TTS_STREAM = {"SpeechSynthesisStreamingChunk", "SpeechSynthesisStreamingEnd"}
REMEMBERED_TURNS = 16


class BridgeHost(Protocol):
    @property
    def transport(self) -> BrainTransport | None: ...

    def now_ms(self) -> int: ...

    def call_later(self, delay_s: float, fn: Callable[[], None]) -> Callable[[], None]: ...

    def wake(self, session: "BridgeSession") -> None: ...


@dataclass
class OutStream:
    """Our voice on its way to the HomePod: our own turn (discard) or Apple's stream with
    our audio (replace_voice)."""

    kind: str  # own | replace
    stream_id: str
    callback_id: str = ""  # own: the ExecuteCallbacks id Apple's ResultCandidate names
    started: bool = False  # its first frame went out
    sent: int = 0  # packets sent
    chunks: int = 0
    ended: bool = False


@dataclass
class Turn:
    ace_id: str
    turn_id: str | None
    mode: str
    follow_up: bool = False  # the HomePod listens on after the last reply (origin ServerGenerated)
    # Our view's listenAfterSpeaking from an audio message before the view went out; else the plan's.
    listen_after: bool | None = None
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    codec_ok: bool | None = None
    channel: TurnChannel | None = None
    packet_count: int = 0
    times: dict[str, int] = field(default_factory=dict)
    finished: bool = False  # the service was told the speech is complete (may act)
    plan: ReplyPlan | None = None
    plan_done: bool = False
    decision: str | None = None
    held: list[tuple[Frame, dict[str, Any] | None]] = field(default_factory=list)
    hold_started_ms: int | None = None
    cancel_timer: Callable[[], None] | None = None
    canceled: bool = False
    dropped: list[str] = field(default_factory=list)
    # Reply audio: None = none coming (yet), open = arriving, done = complete, broken = cut off.
    audio: list[bytes] = field(default_factory=list)
    audio_state: str | None = None
    audio_skip: int = 0
    done_wait: str | None = None  # None | waiting | over: see DONE_WAIT_S
    home_status: Frame | None = None  # homepod_control: goes out in place of Apple's status
    out: OutStream | None = None
    voice_state: str | None = None  # replace_voice: waiting | streaming | replaced | apple
    voice_held: list[tuple[Frame, dict[str, Any] | None]] = field(default_factory=list)
    apple_streams: set[str] = field(default_factory=set)
    early_results: list[dict[str, Any]] = field(default_factory=list)  # follow-up: passed before the plan  # replace_voice: Apple's streams we replace
    final_report_sent: bool = False
    siri: SiriObservation = field(default_factory=SiriObservation)

    @property
    def label(self) -> str:
        return self.ace_id[:8]


class _Sink:
    def __init__(self, session: "BridgeSession", turn: Turn) -> None:
        self.session, self.turn = session, turn

    def on_plan(self, result: Any) -> None:
        self.session._on_plan(self.turn, result)

    def on_audio(self, packets: list[bytes], listen_after: bool | None = None) -> None:
        self.session._on_audio(self.turn, packets, listen_after)

    def on_end(self, complete: bool) -> None:
        self.session._on_audio_end(self.turn, complete)


class BridgeSession:
    def __init__(self, host: BridgeHost, control: BridgeControl, session_id: str) -> None:
        self.host = host
        self.control = control
        self.session_id = session_id
        self.device_ids: tuple[Any, Any] = (None, None)
        self.device_seen = False  # LoadAssistant handled
        self.device_matched = False
        self.device_label = "-"
        self.language = "zh-CN"
        self.turn: Turn | None = None
        self.template = StreamTemplate()
        self.failed = False
        self._out: list[Frame] = []
        self._seen_turns: deque[str] = deque(maxlen=REMEMBERED_TURNS)
        self._discarded: deque[str] = deque(maxlen=REMEMBERED_TURNS)

    # ---- request side (observe only) -------------------------------------------------

    def on_request_frame(self, frame: Frame) -> None:
        turn = self.turn
        if frame.type == 7:
            if turn is not None and not self.failed:
                self._on_speech(turn, frame)
            return
        obj = _plist(frame)
        if obj is None:
            return
        cls = obj.get("$class")
        if cls == "LoadAssistant":
            self.device_seen = True
            self.device_ids = (obj.get("speechId"), obj.get("assistantId"))
            self.device_matched = self.control.config().device_matches(*self.device_ids)
            self.device_label = mask_id(str(obj.get("speechId") or obj.get("assistantId") or ""))
            if isinstance(obj.get("language"), str) and obj["language"]:
                self.language = obj["language"]
        elif cls == "StartSpeechRequest":
            ace_id = obj.get("aceId")
            if not isinstance(ace_id, str) or ace_id in self._seen_turns:
                return  # each turn is handled once
            self._seen_turns.append(ace_id)
            self._end_turn()
            config = self.control.config()
            mode = config.effective_mode
            if self.failed or mode == "off" or not config.device_matches(*self.device_ids):
                return
            turn_id = obj.get("turnId")
            self.turn = Turn(ace_id, turn_id if isinstance(turn_id, str) else None, mode,
                             follow_up=obj.get("origin") == "ServerGenerated")
            self.turn.times["speech_start"] = self.host.now_ms()
        elif turn is not None and obj.get("refId") == turn.ace_id and not self.failed:
            if cls == "UpdateAudioInfo":
                turn.codec_ok = obj.get("codec") == EXPECTED_CODEC
            elif cls in SPEECH_DONE:
                turn.times.setdefault("speech_end", self.host.now_ms())
                self._finish_speech(turn)
            elif cls == "CancelRequest":
                turn.canceled = True
                self._close_channel(turn)
                if turn.decision is None:
                    self._decide(turn, None, "canceled")

    def _on_speech(self, turn: Turn, frame: Frame) -> None:
        if turn.finished or turn.canceled or turn.decision is not None or frame.payload is None:
            return
        try:
            ref_id, packets = parse_speech_packets(frame.payload)
        except AceFormatError as exc:
            logger.warning("bridge speech frame unreadable turn=%s: %s", turn.label, exc)
            turn.codec_ok = False
            self._close_channel(turn)
            return
        if ref_id != turn.ace_id or not turn.codec_ok or not packets:
            return
        if turn.packet_count + len(packets) > MAX_SPEECH_PACKETS:
            return
        if turn.channel is None:
            turn.channel = self._open_channel(turn)
            if turn.channel is None:
                return
        turn.channel.send_audio(packets)
        turn.packet_count += len(packets)
        turn.times["apple_sent"] = self.host.now_ms()

    def _open_channel(self, turn: Turn) -> TurnChannel | None:
        transport = self.host.transport
        if transport is None:
            return None
        meta = TurnMeta(
            request_id=turn.request_id,
            session_id=self.session_id,
            language=self.language,
            reply_mode=None if turn.mode == "on" else "passthrough",
            follow_up=turn.follow_up,
            device=str(self.device_ids[0] or self.device_ids[1] or ""),
        )
        return transport.open_turn(meta, _Sink(self, turn))

    def _finish_speech(self, turn: Turn) -> None:
        if turn.channel is None or turn.finished or turn.canceled:
            return
        if turn.decision is not None:
            # Apple's reply already went out without a plan: if the service acted now,
            # both sides would act.
            self._close_channel(turn)
            return
        turn.finished = True
        times = {k: turn.times[k] for k in ("speech_start", "speech_end", "apple_sent") if k in turn.times}
        logger.info(
            "bridge speech complete request=%s turn=%s device=%s packets=%d mode=%s",
            turn.request_id, turn.label, self.device_label, turn.packet_count, turn.mode,
        )
        turn.channel.finish(times)

    def _close_channel(self, turn: Turn) -> None:
        if turn.channel is not None:
            turn.channel.cancel()

    # ---- response side ---------------------------------------------------------------

    def on_response_frame(self, frame: Frame) -> None:
        obj = _plist(frame) if frame.type == 2 else None
        turn = self.turn
        if obj is not None and self._late_discarded(obj, turn):
            return
        if turn is None or obj is None or self.failed:
            self._out.append(frame)
            return
        cls = obj.get("$class")
        bound = obj.get("refId") == turn.ace_id or obj.get("streamingRefId") == turn.ace_id
        if bound or cls == "ShowRequestHandlingStatus":
            turn.siri.observe(obj)
            if cls == "ResultCandidate":
                turn.times.setdefault("apple_replied", self.host.now_ms())
        if cls == "SpeechSynthesisStreamingBegin":
            self.template = StreamTemplate.from_begin(obj)
        if cls == "AbortSpeechRequest" and bound:
            self._on_apple_abort(turn)

        if turn.decision is not None:
            self._emit_decided(turn, frame, obj)
        elif cls == "ResultCandidate" and bound and turn.follow_up:
            # A follow-up's result goes out at once, as in Apple's own: in every capture it
            # reached the HomePod at most 0.32 s after its end of speech and was selected;
            # held 0.44 s (2026-12-24 04:30:40) it was never selected. It goes out unchanged
            # whatever the plan says; a discard answers it once decided.
            turn.early_results.append(obj)
            self._out.append(frame)
        elif turn.hold_started_ms is not None:
            if cls in EARLY_PASS:
                self._out.append(frame)
            else:
                turn.held.append((frame, obj))
        elif bound and cls not in EARLY_PASS:
            self._start_hold(turn, frame, obj)
        else:
            self._out.append(frame)

    def drain(self) -> list[Frame]:
        frames, self._out = self._out, []
        return frames

    def close(self) -> None:
        self._end_turn()

    def release_all(self, reason: str) -> None:
        """Switched off: stop changing this turn wherever that is still possible. A
        discard stays: the service may already have acted."""
        turn = self.turn
        if turn is None:
            return
        if turn.decision is None:
            self._decide(turn, None, reason)
        elif turn.decision == "replace_voice":
            if turn.voice_state is None:
                turn.decision = "use"
            elif turn.voice_state == "waiting":
                self._voice_fallback(turn)
            elif turn.voice_state == "streaming":
                self._on_audio_end(turn, False)
        self.host.wake(self)

    def fail(self, exc: BaseException) -> None:
        """Internal error: pass everything through unchanged from here on, except frames
        of turns already discarded (the service may have acted on them)."""
        logger.error("bridge failed session=%s, passing through: %r", self.session_id[:8], exc)
        self.failed = True
        turn = self.turn
        if turn is None:
            return
        if turn.cancel_timer:
            turn.cancel_timer()
            turn.cancel_timer = None
        if turn.decision is None:
            self._close_channel(turn)
        out = turn.out
        ours = out is not None and out.started
        if out is not None and out.started and not out.ended:
            out.ended = True
            self._out.append(tts_end_frame(turn.ace_id, out.stream_id, out.chunks))
        for frame, obj in turn.held + turn.voice_held:
            apple_voice = ours and obj is not None and self._is_apple_voice(turn, obj)
            if not apple_voice and not (obj and self._late_discarded(obj, None)):
                self._out.append(frame)
        turn.held, turn.voice_held = [], []

    def _on_apple_abort(self, turn: Turn) -> None:
        """Apple heard nobody (a follow-up nobody answered): its AbortSpeechRequest and
        RequestCompleted end the turn on the HomePod, and nothing of ours goes out."""
        self._close_channel(turn)
        if turn.decision is None:
            self._decide(turn, None, "apple aborted")
        elif turn.decision == "discard" and turn.out is None:
            logger.warning("bridge apple aborted request=%s after a discard plan: Apple's end passes, "
                           "no reply of ours", turn.request_id)
            turn.decision = "use"

    # ---- plan and decision -----------------------------------------------------------

    def _late_discarded(self, obj: dict[str, Any], turn: Turn | None) -> bool:
        """A result frame of an earlier (or failed) discarded turn: never let it through."""
        if obj.get("$class") in KEEP_ON_DISCARD:
            return False
        for key in ("refId", "streamingRefId"):
            ref = obj.get(key)
            if ref in self._discarded and (turn is None or ref != turn.ace_id or self.failed):
                return True
        return False

    def _start_hold(self, turn: Turn, frame: Frame, obj: dict[str, Any]) -> None:
        if turn.canceled or (turn.mode == "on" and turn.channel is None):
            self._decide(turn, None, "nothing sent")
            self._emit_decided(turn, frame, obj)
            return
        turn.hold_started_ms = self.host.now_ms()
        turn.held.append((frame, obj))
        config = self.control.config()
        wait_ms = config.hold_ms if turn.mode == "on" else config.test_hold_ms
        turn.cancel_timer = self.host.call_later(wait_ms / 1000, lambda: self._on_deadline(turn))

    def _on_plan(self, turn: Turn, result: Any) -> None:
        plan: ReplyPlan | None = None
        streamed = turn.channel is not None and turn.channel.streams_audio
        if isinstance(result, BaseException):
            logger.warning("bridge plan failed request=%s: %s", turn.request_id, result)
        else:
            try:
                plan = parse_plan(result, streamed=streamed)
            except BrainError as exc:
                logger.warning("bridge plan rejected request=%s: %s", turn.request_id, exc)
        turn.plan_done = True
        turn.times["plan_received"] = self.host.now_ms()
        if turn.decision is not None or turn is not self.turn or self.failed:
            if plan is not None and plan.apple_reply == "discard" and turn.decision != "discard":
                logger.warning(
                    "bridge plan arrived after Apple's reply was released request=%s: service "
                    "asked to discard, both sides may have acted", turn.request_id,
                )
            return
        if turn.mode != "on":
            return  # test modes record only
        # Decided at once, held frames or not: a discard can no longer be undone by a
        # cancel, the next turn or switching off.
        self._decide(turn, plan, "plan" if plan else "plan failed")

    def _on_deadline(self, turn: Turn) -> None:
        turn.cancel_timer = None
        if turn is self.turn and turn.decision is None:
            self._decide(turn, None, "hold elapsed" if turn.mode == "hold" else "timeout")

    def _decide(self, turn: Turn, plan: ReplyPlan | None, reason: str) -> None:
        if turn.cancel_timer:
            turn.cancel_timer()
            turn.cancel_timer = None
        use_plan = plan is not None and turn.mode == "on"
        if plan is not None and use_plan and plan.mode == "homepod_control":
            problem = _homekit_problem(plan)
            if problem:
                # Checked before anything is dropped: Apple's reply (and its action) goes out.
                logger.warning("bridge homepod_control not possible request=%s: %s; Apple's reply passes",
                               turn.request_id, problem)
                plan, use_plan, reason = None, False, "homekit not possible"
        turn.decision = plan.apple_reply if plan is not None and use_plan else "use"
        if plan is not None and use_plan:
            turn.plan = plan
            if plan.streamed:
                turn.audio_state, turn.audio_skip = "open", plan.skip_packets
            elif plan.packets:
                turn.audio, turn.audio_state = list(plan.packets), "done"
        elif turn.mode == "on" and not turn.plan_done:
            self._close_channel(turn)  # no plan: the service must not act any more
        if turn.decision == "discard":
            self._discarded.append(turn.ace_id)
        held, turn.held = turn.held, []
        waited = self.host.now_ms() - turn.hold_started_ms if turn.hold_started_ms else 0
        logger.info(
            "bridge decision request=%s turn=%s decision=%s mode=%s reason=%s held=%d waited_ms=%d",
            turn.request_id, turn.label, turn.decision, plan.mode if plan else "-",
            reason, len(held), waited,
        )
        for frame, obj in held:
            self._emit_decided(turn, frame, obj)
        if turn.decision == "discard":
            for result in turn.early_results:
                self._start_own_reply(turn, result)
        if held:
            self.host.wake(self)

    def _listen_after_apple(self, turn: Turn, frame: Frame, obj: dict[str, Any] | None) -> Frame:
        """Apple's answer views with listenAfterSpeaking set, as the plan asks; Apple's own
        setting stays when the plan does not ask."""
        if obj is None or obj.get("$class") != "AddResultObjects" or obj.get("refId") != turn.ace_id:
            return frame
        changed = False
        for item in obj.get("objects", []):
            if not isinstance(item, dict) or item.get("$class") != "AddViews" or item.get("dialogPhase") == "Error":
                continue
            for view in item.get("views", []):
                if isinstance(view, dict) and view.get("$class") == "AssistantUtteranceView" \
                        and not view.get("listenAfterSpeaking"):
                    view["listenAfterSpeaking"] = True
                    changed = True
        return plist_to_frame(obj) if changed else frame

    def _drop_on_discard(self, turn: Turn, obj: dict[str, Any] | None) -> bool:
        if obj is None:
            return False
        cls = obj.get("$class")
        if cls in KEEP_ON_DISCARD:
            return False
        bound = obj.get("refId") == turn.ace_id or obj.get("streamingRefId") == turn.ace_id
        return bound or cls in RESULT_CLASSES

    def _emit_decided(self, turn: Turn, frame: Frame, obj: dict[str, Any] | None) -> None:
        decision = turn.decision
        if decision in ("use", "replace_voice") and turn.plan is not None and turn.plan.listen_after:
            frame = self._listen_after_apple(turn, frame, obj)
        if obj is not None and obj.get("$class") == "ShowRequestHandlingStatus":
            self._send_final_report(turn)  # Apple's last frame of a turn in every capture
        if decision == "discard":
            if turn.home_status is not None and obj is not None and obj.get("$class") == "ShowRequestHandlingStatus":
                self._out.append(turn.home_status)
                turn.home_status = None
            if self._drop_on_discard(turn, obj):
                turn.dropped.append(str(obj.get("$class")) if obj else "?")
                return
            self._out.append(frame)
            if obj is not None and obj.get("$class") == "ResultCandidate" and obj.get("refId") == turn.ace_id:
                self._start_own_reply(turn, obj)
        elif decision == "replace_voice":
            self._emit_replace(turn, frame, obj)
        else:
            self._out.append(frame)

    # ---- reply audio -----------------------------------------------------------------

    def _on_audio(self, turn: Turn, packets: list[bytes], listen_after: bool | None = None) -> None:
        if turn.audio_state != "open":
            return
        if listen_after is not None and not (turn.out is not None and turn.out.started):
            turn.listen_after = listen_after  # our view has not gone out yet
        if turn.audio_skip:
            dropped = min(turn.audio_skip, len(packets))
            turn.audio_skip -= dropped
            packets = packets[dropped:]
        turn.audio.extend(packets)
        self._pump(turn)

    def _on_audio_end(self, turn: Turn, complete: bool) -> None:
        if turn.audio_state != "open":
            return
        turn.audio_state = "done" if complete else "broken"
        if not complete:
            logger.warning("bridge reply audio cut off request=%s packets=%d",
                           turn.request_id, len(turn.audio))
        self._pump(turn)

    def _pump(self, turn: Turn) -> None:
        """Send whatever of our voice can go out now."""
        out = turn.out
        if out is None or out.ended or self.failed:
            return
        complete = turn.audio_state in ("done", "broken")
        if not out.started:
            plan = turn.plan
            if out.kind == "own" and (
                turn.audio_state is None or (plan is not None and plan.mode == "own_reply_keep_siri_tts")
            ):
                self._own_reply_text_only(turn, out, plan.text if plan else "")
                return
            if turn.audio_state == "broken" or (complete and not turn.audio):
                # Nothing played yet and the audio will not be complete.
                if out.kind == "replace":
                    self._voice_fallback(turn)
                elif turn.audio_state == "broken":
                    self._own_reply_text_only(turn, out, "", silent=True)
                else:
                    self._own_reply_text_only(turn, out, plan.text if plan else "")
                return
            if not complete and len(turn.audio) < 2:
                return  # one whole chunk first
            if not complete and self._waiting_for_done(turn):
                return
            self._start_stream(turn, out, complete)
        ready = len(turn.audio) if complete else len(turn.audio) // 2 * 2
        if ready > out.sent:
            frames = tts_chunk_frames(turn.ace_id, out.stream_id, turn.audio[out.sent:ready], out.chunks)
            self._out.extend(frames)
            out.chunks += len(frames)
            out.sent = ready
        if complete:
            out.ended = True
            self._out.append(tts_end_frame(turn.ace_id, out.stream_id, out.chunks))
            turn.times["playback_end"] = turn.times.get("playback_start", self.host.now_ms()) + 20 * out.sent
            logger.info("bridge voice sent request=%s kind=%s packets=%d complete=%s",
                        turn.request_id, out.kind, out.sent, turn.audio_state == "done")
            if out.kind == "replace":
                self._release_voice_held(turn)
        self.host.wake(self)

    def _waiting_for_done(self, turn: Turn) -> bool:
        plan = turn.plan
        if (plan is None or plan.text or plan.audio_length is not None
                or len(turn.audio) > SHORT_AUDIO_PACKETS or turn.done_wait == "over"):
            return False
        if turn.done_wait is None:
            turn.done_wait = "waiting"

            def over() -> None:
                turn.done_wait = "over"
                self._pump(turn)

            self.host.call_later(DONE_WAIT_S, over)
        return True

    def _start_stream(self, turn: Turn, out: OutStream, complete: bool) -> None:
        out.started = True
        turn.times["playback_start"] = self.host.now_ms()
        length = len(turn.audio) if complete else turn.plan.audio_length if turn.plan else None
        short = length is not None and length <= SHORT_AUDIO_PACKETS
        buffer_s = 0.0 if short else STREAMING_BUFFER_S
        if out.kind == "own":
            text = turn.plan.text if turn.plan else ""
            self._out.extend(own_reply_head(turn.ace_id, turn.turn_id, out.callback_id, text, out.stream_id,
                                            listen_after=self._listen_after(turn)))
            self._out.append(tts_begin_frame(turn.ace_id, out.stream_id, text, self.template, buffer_s))
        else:
            # Apple's frames up to its stream begin, then the begin itself for our batches.
            at = next(i for i, (_, obj) in enumerate(turn.voice_held)
                      if obj is not None and obj.get("$class") == "SpeechSynthesisStreamingBegin")
            before, (_, begin) = turn.voice_held[:at], turn.voice_held[at]
            turn.voice_held = turn.voice_held[at + 1:]
            assert begin is not None
            self._out.extend(frame for frame, _ in before)
            self._out.append(plist_to_frame({**begin, "streamingPlaybackBufferSize": buffer_s}))
            turn.voice_state = "streaming"
            if turn.cancel_timer:
                turn.cancel_timer()
                turn.cancel_timer = None

    def _start_own_reply(self, turn: Turn, result_candidate: dict[str, Any]) -> None:
        ids = result_callback_ids(result_candidate)
        if not ids:
            if turn.out is None:
                logger.error(
                    "bridge discard without reply request=%s: result has no callback; Apple's "
                    "result frames are still dropped", turn.request_id,
                )
            return
        out = turn.out
        if out is not None:
            # A later result for the same speech: the HomePod selects the last one (capture
            # 9a82936e) and waits for its ExecuteCallbacks; with our reply only on the first,
            # it never selected and spoke its waiting prompts (2026-12-24 03:59:33). Like
            # Apple, the later result gets a whole reply of its own.
            if out.callback_id == ids[0]:
                return
            if not out.started:
                out.callback_id = ids[0]
                return
            if not out.ended:
                out.ended = True
                self._out.append(tts_end_frame(turn.ace_id, out.stream_id, out.chunks))
            logger.info("bridge own reply again request=%s for a later result", turn.request_id)
        turn.out = OutStream("own", new_ace_id(), callback_id=ids[0])
        plan = turn.plan
        if plan is not None and plan.mode == "homepod_control" and plan.homekit:
            turn.out.started = turn.out.ended = True
            self._out.extend(home_control_frames(turn.ace_id, turn.turn_id, ids[0], result_candidate,
                                                 plan.homekit, self.host.now_ms()))
            turn.home_status = handling_status_frame()
            logger.info("bridge home control request=%s items=%s", turn.request_id,
                        ",".join(f"{name}/{action}" for name, action in plan.homekit))
            self.host.wake(self)
            return
        self._pump(turn)

    def _listen_after(self, turn: Turn) -> bool:
        if turn.listen_after is not None:
            return turn.listen_after
        return bool(turn.plan and turn.plan.listen_after)

    def _own_reply_text_only(self, turn: Turn, out: OutStream, text: str, silent: bool = False) -> None:
        """Our turn without our audio: the HomePod's own voice speaks text (none if silent)."""
        out.started = out.ended = True
        listen_after = self._listen_after(turn) and not silent
        self._out.extend(own_reply_head(turn.ace_id, turn.turn_id, out.callback_id, text, None, listen_after))
        logger.info("bridge own reply request=%s without audio%s text_chars=%d",
                    turn.request_id, " (silent: audio cut off)" if silent else "", len(text))
        self.host.wake(self)

    # ---- replace_voice ---------------------------------------------------------------

    def _emit_replace(self, turn: Turn, frame: Frame, obj: dict[str, Any] | None) -> None:
        cls = obj.get("$class") if obj else None
        out = turn.out
        begin = cls == "SpeechSynthesisStreamingBegin" and obj is not None and obj.get("streamingRefId") == turn.ace_id
        if turn.voice_state in ("waiting", "streaming"):
            if cls in EARLY_PASS or obj is None:
                self._out.append(frame)
            elif not (turn.voice_state == "streaming" and self._is_apple_voice(turn, obj)):
                turn.voice_held.append((frame, obj))
                if begin and out is None:
                    self._voice_begins(turn, obj)
            return
        # Apple's server voice is announced by PreSynthesizeTTS; from there on its result
        # frames wait with the stream begin, so the HomePod gets them together with our
        # voice. In every capture Apple's begin follows its ExecuteCallbacks within 0.09 s;
        # when only the begin waited (1.5-1.8 s, four turns on 2026-12-24) the HomePod spoke
        # the view text in its own voice and ignored our stream.
        presynth = (cls == "PreSynthesizeTTS" and obj is not None and obj.get("refId") == turn.ace_id
                    and obj.get("streamIds"))
        # Each of Apple's server voices is replaced: a later result brings a stream of its
        # own, which the HomePod plays once it selects that result.
        new_stream = (obj is not None and not ({obj.get("streamId")} if begin else set(obj.get("streamIds") or ()))
                      <= turn.apple_streams)
        if (presynth or begin) and (turn.voice_state is None or (turn.voice_state == "replaced" and new_stream)):
            assert obj is not None
            turn.out = None
            turn.voice_state = "waiting"
            turn.voice_held.append((frame, obj))
            turn.cancel_timer = self.host.call_later(
                self.control.config().hold_ms / 1000, lambda: self._voice_fallback(turn)
            )
            if begin:
                self._voice_begins(turn, obj)
            return
        if turn.voice_state == "replaced" and obj is not None and self._is_apple_voice(turn, obj):
            return
        self._out.append(frame)

    def _voice_begins(self, turn: Turn, begin: dict[str, Any]) -> None:
        turn.out = OutStream("replace", str(begin.get("streamId")))
        turn.apple_streams.add(turn.out.stream_id)
        if turn.audio_state is None:
            # The plan had no audio: the service makes it once it knows Siri's words.
            self._send_report(turn, final=False, on_plan=lambda p: self._on_report_voice(turn, p))
        else:
            self._pump(turn)

    def _is_apple_voice(self, turn: Turn, obj: dict[str, Any]) -> bool:
        return obj.get("$class") in TTS_STREAM and obj.get("streamId") in turn.apple_streams

    def _on_report_voice(self, turn: Turn, plan: ReplyPlan | None) -> None:
        if turn.voice_state != "waiting":
            return
        if plan is not None and plan.apple_reply == "replace_voice" and plan.packets:
            turn.audio, turn.audio_state = list(plan.packets), "done"
            self._pump(turn)
        else:
            self._voice_fallback(turn)

    def _voice_fallback(self, turn: Turn) -> None:
        """Apple's own voice plays after all (only before any of ours went out)."""
        if turn.voice_state != "waiting":
            return
        if turn.cancel_timer:
            turn.cancel_timer()
            turn.cancel_timer = None
        logger.info("bridge voice kept request=%s (no audio in time)", turn.request_id)
        turn.voice_state = "apple"
        if turn.out is not None:
            turn.out.ended = True
        held, turn.voice_held = turn.voice_held, []
        for frame, _ in held:
            self._out.append(frame)
        self.host.wake(self)

    def _release_voice_held(self, turn: Turn) -> None:
        turn.voice_state = "replaced"
        held, turn.voice_held = turn.voice_held, []
        for frame, obj in held:
            self._emit_replace(turn, frame, obj)

    # ---- reports ---------------------------------------------------------------------

    def _send_report(
        self,
        turn: Turn,
        final: bool,
        on_plan: Callable[[ReplyPlan | None], None] | None = None,
    ) -> None:
        if turn.channel is None or not turn.finished:
            if on_plan:
                on_plan(None)
            return
        siri: dict[str, Any] = {}
        if turn.siri.transcript:
            siri["transcript"] = turn.siri.transcript
        if turn.siri.reply_text:
            siri["reply_text"] = turn.siri.reply_text
        if turn.siri.summary:
            siri["summary"] = turn.siri.summary
        if final and turn.siri.tts_packets:
            siri["audio"] = opus_audio_field(turn.siri.tts_packets, 48000)
        times = {
            k: v
            for k, v in turn.times.items()
            if k in ("apple_replied", "playback_start", "playback_end")
        }
        body: dict[str, Any] = {"times": times}
        if siri:
            body["siri"] = siri
        request_id = turn.request_id

        def done(result: Any) -> None:
            plan = None
            if isinstance(result, BaseException):
                logger.warning("bridge report failed request=%s: %s", request_id, result)
            elif result is not None:
                try:
                    plan = parse_plan(result)
                except BrainError as exc:
                    logger.warning("bridge report plan rejected request=%s: %s", request_id, exc)
            if on_plan:
                on_plan(plan)

        turn.channel.report(body, done)

    def _send_final_report(self, turn: Turn) -> None:
        if turn.final_report_sent or not turn.finished:
            return
        turn.final_report_sent = True
        self._send_report(turn, final=True)

    def _end_turn(self) -> None:
        turn = self.turn
        if turn is None:
            return
        if turn.decision is None:
            self._decide(turn, None, "turn ended")
        if turn.voice_state == "waiting":
            self._voice_fallback(turn)
        if turn.cancel_timer:
            turn.cancel_timer()
            turn.cancel_timer = None
        if turn.out is not None and turn.out.started and not turn.out.ended:
            self._on_audio_end(turn, False)  # play to where the audio got
        if turn.home_status is not None and not self.failed:
            self._out.append(turn.home_status)  # Apple sent no status of its own
        self._close_channel(turn)
        if turn.decision == "replace_voice" and turn.voice_state is None:
            logger.info("bridge replace_voice request=%s: Apple sent no server voice", turn.request_id)
        if turn.dropped:
            logger.info(
                "bridge dropped Apple frames request=%s classes=%s",
                turn.request_id, ",".join(turn.dropped),
            )
        if not self.failed:
            self._send_final_report(turn)
        self.turn = None
        self.host.wake(self)


def _homekit_problem(plan: ReplyPlan) -> str | None:
    if plan.apple_reply != "discard":
        return f"apple_reply is {plan.apple_reply}"
    if plan.homekit is None:
        return "homekit list missing or malformed"
    if not plan.homekit:
        return "homekit list empty"
    missing = missing_templates(plan.homekit)
    return f"no template for {','.join(missing)}" if missing else None


def _plist(frame: Frame) -> dict[str, Any] | None:
    if frame.type != 2:
        return None
    try:
        obj = decode_plist_frame(frame)
    except AceFormatError:
        return None
    return obj if isinstance(obj, dict) else None
