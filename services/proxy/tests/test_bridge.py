"""Voice-service bridge: device gating, holding, the three Apple-reply handlings, fail-open,
follow-up reports and single submission. Guards against device actions running twice
(service and Apple both acting) and against breaking the HomePod's normal replies."""

import base64
import unittest
from typing import Any

from bridge_fakes import (  # noqa: E402  (also puts src/ on the path)
    ACE, EXEC, SAMPLES, USER_PACKETS, all_object_classes, feed, make, plan, speak,
)

import ace_builders as ab  # noqa: E402
from homepod_proxy.ace import AceStreamDecoder, AceStreamEncoder, parse_audio_packets  # noqa: E402
from homepod_proxy.brain_client import BrainError  # noqa: E402
from homepod_proxy.bridge import BridgeSession  # noqa: E402
from homepod_proxy.bridge_control import BridgeConfig, BridgeControl  # noqa: E402
from homepod_proxy.bridge_host import DEVICE_WAIT_BYTES, WAKE, BridgeHost, FlowBridge  # noqa: E402
from homepod_proxy.config import Settings  # noqa: E402


class DeviceGateTests(unittest.TestCase):
    def test_unlisted_device_is_never_sent_or_held(self) -> None:
        host, _, session = make(devices=(ab.OTHER_ID,))
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), apple)
        self.assertEqual(host.client.process_calls, [])

    def test_linked_ids_do_not_identify_the_device(self) -> None:
        # OTHER_ID only appears as linkedSpeechId/linkedAssistantId in LoadAssistant.
        host, _, session = make(devices=(ab.OTHER_ID,))
        speak(session)
        self.assertIsNone(session.turn)

    def test_assistant_id_matches_case_insensitively(self) -> None:
        host, _, session = make(devices=(ab.ASSISTANT_ID.lower(),))
        speak(session)
        self.assertEqual(len(host.client.process_calls), 1)

    def test_without_load_assistant_nothing_is_bridged(self) -> None:
        host, _, session = make()
        speak(session, load=False)
        self.assertEqual(host.client.process_calls, [])

    def test_mode_off_is_pure_passthrough(self) -> None:
        host, _, session = make(mode="off")
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), apple)
        self.assertEqual(host.client.process_calls, [])


