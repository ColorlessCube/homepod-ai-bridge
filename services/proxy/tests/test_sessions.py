import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from homepod_proxy.ace import AceStreamEncoder, Frame, plist_frame  # noqa: E402
from homepod_proxy.sessions import SessionStore  # noqa: E402


class SessionStoreTests(unittest.TestCase):
    def test_request_and_response_frames_are_exposed(self) -> None:
        store = SessionStore(max_sessions=2, max_events=20, max_event_bytes=100000)
        store.create("s1", "guzzoni.apple.com", "/ace", "10.0.0.2:1234")
        req_encoder = AceStreamEncoder()
        req_stream = req_encoder.encode(
            [
                Frame(3, 1),
                Frame(2, 0, plist_frame({"$class": "LoadAssistant"})[5:]),
            ]
        )
        response_plist = plist_frame({"$class": "ResultCandidate", "text": "hello"})
        resp_stream = AceStreamEncoder().encode(
            [Frame(2, len(response_plist) - 5, response_plist[5:])]
        )
        for offset in range(0, len(req_stream), 5):
            store.feed("s1", "request", req_stream[offset : offset + 5])
        store.feed("s1", "response", resp_stream)

        summary = store.summary("s1")
        assert summary is not None
        self.assertEqual(summary["request_frames"], 2)
        self.assertEqual(summary["response_frames"], 1)
        self.assertEqual(summary["classes"], {"LoadAssistant": 1, "ResultCandidate": 1})
        self.assertIsNone(summary["error"])

        result = store.events("s1", direction="response")
        assert result is not None
        _, total, events = result
        self.assertEqual(total, 1)
        self.assertEqual(events[0]["plist"]["$class"], "ResultCandidate")

        result = store.events("s1", frame_type=3)
        assert result is not None
        self.assertEqual(result[1], 1)

    def test_old_sessions_evicted_when_limit_reached(self) -> None:
        store = SessionStore(max_sessions=2)
        store.create("a", "h", "/ace", "c")
        store.create("b", "h", "/ace", "c")
        store.create("c", "h", "/ace", "c")
        self.assertIsNone(store.summary("a"))
        assert store.summary("c") is not None

    def test_bad_stream_records_error_without_raising_from_feed(self) -> None:
        store = SessionStore()
        store.create("bad", "h", "/ace", "c")
        store.feed("bad", "request", b"not-ace-stream")
        summary = store.summary("bad")
        assert summary is not None
        self.assertIsNotNone(summary["error"])
        self.assertIn("magic", summary["error"])

    def test_truncation_is_flagged(self) -> None:
        store = SessionStore(max_events=1, max_event_bytes=100000)
        store.create("t", "h", "/ace", "c")
        stream = AceStreamEncoder().encode([Frame(3, 1), Frame(3, 2)])
        store.feed("t", "request", stream)
        summary = store.summary("t")
        assert summary is not None
        self.assertTrue(summary["truncated"])
        self.assertEqual(summary["events_total"], 2)
        self.assertEqual(summary["events_retained"], 1)


if __name__ == "__main__":
    unittest.main()
