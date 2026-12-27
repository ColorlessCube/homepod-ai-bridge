"""Bridge over the streaming transport: speech goes up batch by batch, the service is told
the speech is complete only at the HomePod's FinishSpeech, and the reply audio reaches the
HomePod batch by batch. Guards the rules that decide who acts: no plan means Apple's reply
stands and the service is cancelled; once a plan says discard, nothing turns it back."""

import base64
import unittest
from typing import Any

from bridge_fakes import ACE, EXEC, USER_PACKETS, all_object_classes, feed, make, plan, speak  # noqa: E402

import ace_builders as ab  # noqa: E402
from homepod_proxy.ace import parse_audio_packets  # noqa: E402
from homepod_proxy.brain_client import BrainError  # noqa: E402

REPLY = [b"\x05reply" + bytes([i]) for i in range(7)]
APPLE_TTS = [b"\x01apple" + bytes([i]) for i in range(4)]


def streamed_plan(name: str, apple_reply: str | None = None, mode: str | None = None) -> dict[str, Any]:
    payload = plan(name)
    if isinstance(payload.get("audio"), dict):
        payload["audio"].pop("packets_base64", None)
        payload["audio"].pop("packet_count", None)
        payload["audio"].pop("duration_ms", None)
    if apple_reply:
        payload["apple_reply"] = apple_reply
    if mode:
        payload["mode"] = mode
    return payload


def objs(frames: list) -> list[dict[str, Any]]:
    return [ab.decode(f) or {} for f in frames]


def chunk_packets(frames: list) -> list[bytes]:
    return [p for o in objs(frames) if o.get("$class") == "SpeechSynthesisStreamingChunk"
            for p in parse_audio_packets(o["audioData"])]


def stream_session(**kwargs: Any):
    host, control, session = make(stream=True, **kwargs)
    speak(session)
    return host, control, session, host.stream.channels[0]


class UplinkTests(unittest.TestCase):
    def test_each_batch_goes_up_as_it_arrives_and_end_waits_for_finish_speech(self) -> None:
        host, _, session = make(stream=True)
        speak(session, finish=False)
        channel = host.stream.channels[0]
        self.assertEqual(channel.batches, [USER_PACKETS[:2], USER_PACKETS[2:6]])
        self.assertEqual(channel.meta.request_id, session.turn.request_id)
        self.assertIsNone(channel.meta.reply_mode)
        feed(session, [ab.result_candidate(ACE, EXEC)])  # Apple's result is no end marker
        self.assertIsNone(channel.finished)
        session.on_request_frame(ab.finish_speech(ACE))
        session.on_request_frame(ab.endpoint(ACE))
        self.assertEqual(channel.finish_calls, 1)
        self.assertEqual(set(channel.finished), {"speech_start", "speech_end", "apple_sent"})

    def test_hold_mode_asks_the_service_only_to_record(self) -> None:
        host, _, session = make(mode="hold", stream=True)
        speak(session)
        self.assertEqual(host.stream.channels[0].meta.reply_mode, "passthrough")


class FailOpenTests(unittest.TestCase):
    def test_error_before_plan_releases_apple_unchanged(self) -> None:
        host, _, session, channel = stream_session()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), [])
        channel.sink.on_plan(BrainError("service error asr_failed: x"))
        self.assertEqual(session.drain(), apple)

    def test_no_plan_in_time_releases_apple_and_cancels_the_service(self) -> None:
        host, _, session, channel = stream_session(hold_ms=2000)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        feed(session, apple)
        host.advance(2000)
        self.assertEqual(session.drain(), apple)
        self.assertTrue(channel.canceled)
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            channel.sink.on_plan(streamed_plan("control_discard"))
        self.assertEqual(session.drain(), [])

    def test_homepod_cancel_before_plan_cancels_the_service(self) -> None:
        host, _, session, channel = stream_session()
        session.on_request_frame(ab.cancel(ACE))
        self.assertTrue(channel.canceled)