class RequestTests(unittest.TestCase):
    def test_process_body_carries_raw_opus_packets_and_times(self) -> None:
        host, _, session = make()
        speak(session)
        self.assertEqual(len(host.client.process_calls), 1)
        body = host.client.process_calls[0]
        self.assertEqual(body["audio"]["encoding"], "opus")
        self.assertEqual(body["audio"]["sample_rate"], 16000)
        self.assertEqual(body["audio"]["channels"], 1)
        self.assertEqual([base64.b64decode(p) for p in body["audio"]["packets_base64"]], USER_PACKETS)
        self.assertEqual(body["session_id"], "flow-1")
        self.assertEqual(body["language"], "zh-CN")
        self.assertIsInstance(body["timestamp"], str)  # the service rejects a number (HTTP 400)
        self.assertNotIn("siri", body)
        self.assertNotIn("reply_mode", body)
        self.assertEqual(set(body["times"]), {"speech_start", "speech_end", "apple_sent"})
        self.assertEqual(set(SAMPLES["_request_example"]) - set(body), set())
        self.assertEqual(body["context"], {"device": ab.SPEECH_ID})

    def test_process_is_sent_once_for_all_triggers_and_never_retried(self) -> None:
        host, _, session = make()
        host.client.process_result = BrainError("connection reset")
        speak(session)
        session.on_request_frame(ab.finish_speech(ACE))
        feed(session, [ab.result_candidate(ACE, EXEC), ab.endpoint(ACE)])
        host.deliver()
        session.on_request_frame(ab.finish_speech(ACE))
        host.deliver()
        self.assertEqual(len(host.client.process_calls), 1)

    def test_apple_result_holds_but_only_finish_speech_submits(self) -> None:
        # Apple's recognition can come before the HomePod's FinishSpeech; the speech may
        # still be going on, so the service is told the speech is complete only at FinishSpeech.
        host, _, session = make()
        speak(session, finish=False)
        signal = ab.home_control_results(ACE, EXEC)[0]  # AceDomainSignal before the result
        self.assertEqual(feed(session, [signal, ab.result_candidate(ACE, EXEC)]), [])
        self.assertEqual(host.client.process_calls, [])
        session.on_request_frame(ab.finish_speech(ACE))
        self.assertEqual(len(host.client.process_calls), 1)

    def test_resent_speech_on_a_new_connection_is_submitted_again(self) -> None:
        # After a reconnect the HomePod resends the same speech: new connection, new turn
        # id, same turnId. It goes to the service as a new request; the service, not the
        # proxy, recognizes the repeat.
        host, control, first = make()
        second = BridgeSession(host, control, "flow-2")
        speak(first, ace="REQ-A")
        speak(second, ace="REQ-B")
        calls = host.client.process_calls
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0]["request_id"], calls[1]["request_id"])
        self.assertEqual([c["session_id"] for c in calls], ["flow-1", "flow-2"])
        self.assertEqual(calls[0]["audio"], calls[1]["audio"])

    def test_repeated_start_of_the_same_turn_is_handled_once(self) -> None:
        host, _, session = make()
        speak(session)
        speak(session, load=False)
        self.assertEqual(len(host.client.process_calls), 1)

    def test_device_removed_from_list_stops_at_next_turn(self) -> None:
        host, control, session = make()
        speak(session)
        control.update({"devices": [ab.OTHER_ID]})
        speak(session, ace="REQ-2222", load=False)
        self.assertEqual(len(host.client.process_calls), 1)
        self.assertIsNone(session.turn)

    def test_queued_submission_is_dropped_once_apple_reply_went_out(self) -> None:
        host, _, session = make(hold_ms=1000)
        host.deferred = True
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        feed(session, apple)
        host.advance(1000)
        self.assertEqual(session.drain(), apple)
        host.run_queued()
        self.assertEqual(host.client.process_calls, [])

    def test_no_request_after_apple_reply_was_released(self) -> None:
        host, _, session = make()
        session.on_request_frame(ab.load_assistant())
        session.on_request_frame(ab.start_speech(ACE))
        session.on_request_frame(ab.update_audio(ACE))
        apple = [ab.result_candidate(ACE, EXEC)]
        self.assertEqual(feed(session, apple), apple)  # no speech yet: nothing to send, released
        session.on_request_frame(ab.speech(ACE, USER_PACKETS[:2], 2))
        session.on_request_frame(ab.finish_speech(ACE))
        self.assertEqual(host.client.process_calls, [])

    def test_canceled_request_is_not_sent(self) -> None:
        host, _, session = make()
        speak(session, finish=False)
        session.on_request_frame(ab.cancel(ACE))
        apple = [ab.result_candidate(ACE, EXEC)]
        self.assertEqual(feed(session, apple), apple)
        self.assertEqual(host.client.process_calls, [])

    def test_unexpected_codec_is_not_sent_or_held(self) -> None:
        host, _, session = make()
        session.on_request_frame(ab.load_assistant())
        session.on_request_frame(ab.start_speech(ACE))
        session.on_request_frame(ab.update_audio(ACE, codec="Speex_WB"))
        session.on_request_frame(ab.speech(ACE, USER_PACKETS[:2], 2))
        session.on_request_frame(ab.finish_speech(ACE))
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), apple)
        self.assertEqual(host.client.process_calls, [])


