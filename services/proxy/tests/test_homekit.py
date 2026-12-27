"""homepod_control plans: the HomePod carries out the lights itself from recorded templates.
Guards that Apple's reply (and its own action) is dropped only when every item has a
template, and that the built turn keeps the callback graph of Apple's real home replies."""

import base64
import tempfile
import unittest
from pathlib import Path
from typing import Any

from bridge_fakes import ACE, EXEC, feed, make, speak  # noqa: E402

import ace_builders as ab  # noqa: E402
from homepod_proxy.homekit import (  # noqa: E402
    TEMPLATES,
    TEMPLATES_PATH,
    configure_templates_file,
    save_template,
)

APPLE_TTS = [b"\x01apple" + bytes([i]) for i in range(4)]


def home_plan(items: Any, apple_reply: str = "discard") -> dict[str, Any]:
    return {"apple_reply": apple_reply, "mode": "homepod_control", "text": "好的", "audio": None,
            "homekit": items}


def objects(frames: list) -> list[dict[str, Any]]:
    out = []
    for frame in frames:
        obj = ab.decode(frame) or {}
        out.append(obj)
        out += [o for o in obj.get("objects", []) if isinstance(o, dict)]
    return out


def by_class(frames: list, cls: str) -> list[dict[str, Any]]:
    return [o for o in objects(frames) if o.get("$class") == cls]


def refs(obj: dict[str, Any], code: int) -> list[str]:
    return [r for cb in obj["callbacks"] if cb["code"] == code for r in cb["commandReferences"]]


class HomeControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        configure_templates_file(Path(self.tmp.name) / "templates.json")
        for name, action, payload in (
            ("客厅灯", "on", [b"living-on-primary", b"living-on-alt"]),
            ("客厅灯", "off", [b"living-off-primary"]),
            ("卧室灯", "on", [b"bedroom-on-primary"]),
            ("卧室灯", "off", [b"bedroom-off-primary"]),
        ):
            save_template(name, action, [base64.b64encode(p).decode("ascii") for p in payload])

    def tearDown(self) -> None:
        configure_templates_file(TEMPLATES_PATH)
        self.tmp.cleanup()

    def _run(self, items: Any, apple: list | None = None, apple_reply: str = "discard"):
        host, _, session = make(stream=True)
        speak(session)
        channel = host.stream.channels[0]
        rc = ab.result_candidate(ACE, EXEC)
        apple = [rc] + (apple if apple is not None else ab.home_control_results(ACE, EXEC))
        self.assertEqual(feed(session, apple), [])
        channel.sink.on_plan(home_plan(items, apple_reply))
        status = ab.show_status()
        return session.drain() + feed(session, [status]), apple + [status]

    def test_each_template_builds_apples_home_turn(self) -> None:
        for name, action in list(TEMPLATES):
            with self.subTest(name=name, action=action):
                out, apple = self._run([{"name": name, "action": action}])
                self.assertEqual(ab.classes(out), [
                    "ResultCandidate", "AceDomainSignal", "SiriKitPluginSignal", "AddResultObjects",
                    "AddResultObjects", "AddResultObjects", "VoiceIdentificationSignal", "ShowRequestHandlingStatus"])
                ours = {o.get("aceId") for o in objects(out)}
                self.assertFalse(ours & {"DS", "PS", "ARO1", "ARO2", "ARO3", "EXEC", "ERRVIEW", "W", "RQ", "SRHS"})
                self.assertEqual(by_class(out, "ShowRequestHandlingStatus")[0]["executionInputSystem"], "NLV3")
                domain, plugin = by_class(out, "AceDomainSignal")[0], by_class(out, "SiriKitPluginSignal")[0]
                self.assertEqual((domain["domain"], domain["refId"]), ("HOME_AUTOMATION", ACE))
                self.assertEqual(plugin["bundleIdentifier"], "com.apple.siri.HomeAutomationFlowDelegatePlugin")
                [executor] = by_class(out, "RunSiriKitExecutor")
                parses = TEMPLATES[(name, action)]
                self.assertEqual(executor["parse"]["nlv3Parse"]["data"], parses[0])
                self.assertEqual([p["data"] for p in executor["parse"]["nlv3ParseWithAlternatives"]], list(parses))
                self.assertEqual(executor["turnId"], "TURN-1")
                self.assertNotIn("identifiedUserMeCard", executor)
                self.assertNotIn("executionDeviceAssistantId", executor["remoteExecution"])
                [execute] = by_class(out, "ExecuteCallbacks")
                [recognized] = by_class(out, "SpeechRecognized")
                [wait] = by_class(out, "WaitForCommands")
                [completed] = by_class(out, "RequestCompleted")
                [view] = by_class(out, "AddViews")
                [clear] = by_class(out, "SiriKitClearContext")
                self.assertEqual(execute["aceId"], EXEC)
                self.assertEqual(refs(execute, 0), [recognized["aceId"], wait["aceId"]])
                self.assertEqual(recognized["recognition"], ab.decode(apple[0])["recognition"])
                self.assertEqual(wait["commandAceIds"], [recognized["aceId"]])
                self.assertEqual(refs(wait, 0), [completed["aceId"]])
                self.assertEqual(refs(completed, 0), [executor["aceId"]])
                self.assertEqual(completed["turnId"], "TURN-1")
                self.assertEqual(refs(executor, 0), [completed["aceId"]])
                self.assertEqual(refs(executor, -1), [view["aceId"], clear["aceId"]])
                self.assertEqual(view["dialogPhase"], "Error")
                self.assertEqual(refs(view, -1), [completed["aceId"]])
                self.assertEqual(by_class(out, "ShowRequestHandlingStatus")[0]["domain"], "homeAutomation")

    def test_apples_spoken_non_home_reply_is_replaced_too(self) -> None:
        apple = ab.spoken_results(ACE, EXEC, "我找不到这个设备。", APPLE_TTS)
        out, _ = self._run([{"name": "客厅灯", "action": "on"}], apple)
        names = [o.get("$class") for o in objects(out)]
        for apple_only in ("PreSynthesizeTTS", "SpeechSynthesisStreamingBegin", "SpeechSynthesisStreamingChunk"):
            self.assertNotIn(apple_only, names)
        self.assertEqual(len(by_class(out, "RunSiriKitExecutor")), 1)
        self.assertIn("ShowRequestHandlingStatus", names)

    def test_status_goes_out_at_turn_end_when_apple_sends_none(self) -> None:
        host, _, session = make(stream=True)
        speak(session)
        feed(session, [ab.result_candidate(ACE, EXEC)])
        host.stream.channels[0].sink.on_plan(home_plan([{"name": "卧室灯", "action": "on"}]))
        session.drain()
        session.close()
        self.assertEqual(ab.classes(session.drain()), ["ShowRequestHandlingStatus"])

    def test_several_items_run_one_after_another(self) -> None:
        out, _ = self._run([{"name": "客厅灯", "action": "on"}, {"name": "卧室灯", "action": "off"}])
        first, second = by_class(out, "RunSiriKitExecutor")
        [completed] = by_class(out, "RequestCompleted")
        self.assertEqual(first["parse"]["nlv3Parse"]["data"], TEMPLATES[("客厅灯", "on")][0])
        self.assertEqual(second["parse"]["nlv3Parse"]["data"], TEMPLATES[("卧室灯", "off")][0])
        self.assertEqual(refs(completed, 0), [first["aceId"]])
        self.assertEqual(refs(first, 0), [second["aceId"]])
        self.assertEqual(refs(second, 0), [completed["aceId"]])

    def test_apples_reply_passes_when_any_item_cannot_be_built(self) -> None:
        cases = {
            "no template": [{"name": "客厅灯", "action": "on"}, {"name": "书房灯", "action": "on"}],
            "empty": [],
            "bad action": [{"name": "客厅灯", "action": "toggle"}],
            "no list": None,
        }
        for label, items in cases.items():
            with self.subTest(label):
                with self.assertLogs("homepod_proxy.bridge", "WARNING") as logs:
                    out, apple = self._run(items)
                self.assertEqual(out, apple)
                self.assertIn("Apple's reply passes", logs.output[0])
        with self.assertLogs("homepod_proxy.bridge", "WARNING"):
            out, apple = self._run([{"name": "客厅灯", "action": "on"}], apple_reply="use")
        self.assertEqual(out, apple)


if __name__ == "__main__":
    unittest.main()
