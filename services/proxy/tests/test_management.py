import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from homepod_proxy.ace import AceStreamEncoder, Frame, plist_frame  # noqa: E402
from homepod_proxy.config import Settings  # noqa: E402
from homepod_proxy.management import ApiServer  # noqa: E402
from homepod_proxy.policy import PolicyStore  # noqa: E402
from homepod_proxy.sessions import SessionStore  # noqa: E402


class ManagementApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.policy_file = Path(self.tmp.name) / "policy.json"
        self.policy_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "default": {"action": "passthrough"},
                    "rules": [],
                }
            ),
            encoding="utf-8",
        )
        self.policy = PolicyStore(self.policy_file)
        self.policy.load()
        self.sessions = SessionStore()
        self.settings = Settings(
            policy_file=str(self.policy_file),
            mgmt_token="secret",
        )
        self.server = ApiServer(
            ("127.0.0.1", 0), self.policy, self.sessions, self.settings
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        *,
        data: object | None = None,
        token: str | None = "secret",
    ) -> tuple[int, dict]:
        body = None if data is None else json.dumps(data).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_healthz_is_public(self) -> None:
        status, payload = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")

    def test_policy_requires_token(self) -> None:
        status, _ = self.request("GET", "/v1/policy", token=None)
        self.assertEqual(status, 401)
        status, payload = self.request("GET", "/v1/policy")
        self.assertEqual(status, 200)
        self.assertEqual(payload["rules"], [])

    def test_bridge_defaults_off_and_switches_at_runtime(self) -> None:
        status, _ = self.request("GET", "/v1/bridge", token=None)
        self.assertEqual(status, 401)
        status, payload = self.request("GET", "/v1/bridge")
        self.assertEqual((status, payload["mode"], payload["effective_mode"]), (200, "off", "off"))
        device = "605E59D7-0000-0000-0000-000000000000"
        status, payload = self.request("PUT", "/v1/bridge", data={"mode": "hold", "devices": [device], "test_hold_ms": 1000})
        self.assertEqual((status, payload["mode"], payload["test_hold_ms"]), (200, "hold", 1000))
        self.assertNotIn(device, json.dumps(payload))  # identifiers are masked
        status, payload = self.request("PUT", "/v1/bridge", data={"mode": "on"})
        self.assertEqual(payload["effective_mode"], "off")  # no voice service configured
        for bad in ({"mode": "maybe"}, {"hold_ms": 99999}, {"devices": "x"}, {"other": 1}):
            status, _ = self.request("PUT", "/v1/bridge", data=bad)
            self.assertEqual(status, 400)
        status, payload = self.request("PUT", "/v1/bridge", data={"mode": "off"})
        self.assertEqual(payload["mode"], "off")

    def test_put_policy_updates_store_and_file(self) -> None:
        policy = {
            "version": 1,
            "default": {"action": "passthrough"},
            "rules": [{"host": "^blocked\\.example$", "action": "block"}],
        }
        status, payload = self.request("PUT", "/v1/policy", data=policy)
        self.assertEqual(status, 200)
        self.assertEqual(payload["rules"][0]["action"], "block")
        self.assertEqual(self.policy.match("blocked.example").action, "block")
        saved = json.loads(self.policy_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["rules"][0]["host"], "^blocked\\.example$")

    def test_sessions_endpoint_returns_decoded_events(self) -> None:
        self.sessions.create("flow1", "guzzoni.apple.com", "/ace", "client")
        plist = plist_frame({"$class": "ResultCandidate", "text": "hi"})
        stream = AceStreamEncoder().encode(
            [Frame(2, len(plist) - 5, plist[5:]), Frame(3, 7)]
        )
        self.sessions.feed("flow1", "response", stream)
        status, payload = self.request("GET", "/v1/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["sessions"][0]["id"], "flow1")
        status, payload = self.request("GET", "/v1/sessions/flow1/events")
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["events"][0]["plist"]["$class"], "ResultCandidate")
        status, payload = self.request("GET", "/v1/sessions/flow1/events?type=3")
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 1)

    def test_device_discovery_allow_all_and_persistence(self) -> None:
        state_file = Path(self.tmp.name) / "bridge.json"
        from homepod_proxy.bridge_control import BridgeControl

        control = BridgeControl.from_settings(
            Settings(
                policy_file=str(self.policy_file),
                bridge_state_file=str(state_file),
                brain_url="http://brain:8790",
                brain_token="tok",
            )
        )
        control.record_device("DEV-AAA-1111", "AST-AAA-1111", client="192.168.1.50:5555", host="guzzoni.apple.com")
        self.assertFalse(control.config().device_matches("DEV-AAA-1111", None))
        control.update({"mode": "on", "allow_all": True})
        self.assertTrue(control.config().device_matches("DEV-AAA-1111", None))
        control.set_device_label("DEV-AAA-1111", "客厅 HomePod")
        # Reload from persisted file and verify settings survived.
        reloaded = BridgeControl.from_settings(
            Settings(
                policy_file=str(self.policy_file),
                bridge_state_file=str(state_file),
                brain_url="http://brain:8790",
                brain_token="tok",
            )
        )
        self.assertEqual(reloaded.config().mode, "on")
        self.assertTrue(reloaded.config().allow_all)
        view = reloaded.devices_view()
        self.assertEqual(view["devices"][0]["label"], "客厅 HomePod")
        self.assertTrue(view["devices"][0]["bridged"])


if __name__ == "__main__":
    unittest.main()


class StaticUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.web = root / "web"
        (self.web / "assets").mkdir(parents=True)
        (self.web / "index.html").write_text(
            '<!doctype html><meta name="hp-default-mode" content="live">',
            encoding="utf-8",
        )
        (self.web / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
        (root / "secret.txt").write_text("do not expose", encoding="utf-8")
        policy_file = root / "policy.json"
        policy_file.write_text(
            json.dumps({"version": 1, "default": {"action": "passthrough"}, "rules": []}),
            encoding="utf-8",
        )
        policy = PolicyStore(policy_file)
        policy.load()
        self.server = ApiServer(
            ("127.0.0.1", 0),
            policy,
            SessionStore(),
            Settings(policy_file=str(policy_file), web_dir=str(self.web)),
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def get(self, path: str) -> tuple[int, str, str]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, response.headers.get("Content-Type", ""), response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.headers.get("Content-Type", ""), error.read().decode("utf-8")

    def test_serves_index_and_assets_without_token(self) -> None:
        status, ctype, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("hp-default-mode", body)
        status, ctype, body = self.get("/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", ctype)
        self.assertEqual(body, "console.log('ok')")

    def test_spa_fallback_and_missing_assets(self) -> None:
        status, _, body = self.get("/routes/anything")
        self.assertEqual(status, 200)
        self.assertIn("hp-default-mode", body)
        status, _, _ = self.get("/assets/missing.js")
        self.assertEqual(status, 404)

    def test_does_not_escape_web_root(self) -> None:
        for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/..%2fsecret.txt"):
            status, _, body = self.get(path)
            self.assertNotIn("do not expose", body, path)
            self.assertIn(status, (200, 404), path)

    def test_api_still_requires_auth_and_returns_json(self) -> None:
        status, ctype, body = self.get("/v1/policy")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        self.assertIn('"rules"', body)