class DiscardStreamTests(unittest.TestCase):
    def _discard(self, payload: dict[str, Any]):
        host, control, session, channel = stream_session()
        rc = ab.result_candidate(ACE, EXEC)
        apple = [rc] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), [])
        channel.sink.on_plan(payload)
        return host, control, session, channel, rc

    def test_reply_audio_goes_out_batch_by_batch(self) -> None:
        host, _, session, channel, rc = self._discard(streamed_plan("control_discard"))
        out = session.drain()
        self.assertEqual(out[0], rc)
        # Apple's actions are gone; our turn starts with the first whole chunk.
        self.assertEqual(ab.classes(out), ["ResultCandidate", "VoiceIdentificationSignal"])
        wakes = host.wakes
        channel.sink.on_audio(REPLY[:3])
        first = session.drain()
        self.assertEqual(ab.classes(first)[:4], ["PreSynthesizeTTS", "AddResultObjects", "AddResultObjects",
                                                  "SpeechSynthesisStreamingBegin"])
        begin = objs(first)[3]
        self.assertAlmostEqual(begin["streamingPlaybackBufferSize"], 0.4)
        self.assertEqual(chunk_packets(first), REPLY[:2])
        self.assertGreater(host.wakes, wakes)
        channel.sink.on_audio(REPLY[3:6])
        self.assertEqual(chunk_packets(session.drain()), REPLY[2:6])
        channel.sink.on_audio(REPLY[6:])
        self.assertEqual(session.drain(), [])  # half a chunk waits for more or for done
        channel.sink.on_end(True)
        last = session.drain()
        self.assertEqual(chunk_packets(last), REPLY[6:])
        end = objs(last)[-1]
        self.assertEqual(end["$class"], "SpeechSynthesisStreamingEnd")
        self.assertEqual(end["count"], 4)
        indexes = [o["index"] for o in objs(first + last) if o.get("$class") == "SpeechSynthesisStreamingChunk"]
        self.assertEqual(indexes, [0, 3])

    def test_cut_off_after_playback_started_ends_where_audio_got(self) -> None:
        host, _, session, channel, _ = self._discard(streamed_plan("control_discard"))
        channel.sink.on_audio(REPLY[:5])
        before = session.drain()
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            channel.sink.on_end(False)
        after = session.drain()
        self.assertEqual(chunk_packets(before + after), REPLY[:5])
        self.assertEqual(objs(after)[-1]["count"], 3)

    def test_cut_off_before_playback_ends_the_turn_silently(self) -> None:
        host, _, session, channel, _ = self._discard(streamed_plan("control_discard"))
        session.drain()
        channel.sink.on_audio(REPLY[:1])
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            channel.sink.on_end(False)
        out = session.drain()
        names = all_object_classes(out)
        self.assertNotIn("SpeechSynthesisStreamingBegin", names)
        self.assertIn("RequestCompleted", names)
        presynth = objs(out)[0]
        self.assertEqual(presynth["dialogStrings"], [""])

    def test_discard_sticks_after_plan_even_when_switched_off(self) -> None:
        host, control, session, channel, _ = self._discard(streamed_plan("control_discard"))
        control.update({"mode": "off"})
        session.release_all("switched to off")
        late = ab.home_control_results(ACE, EXEC)
        self.assertNotIn("RunSiriKitExecutor", all_object_classes(feed(session, late)))
        self.assertFalse(channel.canceled)

    def test_plan_before_apple_result(self) -> None:
        host, _, session, channel = stream_session()
        channel.sink.on_plan(streamed_plan("control_discard"))
        channel.sink.on_audio(REPLY)
        channel.sink.on_end(True)
        out = feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
        self.assertNotIn("RunSiriKitExecutor", all_object_classes(out))
        self.assertEqual(chunk_packets(out), REPLY)

    def test_pre_skip_drops_whole_leading_packets(self) -> None:
        payload = streamed_plan("control_discard")
        payload["audio"]["pre_skip"] = 1920
        host, _, session, channel, _ = self._discard(payload)
        channel.sink.on_audio(REPLY[:1])
        channel.sink.on_audio(REPLY[1:])
        channel.sink.on_end(True)
        self.assertEqual(chunk_packets(session.drain()), REPLY[2:])