class HoldAndUseTests(unittest.TestCase):
    def test_results_wait_for_plan_then_go_out_unchanged_in_order(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("siri_use")
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        out = feed(session, [ab.endpoint_features(ACE), ab.pong(1)] + apple + [ab.endpoint(ACE), ab.pong(2)])
        self.assertEqual(ab.classes(out), ["ServerEndpointFeatures", "t4", "SpeechServerEndpointIdentified", "t4"])
        host.deliver()
        self.assertEqual(session.drain(), apple)
        self.assertGreaterEqual(host.wakes, 1)

    def test_plan_before_results_means_no_waiting(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("question_use")
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), apple)

    def test_timeout_releases_apple_and_late_discard_is_ignored(self) -> None:
        host, _, session = make(hold_ms=3000)
        host.client.process_result = plan("control_discard")
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), [])
        host.advance(2999)
        self.assertEqual(session.drain(), [])
        host.advance(1)
        self.assertEqual(session.drain(), apple)
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            host.deliver()
        later = ab.show_status()
        self.assertEqual(feed(session, [later]), [later])

    def test_service_failures_fail_open(self) -> None:
        for failure in (BrainError("process HTTP 401"), BrainError("process HTTP 400"),
                        BrainError("unparseable response"), {"apple_reply": "maybe"}, ["not", "a", "plan"]):
            with self.subTest(failure=failure):
                host, _, session = make()
                host.client.process_result = failure
                speak(session)
                apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
                self.assertEqual(feed(session, apple), [])
                host.deliver()
                self.assertEqual(session.drain(), apple)
                self.assertEqual(len(host.client.process_calls), 1)

    def test_next_turn_releases_a_turn_still_waiting(self) -> None:
        host, _, session = make()
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)]
        self.assertEqual(feed(session, apple), [])
        speak(session, ace="REQ-2222", load=False)
        self.assertEqual(session.drain(), apple)
        ids = [call["request_id"] for call in host.client.process_calls]
        self.assertEqual(len(set(ids)), 2)

    def test_switching_off_releases_waiting_turn(self) -> None:
        host, control, session = make()
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)]
        feed(session, apple)
        wakes = host.wakes
        control.update({"mode": "off"})
        session.release_all("switched to off")
        self.assertEqual(session.drain(), apple)
        self.assertGreater(host.wakes, wakes)

    def test_cancel_releases_held_frames_and_wakes(self) -> None:
        host, _, session = make()
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)]
        feed(session, apple)
        wakes = host.wakes
        session.on_request_frame(ab.cancel(ACE))
        self.assertEqual(session.drain(), apple)
        self.assertGreater(host.wakes, wakes)

    def test_hold_mode_waits_fixed_time_and_never_changes_apple(self) -> None:
        host, _, session = make(mode="hold", test_hold_ms=4000)
        host.client.process_result = plan("control_discard")
        speak(session)
        self.assertEqual(host.client.process_calls[0]["reply_mode"], "passthrough")
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), [])
        host.deliver()
        host.advance(3999)
        self.assertEqual(session.drain(), [])
        host.advance(1)
        self.assertEqual(session.drain(), apple)


