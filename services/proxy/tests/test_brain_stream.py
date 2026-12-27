"""The /v1/stream WebSocket client against a local scripted service: message shapes the
voice service expects (start/audio/end/cancel), reading plan/audio/done/error, and that a
failed or dropped connection is never reopened (a resubmitted turn repeats device actions)."""

import asyncio
import base64
import json
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools" / "replay"))

from fake_brain import FakeBrain  # noqa: E402
from homepod_proxy.brain_client import BrainClient, BrainError  # noqa: E402
from homepod_proxy.brain_stream import StreamTransport  # noqa: E402
from homepod_proxy.brain_transport import TurnMeta  # noqa: E402

SAMPLES = json.loads((ROOT / "tests" / "fixtures" / "brain_samples.json").read_text("utf-8"))
SPEECH = [b"\x48" + bytes([i]) * 10 for i in range(5)]
TOKEN = "stream-test-token"


class Sink:
    def __init__(self) -> None:
        self.plan: Any = None
        self.audio: list[list[bytes]] = []
        self.listen_after: list[bool | None] = []
        self.end: bool | None = None
        self.settled = asyncio.Event()

    def on_plan(self, result: Any) -> None:
        self.plan = result
        if isinstance(result, BaseException):
            self.settled.set()

    def on_audio(self, packets: list[bytes], listen_after: bool | None = None) -> None:
        self.audio.append(packets)
        self.listen_after.append(listen_after)

    def on_end(self, complete: bool) -> None:
        self.end = complete
        self.settled.set()