class ReplaceStreamTests(unittest.TestCase):
    def _replace(self):
        host, control, session, channel = stream_session()
        channel.sink.on_plan(streamed_plan("own_answer_discard", "replace_voice", "rewrite_text_own_tts"))
        apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "现在是周三。", APPLE_TTS)
        out = feed(session, apple + [ab.show_status()])
        return host, session, channel, apple, out

    def test_our_batches_replace_apple_voice_in_its_stream(self) -> None:
        host, session, channel, apple, out = self._replace()
        self.assertEqual(out, apple[:1])  # from PreSynthesizeTTS on, Apple's frames wait for our voice
        channel.sink.on_audio(REPLY[:4])
        first = session.drain()
        self.assertEqual(first[:3], apple[1:4])
        self.assertEqual(objs(first)[3]["aceId"], "B")
        self.assertAlmostEqual(objs(first)[3]["streamingPlaybackBufferSize"], 0.4)
        self.assertEqual(chunk_packets(first), REPLY[:4])
        channel.sink.on_audio(REPLY[4:])
        channel.sink.on_end(True)
        rest = session.drain()
        self.assertEqual(chunk_packets(rest), REPLY[4:])
        self.assertEqual(ab.classes(rest)[-2:], ["SpeechSynthesisStreamingEnd", "ShowRequestHandlingStatus"])
        self.assertTrue(all(o["streamId"] == "S1" for o in objs(first + rest)
                            if o.get("$class", "").startswith("SpeechSynthesisStreaming")))

    def test_cut_off_before_any_audio_plays_apple_voice(self) -> None:
        host, session, channel, apple, _ = self._replace()
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            channel.sink.on_end(False)
        self.assertEqual(session.drain(), apple[1:] + [ab.show_status()])



TONE = [b"\x06tone" + bytes([i]) for i in range(18)]  # the service's 0.35 s success tone
SILENCE = [b"\xf8\xff\xfe"] * 400  # 8 s of Opus silence, sent in real time while the answer is made