class DiscardTests(unittest.TestCase):
    def _discard(self, plan_name: str, plan_first: bool):
        host, _, session = make()
        host.client.process_result = plan(plan_name)
        speak(session)
        if plan_first:
            host.deliver()
        rc = ab.result_candidate(ACE, EXEC)
        apple = [rc] + ab.home_control_results(ACE, EXEC) + [ab.show_status()]
        out = feed(session, apple)
        if not plan_first:
            self.assertEqual(out, [])
            host.deliver()
            out = session.drain()
        return host, session, rc, out

    def test_discard_blocks_device_action_and_speaks_own_reply(self) -> None:
        for plan_first in (False, True):
            with self.subTest(plan_first=plan_first):
                host, session, rc, out = self._discard("control_discard", plan_first)
                self.assertEqual(out[0], rc)
                names = all_object_classes(out)
                for blocked in ("RunSiriKitExecutor", "SiriKitPluginSignal", "AceDomainSignal", "ShowRequestHandlingStatus"):
                    self.assertNotIn(blocked, names)
                self.assertIn("VoiceIdentificationSignal", names)
                objs = [ab.decode(f) for f in out]
                execute = [o for f in objs for o in f.get("objects", []) if o["$class"] == "ExecuteCallbacks"]
                self.assertEqual([o["aceId"] for o in execute], [EXEC])
                done = [o for f in objs for o in f.get("objects", []) if o["$class"] == "RequestCompleted"]
                self.assertEqual(done[0]["turnId"], "TURN-1")
                chunks = [o for o in objs if o["$class"] == "SpeechSynthesisStreamingChunk"]
                sent = [p for c in chunks for p in parse_audio_packets(c["audioData"])]
                expected = [base64.b64decode(p) for p in SAMPLES["control_discard"]["audio"]["packets_base64"]]
                self.assertEqual(sent, expected)
                end = [o for o in objs if o["$class"] == "SpeechSynthesisStreamingEnd"][0]
                self.assertEqual(end["count"], len(chunks))
                self.assertTrue(all(o.get("streamingRefId", ACE) == ACE for o in objs))

    def test_late_apple_frames_of_a_discarded_turn_stay_blocked(self) -> None:
        host, session, _, _ = self._discard("own_answer_discard", True)
        late = ab.home_control_results(ACE, EXEC)
        self.assertEqual(ab.classes(feed(session, late)), ["VoiceIdentificationSignal"])
        unrelated = ab.plist({"$class": "SetLatencyDiagnosticConfiguration", "aceId": "L"})
        self.assertEqual(feed(session, [unrelated]), [unrelated])

    def test_discard_without_audio_lets_homepod_voice_speak(self) -> None:
        payload = plan("control_discard")
        payload["mode"], payload["audio"] = "own_reply_keep_siri_tts", None
        host, _, session = make()
        host.client.process_result = payload
        speak(session)
        host.deliver()
        out = feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
        names = all_object_classes(out)
        self.assertNotIn("SpeechSynthesisStreamingBegin", names)
        self.assertNotIn("RunSiriKitExecutor", names)
        presynth = [ab.decode(f) for f in out if ab.decode(f)["$class"] == "PreSynthesizeTTS"][0]
        self.assertEqual(presynth["dialogStrings"], ["已经打开厨房灯。"])
        self.assertNotIn("streamIds", presynth)

    def test_internal_error_during_discard_keeps_blocking(self) -> None:
        host, session, _, _ = self._discard("control_discard", True)
        session.fail(RuntimeError("bug"))
        out = feed(session, ab.home_control_results(ACE, EXEC))
        self.assertEqual(ab.classes(out), ["VoiceIdentificationSignal"])
        # A later turn passes unchanged; the discarded one stays blocked.
        speak(session, ace="REQ-2222", load=False)
        later = ab.home_control_results("REQ-2222", "exec-2")
        self.assertEqual(feed(session, later), later)
        self.assertEqual(ab.classes(feed(session, ab.home_control_results(ACE, EXEC))), ["VoiceIdentificationSignal"])

    def test_plan_arriving_after_internal_error_changes_nothing(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("control_discard")
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        feed(session, apple[:1])
        session.fail(RuntimeError("bug"))
        self.assertEqual(session.drain(), apple[:1])
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            host.deliver()
        self.assertEqual(feed(session, apple[1:]), apple[1:])

    def test_discard_plan_sticks_through_cancel_next_turn_and_switch_off(self) -> None:
        for how in ("cancel", "next turn", "switch off"):
            with self.subTest(how=how):
                host, control, session = make()
                host.client.process_result = plan("control_discard")
                speak(session)
                host.deliver()  # the plan comes before any Apple result
                if how == "cancel":
                    session.on_request_frame(ab.cancel(ACE))
                elif how == "next turn":
                    speak(session, ace="REQ-2222", load=False)
                else:
                    control.update({"mode": "off"})
                    session.release_all("switched to off")
                out = feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
                self.assertNotIn("RunSiriKitExecutor", all_object_classes(out))


class ReplaceVoiceTests(unittest.TestCase):
    APPLE_TTS = [b"\x01apple" + bytes([i]) for i in range(5)]

    def _replace_plan(self, with_audio: bool) -> dict[str, Any]:
        payload = plan("own_answer_discard")
        payload["mode"], payload["apple_reply"] = "rewrite_text_own_tts", "replace_voice"
        if not with_audio:
            payload["audio"] = None
        return payload

    def test_voice_swapped_text_and_actions_kept(self) -> None:
        host, _, session = make()
        host.client.process_result = self._replace_plan(True)
        speak(session)
        apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "现在是周三。", self.APPLE_TTS)
        feed(session, apple)
        host.deliver()
        out = session.drain()
        # Everything before the voice stream is Apple's, unchanged; its stream begin gets no
        # playback buffer, since the (4-packet) audio is short and all here.
        self.assertEqual(out[:4], apple[:4])
        self.assertEqual(ab.decode(out[4])["streamId"], "S1")
        self.assertAlmostEqual(ab.decode(out[4])["streamingPlaybackBufferSize"], 0.0)
        objs = [ab.decode(f) for f in out]
        chunks = [o for o in objs if o["$class"] == "SpeechSynthesisStreamingChunk"]
        sent = [p for c in chunks for p in parse_audio_packets(c["audioData"])]
        self.assertEqual(sent, [base64.b64decode(p) for p in SAMPLES["own_answer_discard"]["audio"]["packets_base64"]])
        ends = [o for o in objs if o["$class"] == "SpeechSynthesisStreamingEnd"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["count"], len(chunks))
        self.assertTrue(all(c["streamId"] == "S1" for c in chunks))

    def test_voice_waits_for_report_audio(self) -> None:
        host, _, session = make()
        host.client.process_result = self._replace_plan(False)
        host.client.report_result = self._replace_plan(True)
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "现在是周三。", self.APPLE_TTS)
        out = feed(session, apple)
        # Incident 2026-12-24 03:24: only the stream begin waited for the report's audio, and
        # the HomePod spoke Apple's view text in its own voice. From PreSynthesizeTTS on,
        # Apple's frames wait too and go out right before our stream begin.
        self.assertEqual(out, apple[:1])
        rid, body = host.client.report_calls[0]
        self.assertEqual(rid, host.client.process_calls[0]["request_id"])
        self.assertEqual(body["siri"]["reply_text"], "现在是周三。")
        host.deliver()
        out = session.drain()
        self.assertEqual(out[:3], apple[1:4])
        self.assertEqual(ab.decode(out[3])["aceId"], "B")
        objs = [ab.decode(f) for f in out]
        sent = [p for o in objs if o["$class"] == "SpeechSynthesisStreamingChunk" for p in parse_audio_packets(o["audioData"])]
        self.assertNotIn(self.APPLE_TTS[0], sent)
        self.assertEqual(len(sent), 4)

    def test_voice_kept_when_report_has_no_audio(self) -> None:
        host, _, session = make(hold_ms=1000)
        host.client.process_result = self._replace_plan(False)
        host.client.report_result = BrainError("report HTTP 500")
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "现在是周三。", self.APPLE_TTS)
        feed(session, apple)
        host.deliver()
        self.assertEqual(session.drain(), apple[1:])

    def test_switching_off_while_waiting_for_voice_plays_apple_voice(self) -> None:
        host, control, session = make()
        host.client.process_result = self._replace_plan(False)
        host.client.report_result = self._replace_plan(True)
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.spoken_results(ACE, EXEC, "现在是周三。", self.APPLE_TTS)
        feed(session, apple)
        control.update({"mode": "off"})
        session.release_all("switched to off")
        self.assertEqual(session.drain(), apple[1:])
        host.deliver()  # the report's audio comes too late to matter
        self.assertEqual(session.drain(), [])

    def test_home_control_without_server_voice_passes_unchanged(self) -> None:
        host, _, session = make()
        host.client.process_result = self._replace_plan(True)
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        self.assertEqual(feed(session, apple), apple)