class StreamClientTests(unittest.TestCase):
    def _serve(self, step: dict[str, Any]) -> FakeBrain:
        brain = FakeBrain(stream_script=[step])
        threading.Thread(target=brain.serve_forever, daemon=True).start()
        self.addCleanup(brain.server_close)
        self.addCleanup(brain.shutdown)
        return brain

    def _turn(self, url: str, finish: bool = True, cancel_after: float | None = None) -> Sink:
        async def main() -> Sink:
            loop = asyncio.get_running_loop()
            client = BrainClient(url, TOKEN, 2.0)
            transport = StreamTransport(url, TOKEN, 2.0, client, None, loop, lambda fn: fn())
            sink = Sink()
            meta = TurnMeta("req-1", "flow-1", "zh-CN", None, follow_up=True, device="DEVICE-1")
            channel = transport.open_turn(meta, sink)
            channel.send_audio(SPEECH[:2])  # gathered while connecting: goes with start
            await asyncio.sleep(0.2)
            channel.send_audio(SPEECH[2:])
            if cancel_after is not None:
                await asyncio.sleep(cancel_after)
                channel.cancel()
                await asyncio.sleep(0.3)
                return sink
            if finish:
                channel.finish({"speech_end": 5})
            await asyncio.wait_for(sink.settled.wait(), 5)
            await asyncio.sleep(0.1)
            return sink

        return asyncio.run(main())

    def test_messages_and_streamed_reply(self) -> None:
        plan = SAMPLES["control_discard"]
        brain = self._serve({"plan": plan, "batch": 1, "gap": 0.05, "first_audio": {"listen_after": True}})
        sink = self._turn(brain.url)
        call = brain.stream_calls[0]
        self.assertEqual(call["authorization"], f"Bearer {TOKEN}")
        start, early, audio, end = call["messages"]
        self.assertEqual(start["type"], "start")
        self.assertEqual(start["request_id"], "req-1")
        self.assertEqual(start["session_id"], "flow-1")
        self.assertIsInstance(start["timestamp"], str)
        self.assertIs(start["follow_up"], True)
        self.assertEqual(start["context"], {"device": "DEVICE-1"})
        # The service takes packets only from audio messages: start carries the format alone.
        self.assertEqual(start["audio"], {"encoding": "opus", "sample_rate": 16000, "channels": 1})
        self.assertEqual((early["type"], audio["type"]), ("audio", "audio"))
        self.assertEqual([base64.b64decode(p) for p in early["packets_base64"]], SPEECH[:2])
        self.assertEqual([base64.b64decode(p) for p in audio["packets_base64"]], SPEECH[2:])
        self.assertEqual(end, {"type": "end", "times": {"speech_end": 5}})
        self.assertEqual(sink.plan["apple_reply"], "discard")
        self.assertNotIn("packets_base64", sink.plan["audio"])
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        self.assertEqual([p for batch in sink.audio for p in batch], want)
        self.assertEqual(len(sink.audio), len(want))
        self.assertEqual(sink.listen_after, [True] + [None] * (len(want) - 1))
        self.assertTrue(sink.end)

    def test_speech_during_a_slow_handshake_is_all_sent_in_order(self) -> None:
        # Incident 2026-12-24: packets that arrived before the WebSocket was up went only
        # into start, which the service ignores; it heard just the end of each sentence.
        brain = self._serve({"plan": SAMPLES["control_discard"], "handshake_delay": 1.2})
        batches = [[b"\x48" + bytes([i, j]) * 8 for j in range(2)] for i in range(6)]

        async def main() -> Sink:
            loop = asyncio.get_running_loop()
            client = BrainClient(brain.url, TOKEN, 3.0)
            transport = StreamTransport(brain.url, TOKEN, 3.0, client, None, loop, lambda fn: fn())
            sink = Sink()
            channel = transport.open_turn(TurnMeta("req-2", "flow-1", "zh-CN", None), sink)
            for batch in batches[:5]:  # all while the handshake is still pending
                channel.send_audio(batch)
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.6)
            channel.send_audio(batches[5])
            channel.finish({})
            await asyncio.wait_for(sink.settled.wait(), 5)
            return sink

        asyncio.run(main())
        messages = brain.stream_calls[0]["messages"]
        self.assertEqual([m["type"] for m in messages], ["start"] + ["audio"] * 6 + ["end"])
        self.assertNotIn("packets_base64", messages[0]["audio"])
        sent = [base64.b64decode(p) for m in messages[1:-1] for p in m["packets_base64"]]
        self.assertEqual(sent, [p for batch in batches for p in batch])

    def test_error_before_plan_is_a_failure(self) -> None:
        brain = self._serve({"error": "asr_failed"})
        sink = self._turn(brain.url)
        self.assertIsInstance(sink.plan, BrainError)
        self.assertIn("asr_failed", str(sink.plan))
        self.assertEqual(len(brain.stream_calls), 1)

    def test_rejected_handshake_is_not_retried(self) -> None:
        brain = self._serve({"reject": 401})
        sink = self._turn(brain.url)
        self.assertIsInstance(sink.plan, BrainError)
        self.assertIn("401", str(sink.plan))
        self.assertEqual(len(brain.stream_calls), 1)

    def test_closed_before_plan_is_a_failure(self) -> None:
        brain = self._serve({"close_before_plan": True})
        sink = self._turn(brain.url)
        self.assertIsInstance(sink.plan, BrainError)
        self.assertEqual(len(brain.stream_calls), 1)

    def test_dropped_after_plan_cuts_the_audio_off(self) -> None:
        brain = self._serve({"plan": SAMPLES["control_discard"], "batch": 2, "cut_after": 2})
        sink = self._turn(brain.url)
        self.assertIsInstance(sink.plan, dict)
        self.assertEqual(sum(len(b) for b in sink.audio), 2)
        self.assertIs(sink.end, False)
        self.assertEqual(len(brain.stream_calls), 1)

    def test_cancel_before_plan_tells_the_service(self) -> None:
        brain = self._serve({"plan": SAMPLES["control_discard"]})
        sink = self._turn(brain.url, finish=False, cancel_after=0.2)
        self.assertIsNone(sink.plan)
        self.assertEqual(brain.stream_calls[0]["messages"][-1], {"type": "cancel"})
        self.assertTrue(brain.stream_calls[0]["canceled"])
        self.assertFalse(brain.stream_calls[0]["plan_sent"])

    def test_unreachable_service_is_a_failure(self) -> None:
        brain = self._serve({})
        url = brain.url
        brain.shutdown()
        brain.server_close()
        brain.shutdown = brain.server_close = lambda: None
        sink = self._turn(url)
        self.assertIsInstance(sink.plan, BrainError)


if __name__ == "__main__":
    unittest.main()