class ReplyLengthTests(unittest.TestCase):
    """How our voice starts: short audio with no playback buffer, a long one (silence first
    while the answer is made) streamed through without loss."""

    def _discard(self, payload: dict[str, Any]):
        host, control, session, channel = stream_session()
        self.assertEqual(feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)), [])
        channel.sink.on_plan(payload)
        session.drain()
        return host, session, channel

    def _tone_plan(self) -> dict[str, Any]:
        payload = streamed_plan("control_discard")
        payload["text"] = ""
        return payload

    def test_streamed_tone_waits_for_done_and_starts_without_buffer(self) -> None:
        host, session, channel = self._discard(self._tone_plan())
        channel.sink.on_audio(TONE)
        self.assertEqual(session.drain(), [])  # no text, no length: done may follow at once
        channel.sink.on_end(True)
        out = session.drain()
        begin = next(o for o in objs(out) if o.get("$class") == "SpeechSynthesisStreamingBegin")
        self.assertEqual(begin["streamingPlaybackBufferSize"], 0.0)
        self.assertEqual(chunk_packets(out), TONE)
        self.assertEqual(objs(out)[-1]["count"], 9)

    def test_tone_with_stated_length_starts_at_once_without_buffer(self) -> None:
        payload = self._tone_plan()
        payload["audio"]["packet_count"] = len(TONE)
        host, session, channel = self._discard(payload)
        channel.sink.on_audio(TONE)
        out = session.drain()
        begin = next(o for o in objs(out) if o.get("$class") == "SpeechSynthesisStreamingBegin")
        self.assertEqual(begin["streamingPlaybackBufferSize"], 0.0)
        self.assertEqual(chunk_packets(out), TONE)

    def test_tone_in_the_plan_starts_without_buffer(self) -> None:
        host, control, session = make()
        payload = plan("control_discard")
        payload["text"] = ""
        payload["audio"]["packets_base64"] = [base64.b64encode(p).decode() for p in TONE]
        payload["audio"]["packet_count"] = len(TONE)
        host.client.process_result = payload
        speak(session)
        feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
        host.deliver()
        out = session.drain()
        begin = next(o for o in objs(out) if o.get("$class") == "SpeechSynthesisStreamingBegin")
        self.assertEqual(begin["streamingPlaybackBufferSize"], 0.0)
        self.assertEqual(chunk_packets(out), TONE)

    def test_silence_then_answer_streams_through_whole(self) -> None:
        # The service sends its plan after 1.5 s with no text and no length, then silence in
        # real time until the answer's voice is ready, then the voice, then done.
        payload = streamed_plan("own_answer_discard")
        payload["text"] = ""
        host, session, channel = self._discard(payload)
        wakes = host.wakes
        channel.sink.on_audio(SILENCE[:5])
        self.assertEqual(session.drain(), [])
        host.advance(100)  # no done within 0.1 s: a long reply, so it starts now
        first = session.drain()
        self.assertEqual(ab.classes(first)[:4], ["PreSynthesizeTTS", "AddResultObjects", "AddResultObjects",
                                                  "SpeechSynthesisStreamingBegin"])
        self.assertEqual(objs(first)[0]["dialogStrings"], [""])
        self.assertAlmostEqual(objs(first)[3]["streamingPlaybackBufferSize"], 0.4)
        self.assertGreater(host.wakes, wakes)
        sent = chunk_packets(first)
        for start in range(5, len(SILENCE), 5):
            channel.sink.on_audio(SILENCE[start:start + 5])
            sent += chunk_packets(session.drain())
        for start in range(0, len(REPLY), 3):
            channel.sink.on_audio(REPLY[start:start + 3])
            sent += chunk_packets(session.drain())
        channel.sink.on_end(True)
        last = session.drain()
        sent += chunk_packets(last)
        self.assertEqual(sent, SILENCE + REPLY)
        chunks = [o for o in objs(first + last) if o.get("$class") == "SpeechSynthesisStreamingChunk"]
        self.assertEqual(objs(last)[-1]["count"], (len(SILENCE) + len(REPLY) + 1) // 2)
        self.assertEqual(chunks[0]["index"], 0)



class FollowUpTests(unittest.TestCase):
    """Listening on after a reply (task 4d3539cc): the plan's listen_after reaches our view,
    the HomePod's follow-up is marked for the service, and a follow-up nobody answered
    ends quietly."""

    def test_listen_after_reaches_our_view(self) -> None:
        # From the plan, or from an audio message before our view goes out (the early plan
        # with the stand-in text knows it only later); none means the HomePod does not listen.
        for in_plan, in_audio, want in ((True, None, True), (None, None, False), (None, True, True),
                                        (True, False, False)):
            payload = streamed_plan("control_discard")
            if in_plan is not None:
                payload["listen_after"] = in_plan
            host, _, session, channel = stream_session()
            feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
            channel.sink.on_plan(payload)
            channel.sink.on_audio(REPLY[:1], in_audio)
            channel.sink.on_audio(REPLY[1:])
            channel.sink.on_end(True)
            views = [v for o in objs(session.drain()) for item in o.get("objects", [])
                     for v in item.get("views", []) if v.get("$class") == "AssistantUtteranceView"]
            self.assertEqual([v["listenAfterSpeaking"] for v in views], [want])

    def test_server_generated_request_is_a_follow_up(self) -> None:
        for origin, follow_up in (("ServerGenerated", True), ("VoiceTrigger", False)):
            host, _, session = make(stream=True)
            speak(session, origin=origin)
            fields = host.stream.channels[0].meta.request_fields()
            self.assertEqual(fields.get("follow_up", False), follow_up)
            self.assertEqual(fields["context"], {"device": ab.SPEECH_ID})

    def test_follow_up_result_goes_out_before_the_plan(self) -> None:
        # Incident 2026-12-24 04:30:40: the follow-up's result, held 0.44 s past its end of
        # speech, was never selected. It goes out at once; a later discard still answers it.
        host, _, session = make(stream=True)
        speak(session, origin="ServerGenerated")
        channel = host.stream.channels[0]
        rc = ab.result_candidate(ACE, EXEC)
        self.assertEqual(feed(session, [rc]), [rc])
        feed(session, ab.home_control_results(ACE, EXEC))
        channel.sink.on_plan(streamed_plan("own_answer_discard"))
        channel.sink.on_audio(REPLY)
        channel.sink.on_end(True)
        out = session.drain()
        self.assertNotIn("RunSiriKitExecutor", all_object_classes(out))
        self.assertEqual(callbacks_sent(out), [EXEC])
        self.assertEqual(chunk_packets(out), REPLY)

    def test_siri_answer_listens_after_when_the_plan_asks(self) -> None:
        # use and replace_voice: Apple's answer view gets listenAfterSpeaking from the plan;
        # without it Apple's frames go out unchanged.
        for apple_reply, listen_after in (("use", True), ("replace_voice", True), ("use", False)):
            payload = streamed_plan("own_answer_discard", apple_reply, "rewrite_text_own_tts")
            payload["listen_after"] = listen_after
            host, _, session, channel = stream_session()
            channel.sink.on_plan(payload)
            apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "多云。", APPLE_TTS)
            out = feed(session, apple)
            channel.sink.on_audio(REPLY)
            channel.sink.on_end(True)
            out += session.drain()
            views = [v for o in objs(out) for item in o.get("objects", [])
                     for v in item.get("views", []) if v.get("$class") == "AssistantUtteranceView"]
            self.assertEqual([v.get("listenAfterSpeaking", False) for v in views], [listen_after])
            if apple_reply == "use" and not listen_after:
                self.assertEqual(out, apple)

    def test_apple_abort_ends_the_turn_quietly(self) -> None:
        # Plan first (the service may answer silence) or not yet: either way Apple's end
        # reaches the HomePod as it is, nothing of ours goes out, the service is cancelled.
        for plan_first in (True, False):
            host, _, session, channel = stream_session()
            if plan_first:
                channel.sink.on_plan(streamed_plan("own_answer_discard"))
                channel.sink.on_audio(REPLY)
            abort = ab.abort_speech(ACE)
            out = feed(session, abort)
            channel.sink.on_end(True)
            self.assertEqual(out + session.drain(), abort)
            self.assertTrue(channel.canceled)



