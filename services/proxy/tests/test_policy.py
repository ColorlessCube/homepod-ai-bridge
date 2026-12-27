import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from homepod_proxy.policy import PolicyError, PolicyStore  # noqa: E402


class DefaultPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        candidate = ROOT / "config" / "policy.json"
        if not candidate.is_file():
            candidate = REPO_ROOT / "config" / "policy.json"
        self.store = PolicyStore(candidate)
        self.store.load()

    def test_siri_hosts_are_intercepted(self) -> None:
        for host in (
            "guzzoni.apple.com",
            "guzzoni-apple-com.v.aaplimg.com",
            "GUZZONI.APPLE.COM.",
        ):
            decision = self.store.match(host)
            self.assertEqual(decision.action, "intercept", host)
            self.assertEqual(decision.tls, "boringfail", host)
            self.assertEqual(decision.protocol, "ace", host)

    def test_update_hosts_are_blocked(self) -> None:
        for host in (
            "gdmf.apple.com",
            "gdmf.v.aaplimg.com",
            "gdmf-ados.apple.com",
            "mesu.apple.com",
            "mesu-lb.apple.com.akadns.net",
            "updates.cdn-apple.com",
            "updates-http.cdn-apple.com",
            "gg.apple.com",
            "gs.apple.com",
            "gsra.apple.com",
            "appldnld.apple.com",
        ):
            self.assertEqual(self.store.match(host).action, "block", host)

    def test_unrelated_hosts_default_to_passthrough(self) -> None:
        for host in (
            "gsa.apple.com",
            "gsas.apple.com",
            "pancake.apple.com",
            "dejavu.apple.com",
            "example.com",
        ):
            decision = self.store.match(host)
            self.assertEqual(decision.action, "passthrough", host)
            self.assertIsNone(decision.tls)
            self.assertIsNone(decision.protocol)


class PolicyMutationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "policy.json"
        self.store = PolicyStore(self.path)
        self.base = {
            "version": 1,
            "default": {"action": "passthrough"},
            "rules": [
                {
                    "name": "custom",
                    "host": "^example\\.com$",
                    "action": "intercept",
                    "tls": "mitmproxy",
                    "protocol": "http",
                }
            ],
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_replace_writes_file_and_takes_effect(self) -> None:
        self.store.replace(self.base)
        self.assertEqual(self.store.match("example.com").action, "intercept")
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, self.base)
        second = PolicyStore(self.path)
        second.load()
        self.assertEqual(second.match("example.com").tls, "mitmproxy")

    def test_invalid_regex_rejected_without_changing_store(self) -> None:
        self.store.replace(self.base)
        bad = json.loads(json.dumps(self.base))
        bad["rules"][0]["host"] = "["
        with self.assertRaises(PolicyError):
            self.store.replace(bad)
        self.assertEqual(self.store.match("example.com").action, "intercept")

    def test_non_intercept_rejects_tls_and_protocol(self) -> None:
        bad = {
            "version": 1,
            "default": {"action": "passthrough"},
            "rules": [
                {
                    "host": "^x$",
                    "action": "block",
                    "tls": "boringfail",
                }
            ],
        }
        with self.assertRaises(PolicyError):
            self.store.replace(bad)

    def test_default_intercept_is_rejected(self) -> None:
        bad = {"version": 1, "default": {"action": "intercept"}, "rules": []}
        with self.assertRaises(PolicyError):
            self.store.replace(bad)


if __name__ == "__main__":
    unittest.main()
