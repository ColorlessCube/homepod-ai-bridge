"""Voice-service HTTP contract: each call is sent exactly once (a resend repeats device
actions), failures surface as BrainError for fail-open, and recorded plans parse."""

import json
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from homepod_proxy.brain_client import BrainClient, BrainError, parse_plan  # noqa: E402

SAMPLES = json.loads((ROOT / "tests" / "fixtures" / "brain_samples.json").read_text("utf-8"))


class _Service(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour
        self.requests: list[tuple[str, dict, str]] = []
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: _Service

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body, self.headers.get("Authorization", "")))
        behaviour = self.server.behaviour
        if behaviour == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            self.connection.close()
            return
        if behaviour == "slow":
            threading.Event().wait(1.0)
        status, payload = {
            "ok": (200, json.dumps(SAMPLES["control_discard"]).encode()),
            "slow": (200, b"{}"),
            "401": (401, b'{"error": {"code": "unauthorized", "message": "bad token"}}'),
            "400": (400, b'{"error": {"code": "bad_request", "message": "bad"}}'),
            "404": (404, b'{"error": {"code": "not_found", "message": "unknown"}}'),
            "garbage": (200, b"<html>"),
            "redirect": (307, b""),
        }[behaviour]
        self.send_response(status)
        if behaviour == "redirect":
            self.send_header("Location", "/v1/process")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class BrainClientTests(unittest.TestCase):
    def _client(self, behaviour: str, timeout: float = 2.0) -> tuple[BrainClient, _Service]:
        service = _Service(behaviour)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        return BrainClient(f"http://127.0.0.1:{service.server_address[1]}", "tok", timeout), service

    def test_process_success_sends_bearer_token_once(self) -> None:
        client, service = self._client("ok")
        result = client.process({"request_id": "r1"})
        self.assertEqual(result["apple_reply"], "discard")
        self.assertEqual(service.requests, [("/v1/process", {"request_id": "r1"}, "Bearer tok")])

    def test_failures_raise_and_are_not_retried(self) -> None:
        for behaviour in ("401", "400", "garbage", "redirect", "reset"):
            with self.subTest(behaviour=behaviour):
                client, service = self._client(behaviour)
                with self.assertRaises(BrainError):
                    client.process({"request_id": "r1"})
                self.assertEqual(len(service.requests), 1)

    def test_timeout_raises_without_retry(self) -> None:
        client, service = self._client("slow", timeout=0.2)
        with self.assertRaises(BrainError):
            client.process({"request_id": "r1"})
        self.assertEqual(len(service.requests), 1)

    def test_unreachable_service_raises(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaises(BrainError):
            BrainClient(f"http://127.0.0.1:{port}", "tok", 0.5).process({})

    def test_report_path_and_unknown_request(self) -> None:
        client, service = self._client("404")
        self.assertIsNone(client.report("a/b", {"siri": {}}))
        self.assertEqual(service.requests[0][0], "/v1/requests/a%2Fb")


class PlanTests(unittest.TestCase):
    def test_recorded_plans_parse(self) -> None:
        control = parse_plan(SAMPLES["control_discard"])
        self.assertEqual((control.apple_reply, control.mode, control.text), ("discard", "own_reply_own_tts", "已经打开厨房灯。"))
        self.assertEqual(len(control.packets), 4)  # pre_skip 312 < one packet: nothing dropped
        use = parse_plan(SAMPLES["question_use"])
        self.assertEqual((use.apple_reply, use.packets), ("use", None))
        self.assertEqual(parse_plan(SAMPLES["siri_report"]).apple_reply, "use")

    def test_unusable_audio_is_ignored(self) -> None:
        for change in ({"sample_rate": 24000}, {"channels": 2}, {"packets_base64": ["***"]}, {"codec": "mp3"}):
            with self.subTest(change=change):
                payload = json.loads(json.dumps(SAMPLES["control_discard"]))
                payload["audio"].update(change)
                self.assertIsNone(parse_plan(payload).packets)

    def test_whole_packet_pre_skip_is_dropped(self) -> None:
        payload = json.loads(json.dumps(SAMPLES["control_discard"]))
        payload["audio"]["pre_skip"] = 1920
        self.assertEqual(len(parse_plan(payload).packets), 2)

    def test_unknown_values_are_rejected(self) -> None:
        for change in ({"apple_reply": "maybe"}, {"mode": "other"}, {"text": 5}):
            with self.subTest(change=change):
                payload = dict(SAMPLES["siri_use"], **change)
                with self.assertRaises(BrainError):
                    parse_plan(payload)


if __name__ == "__main__":
    unittest.main()