EXEC2 = "exec-callbacks-3"


def callbacks_sent(frames: list) -> list[str]:
    return [item["aceId"] for o in objs(frames) for item in o.get("objects", [])
            if item.get("$class") == "ExecuteCallbacks"]


class LaterResultTests(unittest.TestCase):
    """Apple's second ResultCandidate for the same speech (resultId 1, then 3): the HomePod
    selects the last one and waits for its ExecuteCallbacks (incident 2026-12-24 03:59:33:
    our reply answered only the first, the HomePod never selected and spoke its waiting
    prompts instead of our voice)."""

    def _results(self) -> tuple[list, list]:
        first = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "嗯。", APPLE_TTS)
        later = [ab.result_candidate(ACE, EXEC2, result_id="3")] + ab.spoken_results(ACE, EXEC2, "嗯。", APPLE_TTS, "S3")
        return first, later

    def test_both_results_before_our_voice(self) -> None:
        host, _, session, channel = stream_session()
        first, later = self._results()
        feed(session, first + later)  # held until the plan, as in the incident
        channel.sink.on_plan(streamed_plan("own_answer_discard"))
        channel.sink.on_audio(REPLY)
        channel.sink.on_end(True)
        out = session.drain()
        self.assertEqual(callbacks_sent(out), [EXEC2])
        self.assertEqual(chunk_packets(out), REPLY)

    def test_later_result_after_our_voice_started_gets_a_reply_of_its_own(self) -> None:
        host, _, session, channel = stream_session()
        first, later = self._results()
        channel.sink.on_plan(streamed_plan("own_answer_discard"))
        feed(session, first)
        channel.sink.on_audio(REPLY[:4])
        out = session.drain()
        out += feed(session, later)
        channel.sink.on_audio(REPLY[4:])
        channel.sink.on_end(True)
        out += session.drain()
        self.assertEqual(callbacks_sent(out), [EXEC, EXEC2])
        ends = [o for o in objs(out) if o.get("$class") == "SpeechSynthesisStreamingEnd"]
        self.assertEqual(len(ends), 2)
        streams: dict[str, list[bytes]] = {}
        for o in objs(out):
            if o.get("$class") == "SpeechSynthesisStreamingChunk":
                streams.setdefault(o["streamId"], []).extend(parse_audio_packets(o["audioData"]))
        first_stream, later_stream = list(streams.values())
        self.assertEqual(first_stream, REPLY[:4])
        self.assertEqual(later_stream, REPLY)  # the later result's stream has the whole voice

    def test_home_control_answers_both_results(self) -> None:
        host, _, session, channel = stream_session()
        channel.sink.on_plan({"apple_reply": "discard", "mode": "homepod_control", "text": "好的", "audio": None,
                              "homekit": [{"name": "厨房灯", "action": "on"}]})
        first = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        later = [ab.result_candidate(ACE, EXEC2, result_id="3")] + ab.home_control_results(ACE, EXEC2)
        self.assertEqual(callbacks_sent(feed(session, first + later)), [EXEC, EXEC2])

    def test_replace_voice_replaces_both_streams(self) -> None:
        host, _, session, channel = stream_session()
        channel.sink.on_plan(streamed_plan("own_answer_discard", "replace_voice", "rewrite_text_own_tts"))
        first, later = self._results()
        out = feed(session, first + later)
        channel.sink.on_audio(REPLY)
        channel.sink.on_end(True)
        out += session.drain()
        streams: dict[str, list[bytes]] = {}
        for o in objs(out):
            if o.get("$class") == "SpeechSynthesisStreamingChunk":
                streams.setdefault(o["streamId"], []).extend(parse_audio_packets(o["audioData"]))
        self.assertEqual(streams, {"S1": REPLY, "S3": REPLY})
        self.assertEqual(callbacks_sent(out), [EXEC, EXEC2])


if __name__ == "__main__":
    unittest.main()