class ReportTests(unittest.TestCase):
    def test_final_report_after_apple_finishes(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("question_use")
        host.client.report_result = plan("siri_report")
        speak(session)
        host.deliver()
        tts = [b"\x02tts" + bytes([i]) for i in range(3)]
        rc = ab.result_candidate(ACE, EXEC, words=("今天", "几号"))
        feed(session, [rc] + ab.spoken_results(ACE, EXEC, "现在是周三。", tts) + [ab.show_status()])
        host.deliver()
        self.assertEqual(len(host.client.report_calls), 1)
        rid, body = host.client.report_calls[0]
        self.assertEqual(rid, host.client.process_calls[0]["request_id"])
        self.assertEqual(body["siri"]["transcript"], "今天几号")
        self.assertEqual(body["siri"]["reply_text"], "现在是周三。")
        self.assertEqual([base64.b64decode(p) for p in body["siri"]["audio"]["packets_base64"]], tts)
        self.assertEqual(body["siri"]["audio"]["sample_rate"], 48000)
        self.assertIn("apple_replied", body["times"])
        self.assertLessEqual(set(body), set(SAMPLES["_report_example"]))

    def test_error_view_is_not_reported_as_reply(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("siri_use")
        speak(session)
        host.deliver()
        feed(session, [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC) + [ab.show_status()])
        body = host.client.report_calls[0][1]
        self.assertNotIn("reply_text", body["siri"])
        self.assertIn("RunSiriKitExecutor", body["siri"]["summary"])

    def test_report_failure_does_not_change_playback(self) -> None:
        host, _, session = make()
        host.client.process_result = plan("siri_use")
        host.client.report_result = BrainError("report HTTP 503")
        speak(session)
        host.deliver()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC) + [ab.show_status()]
        self.assertEqual(feed(session, apple), apple)
        host.deliver()
        self.assertEqual(session.drain(), [])

    def test_no_report_without_process(self) -> None:
        host, _, session = make(devices=(ab.OTHER_ID,))
        speak(session)
        feed(session, [ab.result_candidate(ACE, EXEC), ab.show_status()])
        session.close()
        self.assertEqual(host.client.report_calls, [])


class StreamTests(unittest.TestCase):
    """Whole compressed streams through FlowBridge, as mitmproxy hands them over."""

    def _flow(self, devices: tuple[str, ...]):
        host, control, _ = make(devices=devices)
        host.control = control
        host.forgotten = []
        host.forget = host.forgotten.append
        flow = type("Flow", (), {"id": "flow-1"})()
        return host, FlowBridge(host, flow, "flow-1")

    def _request_stream(self) -> bytes:
        frames = [ab.load_assistant(), ab.start_speech(ACE), ab.update_audio(ACE),
                  ab.speech(ACE, USER_PACKETS[:2], 2), ab.finish_speech(ACE)]
        return AceStreamEncoder().encode(frames)

    def test_unlisted_device_stream_is_byte_identical(self) -> None:
        host, bridge = self._flow((ab.OTHER_ID,))
        bridge.request_chunk(self._request_stream())
        apple = AceStreamEncoder().encode([ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC))
        self.assertEqual(bridge.response_chunk(apple[:7]) + bridge.response_chunk(apple[7:]), apple)
        self.assertEqual(bridge.state, "raw")
        self.assertEqual(host.client.process_calls, [])

    def test_non_ace_reply_passes_through_unchanged(self) -> None:
        host, bridge = self._flow((ab.SPEECH_ID,))
        bridge.request_chunk(self._request_stream())
        body = b"HTTP error page, not an ACE stream"
        self.assertEqual(bridge.response_chunk(body[:5]) + bridge.response_chunk(body[5:]), body)
        self.assertEqual(bridge.state, "raw")

    def test_bridged_stream_is_reencoded_and_released_on_wake(self) -> None:
        host, bridge = self._flow((ab.SPEECH_ID,))
        host.client.process_result = plan("control_discard")
        request = self._request_stream()
        for offset in range(0, len(request), 9):  # frames split across chunks
            bridge.request_chunk(request[offset:offset + 9])
        self.assertEqual(len(host.client.process_calls), 1)
        apple_frames = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        apple = AceStreamEncoder().encode(apple_frames)
        decoder = AceStreamDecoder()
        out = decoder.feed(bridge.response_chunk(apple))
        self.assertEqual(out, [])
        host.deliver()
        out = decoder.feed(bridge.response_chunk(WAKE))
        self.assertEqual(out[0], apple_frames[0])
        self.assertNotIn("RunSiriKitExecutor", all_object_classes(out))
        self.assertIn("SpeechSynthesisStreamingEnd", all_object_classes(out))



class FakeLoop:
    def __init__(self) -> None:
        self.later: list[tuple[Any, tuple]] = []

    def call_soon_threadsafe(self, fn: Any, *args: Any) -> None:
        fn(*args)

    def call_later(self, delay: float, fn: Any, *args: Any) -> Any:
        self.later.append((fn, args))
        return type("Handle", (), {"cancel": lambda self: None})()


class FakeStreamControl:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def wake(self, flow: Any) -> None:
        self.sent.append(("wake", flow))

    def abort(self, flow: Any) -> None:
        self.sent.append(("abort", flow))


class HostTests(unittest.TestCase):
    """BridgeHost with its real flow bookkeeping; mitmproxy itself is replaced."""

    def _host(self, mode: str = "hold", send_request: bool = True):
        control = BridgeControl(BridgeConfig(mode=mode, devices=frozenset({ab.SPEECH_ID}), test_hold_ms=4000,
                                             brain_configured=True))
        host = BridgeHost(control, Settings())
        host._loop = FakeLoop()
        host.stream = FakeStreamControl()
        bridge = host.open(type("Flow", (), {"id": "flow-1"})())
        if send_request:
            bridge.request_chunk(AceStreamEncoder().encode(self._request()))
        return host, control, bridge

    @staticmethod
    def _request(load: Any = None) -> list[Any]:
        return [load or ab.load_assistant(), ab.start_speech(ACE), ab.update_audio(ACE),
                ab.speech(ACE, USER_PACKETS[:2], 2), ab.finish_speech(ACE)]

    def test_apple_bytes_before_load_assistant_wait_for_the_device(self) -> None:
        # Device test 2026-12-24 18:30:15: Apple's first bytes came before LoadAssistant was
        # handled and the connection was never bridged.
        host, control, bridge = self._host(mode="on", send_request=False)
        apple = AceStreamEncoder()
        self.assertEqual(bridge.response_chunk(apple.encode([ab.pong(1)])), b"")
        self.assertEqual(bridge.state, "pending")
        bridge.request_chunk(AceStreamEncoder().encode(self._request()))
        self.assertEqual([kind for kind, _ in host.stream.sent], ["wake"])
        decoder = AceStreamDecoder()
        self.assertEqual(decoder.feed(bridge.response_chunk(WAKE)), [ab.pong(1)])
        self.assertEqual(bridge.state, "rewrite")
        self.assertEqual(decoder.feed(bridge.response_chunk(apple.encode([ab.pong(2)]))), [ab.pong(2)])
        bridge.response_chunk(b"")
        self.assertFalse(bridge.response_open)

    def test_unlisted_device_gets_early_apple_bytes_unchanged(self) -> None:
        host, control, bridge = self._host(mode="on", send_request=False)
        apple = AceStreamEncoder()
        first, second = apple.encode([ab.pong(1)]), apple.encode([ab.pong(2)])
        self.assertEqual(bridge.response_chunk(first), b"")
        other = ab.load_assistant(ab.OTHER_ID, ab.OTHER_ID)
        bridge.request_chunk(AceStreamEncoder().encode(self._request(other)))
        self.assertEqual(bridge.response_chunk(WAKE), first)
        self.assertEqual(bridge.state, "raw")
        self.assertEqual(bridge.response_chunk(second), second)

    def test_early_apple_bytes_pass_unchanged_without_load_assistant(self) -> None:
        host, control, bridge = self._host(mode="on", send_request=False)
        first = AceStreamEncoder().encode([ab.pong(1)])
        bridge.response_chunk(first)
        fn, args = host._loop.later[-1]
        with self.assertLogs("homepod_proxy.bridge_host", "INFO"):
            fn(*args)  # the wait for LoadAssistant runs out
        self.assertEqual(bridge.response_chunk(WAKE), first)
        self.assertEqual(bridge.state, "raw")

    def test_early_apple_bytes_pass_unchanged_past_the_size_limit(self) -> None:
        host, control, bridge = self._host(mode="on", send_request=False)
        apple = AceStreamEncoder()
        first = apple.encode([ab.pong(1)])
        self.assertEqual(bridge.response_chunk(first), b"")
        big = b"x" * (DEVICE_WAIT_BYTES + 1)
        self.assertEqual(bridge.response_chunk(big), first + big)
        self.assertEqual(bridge.state, "raw")

    def test_early_bytes_that_are_not_ace_pass_unchanged_for_a_listed_device(self) -> None:
        host, control, bridge = self._host(mode="on", send_request=False)
        self.assertEqual(bridge.response_chunk(b"\xff" * 64), b"")
        bridge.request_chunk(AceStreamEncoder().encode(self._request()))
        with self.assertLogs("homepod_proxy.bridge_host", "WARNING"):
            self.assertEqual(bridge.response_chunk(WAKE), b"\xff" * 64)
        self.assertEqual(bridge.state, "raw")

    def test_early_apple_bytes_are_kept_when_the_stream_ends_first(self) -> None:
        host, control, bridge = self._host(mode="on", send_request=False)
        first = AceStreamEncoder().encode([ab.pong(1)])
        bridge.response_chunk(first)
        self.assertEqual(bridge.response_chunk(b""), first)

    def test_changing_wait_or_mode_keeps_the_held_turn_only_off_releases(self) -> None:
        # Device test 2026-12-24: each test_hold_ms change released the turn being held
        # after 31-227 ms ("reason=switched to hold").
        host, control, bridge = self._host()
        apple = [ab.result_candidate(ACE, EXEC)] + ab.home_control_results(ACE, EXEC)
        decoder = AceStreamDecoder()
        self.assertEqual(decoder.feed(bridge.response_chunk(AceStreamEncoder().encode(apple))), [])
        control.update({"test_hold_ms": 1000})
        control.update({"mode": "on"})
        control.update({"mode": "hold", "hold_ms": 3000})
        self.assertEqual(len(bridge.session.turn.held), len(apple))
        self.assertIsNone(bridge.session.turn.decision)
        control.update({"mode": "off"})
        self.assertEqual(decoder.feed(bridge.response_chunk(WAKE)), apple)

    def test_no_wake_after_apple_response_ended(self) -> None:
        # Device test 2026-12-24: a wake queued at session end reached mitmproxy's finished
        # stream and crashed the connection handler.
        host, control, bridge = self._host()
        bridge.response_chunk(AceStreamEncoder().encode([ab.result_candidate(ACE, EXEC)]))
        host.stream.sent.clear()
        bridge.response_chunk(b"")
        control.update({"mode": "off"})
        self.assertEqual(host.stream.sent, [])

    def test_internal_error_closes_the_connection(self) -> None:
        host, control, bridge = self._host()
        encoder = AceStreamEncoder()
        bridge.response_chunk(encoder.encode([ab.pong(1)]))

        def broken(frame: Any) -> None:
            raise RuntimeError("bug")

        bridge.session.on_response_frame = broken
        with self.assertLogs("homepod_proxy.bridge_host", "ERROR"):
            self.assertEqual(bridge.response_chunk(encoder.encode([ab.result_candidate(ACE, EXEC)])), b"")
        self.assertEqual([kind for kind, _ in host.stream.sent], ["abort"])
        self.assertEqual(bridge.response_chunk(encoder.encode(ab.home_control_results(ACE, EXEC))), b"")

    def test_unreadable_apple_stream_closes_the_connection(self) -> None:
        host, control, bridge = self._host()
        bridge.response_chunk(AceStreamEncoder().encode([ab.pong(1)]))
        with self.assertLogs("homepod_proxy.bridge_host", "ERROR"):
            self.assertEqual(bridge.response_chunk(b"\xff" * 64), b"")
        self.assertEqual([kind for kind, _ in host.stream.sent], ["abort"])


if __name__ == "__main__":
    unittest.main()
