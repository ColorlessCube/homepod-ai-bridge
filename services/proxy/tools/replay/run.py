"""Replay a captured HomePod ACE session through a real mitmdump running the proxy addon.

Starts, on temporary loopback ports: a fake Apple server (replays the capture's responses),
a fake voice service (scripted plans, over HTTP or the /v1/stream WebSocket) or the real one, mitmdump with this repository's
addon and a temporary policy, then a fake HomePod that sends the capture's requests.
Checks what the HomePod side received for the chosen scenario. Touches nothing else.

    PYTHONPATH=src python3 tools/replay/run.py --mitmdump /path/to/mitmdump --scenario discard
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ace_peers import Capture, FakeAppleServer, FakeHomePod  # noqa: E402
from fake_brain import FakeBrain  # noqa: E402
from homepod_proxy.ace import parse_audio_packets, parse_speech_packets  # noqa: E402
from homepod_proxy.homekit import TEMPLATES  # noqa: E402

SILENCE_PACKET = base64.b64encode(b"\xf8\xff\xfe").decode()  # 20 ms of Opus silence

DEFAULT_CAPTURE = ROOT / "data" / "live_capture" / "9981c918-3da3-4867-884c-521172f3e8eb.events.json"
SAMPLES = ROOT / "data" / "brain_contract"
FIXTURES = ROOT / "tests" / "fixtures" / "brain_samples.json"


def load_plan(name: str) -> dict[str, Any]:
    full = {"control": "1-控制设备-返回.json", "answer": "3-自己回答-返回.json", "use": "4-问题-返回.json"}
    path = SAMPLES / full[name]
    if path.exists():  # full-length audio when the local samples are present
        return json.loads(path.read_text("utf-8"))
    key = {"control": "control_discard", "answer": "own_answer_discard", "use": "question_use"}[name]
    return json.loads(FIXTURES.read_text("utf-8"))[key]


# transport "utterance": one POST /v1/process per turn; "stream": the /v1/stream WebSocket.
SCENARIOS: dict[str, dict[str, Any]] = {
    "off": {"mode": "off", "expect": "same"},
    "hold1000": {"mode": "hold", "test_hold_ms": 1000, "expect": "same", "script": [{"plan": "control"}]},
    "hold2000": {"mode": "hold", "test_hold_ms": 2000, "expect": "same", "script": [{"plan": "control"}]},
    "use": {"mode": "on", "expect": "same", "script": [{"plan": "use", "delay": 1.0}]},
    "timeout": {"mode": "on", "hold_ms": 1500, "expect": "same", "script": [{"plan": "control", "delay": 3.0}]},
    "http500": {"mode": "on", "expect": "same", "script": [{"status": 500, "delay": 0.5}]},
    "http401": {"mode": "on", "expect": "same", "script": [{"status": 401}]},
    "garbage": {"mode": "on", "expect": "same", "script": [{"garbage": True, "delay": 0.5}]},
    "discard": {"mode": "on", "expect": "discard",
                "script": [{"plan": "control", "delay": 1.2}, {"plan": "control", "delay": 0.8}, {"plan": "answer", "delay": 1.5}]},
    "replace": {"mode": "on", "expect": "replace",
                "script": [{"plan": "use", "delay": 0.5}, {"plan": "use", "delay": 0.5}, {"plan": "replace", "delay": 0.7}]},
    "real-hold": {"mode": "hold", "test_hold_ms": 4000, "expect": "same", "real": True},
    "real-on": {"mode": "on", "expect": "real", "real": True},
    # Streaming: reply audio in batches of 10 packets (0.2 s) with gaps between them.
    "s-slow-connect": {"mode": "on", "expect": "discard", "stream": [
        {"plan": "control", "delay": 0.5, "handshake_delay": 1.5, "batch": 10, "gap": 0.1}]},
    "s-hold1000": {"mode": "hold", "test_hold_ms": 1000, "expect": "same", "stream": [{"plan": "control"}]},
    "s-use": {"mode": "on", "expect": "same", "stream": [{"plan": "use", "delay": 1.0}]},
    "s-timeout": {"mode": "on", "hold_ms": 1500, "expect": "same", "stream": [{"plan": "control", "delay": 3.0}]},
    "s-error": {"mode": "on", "expect": "same", "stream": [{"error": "asr_failed", "delay": 0.5}]},
    "s-reject": {"mode": "on", "expect": "same", "stream": [{"reject": 401}]},
    "s-closed": {"mode": "on", "expect": "same", "stream": [{"close_before_plan": True, "delay": 0.5}]},
    "s-discard": {"mode": "on", "expect": "discard", "stream": [
        {"plan": "control", "delay": 1.2, "batch": 10, "gap": 0.15},
        {"plan": "control", "delay": 0.8, "batch": 10, "gap": 0.15},
        {"plan": "answer", "delay": 1.5, "batch": 10, "gap": 0.3}]},
    "s-cut": {"mode": "on", "expect": "discard", "stream": [{"plan": "answer", "delay": 0.5, "batch": 10, "gap": 0.1, "cut_after": 40}]},
    "s-replace": {"mode": "on", "expect": "replace", "stream": [
        {"plan": "use", "delay": 0.5}, {"plan": "use", "delay": 0.5}, {"plan": "replace", "delay": 0.7, "batch": 10, "gap": 0.2}]},
    # Every server voice replaced, for captures with several (such as the long-answer one).
    "s-replace-all": {"mode": "on", "expect": "replace_all", "stream": [{"plan": "replace", "delay": 0.7, "batch": 10, "gap": 0.2}]},
    # Only the connection checks (closing, crashes) apply; the session is cut short.
    "s-closing": {"mode": "on", "expect": "none", "stream": [{"plan": "control", "delay": 0.5, "batch": 10, "gap": 0.1}]},
    # homepod_control: the HomePod switches the lights itself; the third turn's Apple reply is
    # spoken (the date), not a home action, and is replaced all the same.
    "s-home": {"mode": "on", "expect": "home", "stream": [
        {"plan": "home:厨房灯/on", "delay": 0.5}, {"plan": "home:厨房灯/off", "delay": 0.5},
        {"plan": "home:书房灯/on+书房灯/off", "delay": 0.5}]},
    "s-home-missing": {"mode": "on", "expect": "same", "stream": [{"plan": "home:客厅灯/on", "delay": 0.5}]},
    # The service's 0.35 s tone in one audio message, then done: no playback buffer.
    "s-tone": {"mode": "on", "expect": "discard", "begin_buffer": 0.0, "stream": [
        {"plan": "tone", "delay": 0.5, "batch": 25}]},
    # Plan after 1.5 s with no text and no length, then silence in real time, then the
    # answer's voice, then done (use a one-turn capture: the reply outlasts a turn gap).
    "s-lead": {"mode": "on", "expect": "discard", "begin_buffer": 0.4, "stream": [
        {"plan": "lead", "silence": 500, "delay": 1.5, "batch": 5, "gap": 0.1}]},
    # Session c606f3b0 (2026-12-24 03:24): the plan (replace_voice, no audio) came before
    # Apple's result; the voice came from the report 1.6 s after Apple's server voice.
    # The HomePod must get Apple's frames with our voice only, in Apple's own order, and
    # our stream begin right after Apple's ExecuteCallbacks.
    "s-replace-late": {"mode": "on", "expect": "replace_late", "report": {"plan": "replace", "delay": 1.6},
                       "stream": [{"plan": "use", "delay": 0.3}, {"plan": "use", "delay": 0.3},
                                  {"plan": "replace-later", "delay": 0.05}]},
    # Session 831b82c3 (2026-12-24 03:51): after Apple's reply with listenAfterSpeaking the
    # HomePod listened on (origin ServerGenerated) and Apple aborted, nobody spoke. Here the
    # first turn is our own reply with listen_after in the plan, the fourth with it in the
    # first audio message (an early plan); the follow-up gets a discard plan before Apple's
    # abort, which must still end it with nothing of ours.
    "s-follow-up": {"mode": "on", "expect": "follow_up", "own_turns": [0, 3], "stream": [
        {"plan": "answer-listen", "delay": 0.3}, {"plan": "use", "delay": 0.3},
        {"plan": "answer", "delay": 0.0},
        {"plan": "answer", "delay": 0.3, "first_audio": {"listen_after": True}}, {"plan": "use", "delay": 0.3}]},
    # Session a324282c (2026-12-24 03:59:33): Apple sent two ResultCandidates (resultId 1,
    # then 3) before the discard plan came. The later one must get our ExecuteCallbacks and
    # our whole voice; the HomePod selects the last result.
    "s-two-results": {"mode": "on", "expect": "later_result", "stream": [
        {"plan": "use", "delay": 0.3}, {"plan": "use", "delay": 0.3},
        {"plan": "answer", "delay": 1.4, "batch": 10, "gap": 0.05}]},
    # Session 95eae820 (2026-12-24 04:30:31): our own reply with listen_after, then the
    # HomePod's follow-up (ServerGenerated), replace_voice with the voice from the report
    # 2.3 s later. The follow-up's ResultCandidate must reach the HomePod as soon as Apple
    # sent it; Apple's answer view gets listenAfterSpeaking from the plan; only our voice.
    "s-follow-up-replace": {"mode": "on", "expect": "follow_up_replace", "report": {"plan": "replace", "delay": 2.3},
                            "stream": [{"plan": "answer-listen", "delay": 1.2},
                                       {"plan": "replace-later", "listen_after": True, "delay": 0.45}]},
    # Apple's answers passed as they are, the plan asking to listen after: every answer
    # view gets listenAfterSpeaking, nothing else changes (use the weather capture c606f3b0).
    "s-use-listen": {"mode": "on", "expect": "use_listen", "stream": [{"plan": "use", "listen_after": True, "delay": 0.3}]},
    "real-s-hold": {"mode": "hold", "test_hold_ms": 4000, "expect": "same", "real": True, "transport": "stream"},
    "real-s-on": {"mode": "on", "expect": "real", "real": True, "transport": "stream"},
}


def resolve_script(script: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for step in script:
        step = dict(step)
        name = step.get("plan")
        if name == "replace":
            plan = load_plan("answer")
            plan["mode"], plan["apple_reply"] = "rewrite_text_own_tts", "replace_voice"
            step["plan"] = plan
        elif name == "answer-listen":
            step["plan"] = {**load_plan("answer"), "listen_after": True}
        elif name == "replace-later":  # the voice follows through the report
            step["plan"] = {"apple_reply": "replace_voice", "mode": "passthrough", "text": "", "audio": None}
        elif isinstance(name, str) and name.startswith("home:"):
            items = [item.split("/") for item in name[5:].split("+")]
            step["plan"] = {"apple_reply": "discard", "mode": "homepod_control", "text": "好的", "audio": None,
                            "homekit": [{"name": n, "action": a} for n, a in items]}
        elif name in ("tone", "lead"):
            plan = load_plan("answer")
            plan["text"] = ""
            packets = plan["audio"]["packets_base64"]
            plan["audio"]["packets_base64"] = (packets[:18] if name == "tone"
                                               else [SILENCE_PACKET] * step["silence"] + packets)
            step["plan"] = plan
        elif isinstance(name, str):
            step["plan"] = load_plan(name)
        if "listen_after" in step and isinstance(step["plan"], dict):
            step["plan"] = {**step["plan"], "listen_after": step["listen_after"]}
        out.append(step)
    return out


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def device_of(capture_path: Path) -> str:
    for event in json.loads(capture_path.read_text("utf-8"))["events"]:
        plist = event.get("plist") or {}
        if plist.get("$class") == "LoadAssistant":
            return plist["speechId"]
    raise SystemExit("capture has no LoadAssistant")


def objects(frame: Any) -> tuple[dict[str, Any] | None, list[str]]:
    if frame.type != 2:
        return None, []
    obj = plistlib.loads(frame.payload)
    inner = [o.get("$class") for o in obj.get("objects", []) if isinstance(o, dict)]
    return obj, inner


def run(args: argparse.Namespace) -> int:
    scenario = SCENARIOS[args.scenario]
    capture_path = Path(args.capture)
    capture = Capture.load(capture_path)
    work = Path(tempfile.mkdtemp(prefix="ace-replay-", dir=args.workdir))
    cert, key = work / "cert.pem", work / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=127.0.0.1",
         "-keyout", str(key), "-out", str(cert), "-days", "1"],
        check=True, capture_output=True,
    )
    apple = FakeAppleServer(capture, str(cert), str(key), args.apple_close_at, args.apple_garbage_at,
                            args.apple_first)
    # With --apple-first, Apple's first bytes reach the proxy before the HomePod's LoadAssistant.
    first_delay = 0.3 if args.apple_first else 0.0
    brain: FakeBrain | None = None
    env = dict(os.environ)
    if scenario.get("real"):
        health = json.loads(urllib.request.urlopen(args.brain_url + "/healthz", timeout=3).read())
        if health.get("capabilities", {}).get("home_assistant") != "mock":
            raise SystemExit("refusing: the voice service is not on its simulated home")
        env.update(BRAIN_URL=args.brain_url, BRAIN_TOKEN=args.brain_token)
    elif "script" in scenario or "stream" in scenario:
        brain = FakeBrain(script=resolve_script(scenario.get("script", [])),
                          stream_script=resolve_script(scenario.get("stream", [])),
                          report=resolve_script([scenario.get("report", {"plan": "use"})])[0])
        threading.Thread(target=brain.serve_forever, daemon=True).start()
        env.update(BRAIN_URL=brain.url, BRAIN_TOKEN="replay-token")
    policy = work / "policy.json"
    policy.write_text(json.dumps({"version": 1, "default": {"action": "passthrough"}, "rules": [
        {"name": "replay-ace", "host": r"^127\.0\.0\.1$", "action": "intercept", "protocol": "ace"}]}))
    proxy_port, mgmt_port = free_port(), free_port()
    env.update(
        PYTHONPATH=str(ROOT / "src"), POLICY_FILE=str(policy), MGMT_PORT=str(mgmt_port),
        MGMT_HOST="127.0.0.1", MGMT_TOKEN="replay", MITM_CONFDIR=str(work / "mitm"),
        CAPTURE_DIR=str(work / "captures"), BRAIN_MODE=scenario["mode"],
        BRAIN_DEVICES=device_of(capture_path),
        BRAIN_HOLD_MS=str(scenario.get("hold_ms", 8000)),
        BRAIN_TEST_HOLD_MS=str(scenario.get("test_hold_ms", 2000)),
        BRAIN_TRANSPORT=scenario.get("transport", "stream" if "stream" in scenario else "utterance"),
    )
    log_path = work / "mitmdump.log"
    with open(log_path, "w") as log:
        proxy = subprocess.Popen(
            [args.mitmdump, "--mode", f"regular@{proxy_port}", "--listen-host", "127.0.0.1",
             "--set", "connection_strategy=eager", "--set", f"confdir={work / 'mitm'}",
             "--set", "stream_large_bodies=1m", "--set", "ssl_insecure=true",
             "--set", "termlog_verbosity=info", "-s", str(ROOT / "src" / "homepod_proxy" / "mitm_addon.py")],
            env=env, stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{mgmt_port}/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        extra = None
        if args.extra_capture:
            # A second HomePod connection at the same time; its device is not on the list.
            extra_capture = Capture.load(Path(args.extra_capture))
            extra_apple = FakeAppleServer(extra_capture, str(cert), str(key), first_early=args.apple_first)
            extra = FakeHomePod(proxy_port, extra_apple.port, extra_capture, first_delay_s=first_delay)
            extra_thread = threading.Thread(target=extra.run, daemon=True)
            extra_thread.start()
        if args.switch_off_at is not None:
            def switch_off() -> None:
                time.sleep(args.switch_off_at)
                request = urllib.request.Request(
                    f"http://127.0.0.1:{mgmt_port}/v1/bridge", data=b'{"mode":"off"}', method="PUT",
                    headers={"Authorization": "Bearer replay", "Content-Type": "application/json"})
                urllib.request.urlopen(request, timeout=3).read()
            threading.Thread(target=switch_off, daemon=True).start()
        client = FakeHomePod(proxy_port, apple.port, capture, first_delay_s=first_delay)
        client.run()
        repeats = []
        for _ in range(args.repeat - 1):
            # The HomePod reconnecting and resending: a new connection with the same recording.
            again = FakeHomePod(proxy_port, FakeAppleServer(capture, str(cert), str(key)).port, capture)
            again.run()
            repeats.append(again)
        if extra is not None:
            extra_thread.join(60)
    finally:
        proxy.terminate()
        proxy.wait(10)
    log_text = log_path.read_text()
    result = check(scenario, capture, client, brain, apple, args)
    if extra is not None:
        sent = [(f.type, f.value if f.type in (3, 4) else f.payload) for _, _, f in extra_capture.response]
        got = [(r.frame.type, r.frame.value if r.frame.type in (3, 4) else r.frame.payload) for r in extra.received]
        result["extra_connection_unchanged"] = sent == got
        result["pass"] = result["pass"] and sent == got
    expect_close = args.apple_close_at is not None or args.apple_garbage_at is not None
    if expect_close:
        # Apple closed or sent bytes that are not ACE: the HomePod side must close at once.
        closed_ms = (round((client.closed_at - apple.event_at) * 1000, 1)
                     if client.closed_at and apple.event_at else None)
        result["homepod_closed_after_apple_ms"] = closed_ms
        result["pass"] = result["pass"] and closed_ms is not None and closed_ms < 500
    if repeats:
        result["repeat_runs_received"] = [len(r.received) for r in repeats]
    result["bridge_active"] = log_text.count("bridge active")
    result["log"] = str(log_path)
    result["crash_in_log"] = any(m in log_text for m in ("has crashed", "Traceback", "AssertionError"))
    print(json.dumps(result, ensure_ascii=False, indent=1))
    client_ok = not client.error or (expect_close and client.closed_at is not None)
    ok = result["pass"] and not result["crash_in_log"] and client_ok and not apple.error
    print("PASS" if ok else "FAIL", args.scenario)
    return 0 if ok else 1


def check(scenario: dict[str, Any], capture: Capture, client: FakeHomePod, brain: FakeBrain | None,
          apple: FakeAppleServer, args: argparse.Namespace) -> dict[str, Any]:
    sent = [frame for _, _, frame in capture.response]
    got = [r.frame for r in client.received]
    result: dict[str, Any] = {"sent_by_apple": len(sent), "received": len(got), "client_error": client.error,
                              "apple_error": apple.error, "requests_seen_by_apple": len(apple.request_frames)}
    if brain is not None:
        result["process_calls"] = len(brain.process_calls)
        result["report_calls"] = len(brain.report_calls)
        result["process_packets"] = [len(c["audio"]["packets_base64"]) for c in brain.process_calls]
        result["reply_modes"] = [c.get("reply_mode") for c in brain.process_calls]
        if brain.stream_calls:
            calls = brain.stream_calls
            result["stream_calls"] = len(calls)
            result["stream_speech"] = [
                [len(m.get("packets_base64", [])) for m in c["messages"] if m["type"] == "audio"] for c in calls]
            result["stream_speech_packets"] = [len(c["speech"]) for c in calls]
            result["stream_ends"] = [sum(m["type"] == "end" for m in c["messages"]) for c in calls]
            result["stream_canceled"] = [c["canceled"] or (c["disconnected"] and not c["plan_sent"]) for c in calls]
            starts = [next((m for m in c["messages"] if m["type"] == "start"), {}) for c in calls]
            result["reply_modes"] = [m.get("reply_mode") for m in starts]
            result["stream_requests"] = [(m.get("session_id"), m.get("request_id")) for m in starts]
    names = []
    for frame in got:
        obj, inner = objects(frame)
        names.append((obj or {}).get("$class", f"t{frame.type}"))
        names += inner
    result["run_siri_kit_executor_received"] = names.count("RunSiriKitExecutor")
    expect = scenario["expect"]
    result["pass"] = True
    if expect == "same":
        decoded_sent = [(f.type, f.value if f.type in (3, 4) else plistlib.loads(f.payload) if f.type == 2 else f.payload) for f in sent]
        decoded_got = [(f.type, f.value if f.type in (3, 4) else plistlib.loads(f.payload) if f.type == 2 else f.payload) for f in got]
        # Keep-alive replies and endpointing frames pass while results are held (by design),
        # so they may overtake; everything else must arrive unchanged and in order.
        early = {"ServerEndpointFeatures", "ClientSetupInfo", "SpeechServerEndpointIdentified"}

        def ordered(items: list) -> list:
            return [d for d in items if d[0] != 4 and not (isinstance(d[1], dict) and d[1].get("$class") in early)]

        def overtaking(items: list) -> list:
            return sorted(json.dumps(d[1], sort_keys=True, default=str) for d in items
                          if isinstance(d[1], dict) and d[1].get("$class") in early)

        result["same_frames_same_order"] = ordered(decoded_got) == ordered(decoded_sent)
        result["same_endpointing_frames"] = overtaking(decoded_got) == overtaking(decoded_sent)
        result["same_keepalives"] = sorted(d[1] for d in decoded_got if d[0] == 4) == sorted(d[1] for d in decoded_sent if d[0] == 4)
        if not result["same_frames_same_order"]:
            import difflib
            a = [(d[1].get("$class") if isinstance(d[1], dict) else f"t{d[0]}") for d in ordered(decoded_sent)]
            b = [(d[1].get("$class") if isinstance(d[1], dict) else f"t{d[0]}") for d in ordered(decoded_got)]
            result["order_diff"] = [line for line in difflib.unified_diff(a, b, lineterm="", n=1)][:40]
        result["pass"] = (result["same_frames_same_order"] and result["same_keepalives"]
                          and result["same_endpointing_frames"])
        if scenario["mode"] == "hold":
            result["pass"] = result["pass"] and result.get("reply_modes", ["passthrough"]) and all(
                m == "passthrough" for m in result.get("reply_modes", []))
        result["result_delays_s"] = result_delays(capture, client)
    elif expect in ("discard", "real"):
        turns = discard_turns([(r.t, r.frame) for r in client.received])
        result["turns"] = turns
        # From the HomePod's end-of-speech frame to the first reply audio reaching it.
        ends = [t for t, f in capture.request if f.type == 2
                and plistlib.loads(f.payload).get("$class") == "FinishSpeech"]
        result["speech_end_to_first_audio_s"] = [
            round(t["first_audio_at"] - e, 3) if "first_audio_at" in t else None for t, e in zip(turns, ends)]
        if brain is not None:
            result["wake_latency_s"] = [
                round(client.started_at + t["reply_at"] - a, 3) for t, a in zip(turns, brain.answered_at) if t.get("reply_at")
            ]
        expected_turns = sum(1 for _, _, f in capture.response if f.type == 2 and objects(f)[0].get("$class") == "ResultCandidate")
        result["pass"] = (
            result["run_siri_kit_executor_received"] == 0
            and all(t["callback_matches"] and t["completed"] and t["end_count_matches"] for t in turns)
            and len(turns) == expected_turns
        ) if expect == "discard" else True
        if brain is not None and brain.stream_calls and expect == "discard":
            sent = [c["audio_sent"] for c in brain.stream_calls]
            result["reply_packets_sent_by_service"] = sent
            result["pass"] = result["pass"] and [t["tts_packets"] for t in turns] == sent[:len(turns)]
        if brain is not None:
            result["pass"] = result["pass"] and all(x < 0.3 for x in result["wake_latency_s"])
    elif expect == "home":
        turns = discard_turns([(r.t, r.frame) for r in client.received])
        result["turns"] = turns
        script = resolve_script(scenario["stream"])
        want = [TEMPLATES[(i["name"], i["action"])][0] for step in script for i in step["plan"]["homekit"]]
        apple_ids = {o.get("aceId") for _, _, f in capture.response if f.type == 2
                     for o in plistlib.loads(f.payload).get("objects", []) if isinstance(o, dict)}
        executors = [o for r in client.received if r.frame.type == 2
                     for o in plistlib.loads(r.frame.payload).get("objects", [])
                     if isinstance(o, dict) and o.get("$class") == "RunSiriKitExecutor"]
        result["executors_match_templates"] = [o["parse"]["nlv3Parse"]["data"] for o in executors] == want
        result["apple_executors_received"] = sum(o["aceId"] in apple_ids for o in executors)
        result["apple_voice_chunks_received"] = sum(t["tts_chunks"] for t in turns)
        expected_turns = sum(1 for _, _, f in capture.response if f.type == 2 and objects(f)[0].get("$class") == "ResultCandidate")
        result["pass"] = (result["executors_match_templates"] and result["apple_executors_received"] == 0
                          and result["apple_voice_chunks_received"] == 0 and len(turns) == expected_turns
                          and all(t["callback_matches"] and t["completed"] for t in turns))
    elif expect == "replace":
        chunks = []
        for frame in got:
            obj, _ = objects(frame)
            if obj and obj.get("$class") == "SpeechSynthesisStreamingChunk":
                chunks += parse_audio_packets(obj["audioData"])
        plan = resolve_script([{"plan": "replace"}])[0]["plan"]
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        result["tts_packets_received"] = len(chunks)
        result["pass"] = chunks == want and result["run_siri_kit_executor_received"] == 2
    elif expect == "follow_up":
        starts = [next((m for m in c["messages"] if m["type"] == "start"), {}) for c in brain.stream_calls]
        result["start_follow_up"] = [m.get("follow_up", False) for m in starts]
        want_follow_up, follow_ups, turn_ids = [], set(), []
        for _, f in capture.request:
            obj = plistlib.loads(f.payload) if f.type == 2 else {}
            if obj.get("$class") == "StartSpeechRequest":
                turn_ids.append(obj["aceId"])
                want_follow_up.append(obj.get("origin") == "ServerGenerated")
                if obj.get("origin") == "ServerGenerated":
                    follow_ups.add(obj["aceId"])
        result["recorded_follow_up"] = want_follow_up
        own = {turn_ids[i] for i in scenario["own_turns"]}
        result["own_reply_views"] = [
            (item.get("dialogPhase"), v.get("listenAfterSpeaking"))
            for o in (objects(r.frame)[0] for r in client.received) if o
            for item in o.get("objects", []) if item.get("$class") == "AddViews" and item.get("refId") in own
            for v in item.get("views", []) if v.get("$class") == "AssistantUtteranceView"]

        def bound(frames: list[Any]) -> list[str]:
            out = []
            for frame in frames:
                obj, inner = objects(frame)
                if obj and (obj.get("refId") in follow_ups or obj.get("streamingRefId") in follow_ups):
                    out.append(obj["$class"] if not inner else f"{obj['$class']}[{','.join(inner)}]")
            return out

        result["follow_up_apple"] = bound([f for _, _, f in capture.response])
        result["follow_up_received"] = bound([r.frame for r in client.received])
        result["pass"] = (result["start_follow_up"] == want_follow_up[:len(starts)] and any(want_follow_up)
                          and result["own_reply_views"] == [("Completion", True)] * len(own)
                          and result["follow_up_received"] == result["follow_up_apple"]
                          and "AbortSpeechRequest" in result["follow_up_apple"])
    elif expect == "use_listen":
        def answer_views(frames: list[Any]) -> list[Any]:
            out = []
            for frame in frames:
                obj, _ = objects(frame)
                if obj and obj.get("$class") == "AddResultObjects":
                    out += [v.get("listenAfterSpeaking") for item in obj.get("objects", [])
                            if item.get("$class") == "AddViews" and item.get("dialogPhase") != "Error"
                            for v in item.get("views", []) if v.get("$class") == "AssistantUtteranceView"]
            return out
        result["apple_listen_views"] = answer_views(sent)
        result["received_listen_views"] = answer_views(got)
        result["pass"] = (len(got) == len(sent) and bool(result["received_listen_views"])
                          and len(result["received_listen_views"]) == len(result["apple_listen_views"])
                          and all(flag is True for flag in result["received_listen_views"]))
    elif expect == "follow_up_replace":
        ends = [t for t, f in capture.request if f.type == 2
                and plistlib.loads(f.payload).get("$class") == "FinishSpeech"]
        received = discard_turns([(r.t, r.frame) for r in client.received], voice=True)
        apple = discard_turns([(0.0, frame) for _, _, frame in capture.response])
        own, follow = received[0], received[-1]
        result["follow_up_result_after_end_s"] = round(follow["rc_at"] - ends[-1], 3)
        views = []
        for r in client.received:
            obj, _ = objects(r.frame)
            for item in (obj or {}).get("objects", []):
                if item.get("$class") == "AddViews":
                    views += [(item.get("refId"), v.get("listenAfterSpeaking")) for v in item.get("views", [])
                              if v.get("$class") == "AssistantUtteranceView"]
        result["listen_after_views"] = [flag for _, flag in views]
        plan = resolve_script([{"plan": "replace"}])[0]["plan"]
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        # Endpoint frames pass at once in every turn, the rest keeps Apple's order.
        endpoint = {"ServerEndpointFeatures", "ClientSetupInfo", "SpeechServerEndpointIdentified"}
        result["follow_up_apple_sequence"] = [c for c in apple[-1]["sequence"] if c not in endpoint]
        result["follow_up_sequence"] = [c for c in follow["sequence"] if c not in endpoint]
        result["follow_up_sequence_same"] = result["follow_up_sequence"] == result["follow_up_apple_sequence"]
        result["follow_up_voice_ours"] = follow["voice"] == want
        result["pass"] = (result["follow_up_result_after_end_s"] <= 0.1 and bool(views)
                          and all(flag is True for flag in result["listen_after_views"])
                          and result["follow_up_sequence_same"] and result["follow_up_voice_ours"]
                          and own["callback_matches"] and follow["callback_matches"])
    elif expect == "later_result":
        turns = discard_turns([(r.t, r.frame) for r in client.received], voice=True)
        last = turns[-1]
        plan = resolve_script([{"plan": "answer"}])[0]["plan"]
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        result["result_turns"] = [{k: t[k] for k in ("callback_matches", "completed", "tts_packets")} for t in turns]
        result["pass"] = (last["callback_matches"] and last["completed"] and last["voice"] == want
                          and last["end_count_matches"])
    elif expect == "replace_late":
        # The last turn: Apple's frames in Apple's order with only our voice, and our begin
        # right after the ExecuteCallbacks, as in every capture of Apple's own.
        ours = discard_turns([(r.t, r.frame) for r in client.received], voice=True)[-1]
        apple = discard_turns([(0.0, frame) for _, _, frame in capture.response])[-1]
        plan = resolve_script([{"plan": "replace"}])[0]["plan"]
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        result["apple_sequence"], result["received_sequence"] = apple["sequence"], ours["sequence"]
        result["begin_after_callbacks_s"] = ours.get("begin_after_callbacks_s")
        result["tts_packets_received"] = ours["tts_packets"]
        result["pass"] = (ours["sequence"] == apple["sequence"] and ours["voice"] == want
                          and ours["end_count_matches"] and ours["callback_matches"]
                          and result["begin_after_callbacks_s"] is not None and result["begin_after_callbacks_s"] <= 0.1)
    elif expect == "replace_all":
        streams: dict[str, list[bytes]] = {}
        for frame in got:
            obj, _ = objects(frame)
            if obj and obj.get("$class") == "SpeechSynthesisStreamingChunk":
                streams.setdefault(obj["streamId"], []).extend(parse_audio_packets(obj["audioData"]))
        plan = resolve_script([{"plan": "replace"}])[0]["plan"]
        want = [base64.b64decode(p) for p in plan["audio"]["packets_base64"]]
        apple_streams = sum(1 for _, _, f in capture.response
                            if f.type == 2 and objects(f)[0].get("$class") == "SpeechSynthesisStreamingBegin")
        apple_rsk = sum(objects(f)[1].count("RunSiriKitExecutor") for _, _, f in capture.response)
        result["streams_replaced"] = sum(1 for packets in streams.values() if packets == want)
        result["apple_streams"] = apple_streams
        result["pass"] = (len(streams) == apple_streams and result["streams_replaced"] == apple_streams
                          and result["run_siri_kit_executor_received"] == apple_rsk)
    if "begin_buffer" in scenario:
        begins = [plistlib.loads(r.frame.payload) for r in client.received if r.frame.type == 2]
        result["begin_buffers"] = [o["streamingPlaybackBufferSize"] for o in begins
                                   if o.get("$class") == "SpeechSynthesisStreamingBegin"]
        result["pass"] = result["pass"] and bool(result["begin_buffers"]) and all(
            b == scenario["begin_buffer"] for b in result["begin_buffers"])
    if "stream" in scenario and brain is not None and brain.stream_calls:
        # Speech went up in batches, ended once per turn, and nothing was resubmitted.
        # Every speech packet of each turn reached the service, in order, through audio messages.
        recorded = turn_speech(capture)
        received = [[base64.b64decode(p) for p in c["speech"]] for c in brain.stream_calls if c["messages"]]
        result["recorded_speech_packets"] = [len(t) for t in recorded]
        result["speech_complete"] = received == (recorded * args.repeat)[:len(received)]
        result["pass"] = result["pass"] and result["speech_complete"] and all(
            n <= 1 for n in result["stream_ends"])
    return result


def turn_speech(capture: Capture) -> list[list[bytes]]:
    """Each turn's speech packets as the HomePod sent them, up to its end-of-speech frame."""
    turns: dict[str, list[bytes]] = {}
    ended: set[str] = set()
    for _, frame in capture.request:
        if frame.type == 2:
            obj = plistlib.loads(frame.payload)
            if obj.get("$class") == "StartSpeechRequest":
                turns.setdefault(obj["aceId"], [])
            elif obj.get("$class") in ("FinishSpeech", "SpeechEndpointIdentified"):
                ended.add(obj.get("refId"))
        elif frame.type == 7 and frame.payload:
            ref, packets = parse_speech_packets(frame.payload)
            if ref in turns and ref not in ended:
                turns[ref] += packets
    return [packets for packets in turns.values() if packets]


def result_delays(capture: Capture, client: FakeHomePod) -> list[float]:
    """Seconds between the end-of-speech request frame and each turn's ResultCandidate arriving."""
    out = []
    for r in client.received:
        obj, _ = objects(r.frame)
        if obj and obj.get("$class") == "ResultCandidate":
            out.append(round(r.t, 2))
    return out


def discard_turns(frames: list[tuple[float, Any]], voice: bool = False) -> list[dict[str, Any]]:
    """Each turn from its ResultCandidate on, from (seconds, frame) as the HomePod got them;
    with voice, also its voice packets ("voice")."""
    turns: list[dict[str, Any]] = []
    for t, frame in frames:
        obj, inner = objects(frame)
        if not obj:
            continue
        cls = obj.get("$class")
        if cls == "ResultCandidate":
            refs = [ref for cb in obj.get("callbacks", []) for ref in cb.get("commandReferences", [])]
            turns.append({"rc_at": round(t, 3), "refs": refs, "turn": obj.get("refId"), "callback_matches": False,
                          "completed": False, "tts_packets": 0, "tts_chunks": 0, "end_count_matches": True,
                          "classes": [], "sequence": [], "chunk_gaps_s": [], "voice": []})
            continue
        if not turns:
            continue
        turn = turns[-1]
        name = cls if not inner else f"{cls}[{','.join(inner)}]"
        turn["classes"].append(name)
        bound = turn["turn"] in (obj.get("refId"), obj.get("streamingRefId"))
        if bound and not turn.get("ended") and not (
                name == "SpeechSynthesisStreamingChunk" and turn["sequence"][-1:] == [name]):
            turn["sequence"].append(name)  # this turn's frames up to the stream's end, voice chunks once
        if cls == "PreSynthesizeTTS" and "reply_at" not in turn:
            turn["reply_at"] = t
            turn["text"] = obj.get("dialogStrings")
        for item in obj.get("objects", []):
            if item.get("$class") == "ExecuteCallbacks" and item.get("aceId") in turn["refs"]:
                turn["callback_matches"] = True
                turn.setdefault("callbacks_at", t)
            if item.get("$class") == "RequestCompleted":
                turn["completed"] = True
        if cls == "SpeechSynthesisStreamingBegin" and "callbacks_at" in turn:
            turn.setdefault("begin_after_callbacks_s", round(t - turn["callbacks_at"], 3))
        if cls == "SpeechSynthesisStreamingChunk":
            turn.setdefault("first_audio_at", round(t, 3))
            # How far behind 20 ms-per-packet playback this chunk arrived (> 0: the voice stalls).
            due = turn["first_audio_at"] + 0.02 * turn["tts_packets"]
            turn["playback_stall_s"] = round(max(turn.get("playback_stall_s", 0.0), t - due), 3)
            packets = parse_audio_packets(obj["audioData"])
            turn["voice"] += packets
            turn["tts_packets"] += len(packets)
            turn["tts_chunks"] += 1
            if "last_chunk_at" in turn:
                turn["chunk_gaps_s"].append(t - turn["last_chunk_at"])
            turn["last_chunk_at"] = t
        if cls == "SpeechSynthesisStreamingEnd":
            turn["end_count_matches"] = obj.get("count") == turn["tts_chunks"]
            turn["ended"] = True
    for turn in turns:
        for key in ("ended", "refs", "turn", "callbacks_at", *(() if voice else ("voice",))):
            turn.pop(key, None)
        turn.pop("last_chunk_at", None)
        gaps = turn.pop("chunk_gaps_s")
        turn["largest_chunk_gap_s"] = round(max(gaps), 3) if gaps else None
        turn["classes"] = turn["classes"][:12] + (["..."] if len(turn["classes"]) > 12 else [])
        if "reply_at" in turn:
            turn["reply_after_rc_s"] = round(turn["reply_at"] - turn["rc_at"], 3)
            turn["reply_at"] = round(turn["reply_at"], 3)
    return turns


def main() -> int:
    global SAMPLES
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    parser.add_argument("--capture", default=str(DEFAULT_CAPTURE))
    parser.add_argument("--mitmdump", default="mitmdump")
    parser.add_argument("--brain-url", default="http://127.0.0.1:8790")
    parser.add_argument("--brain-token", default=os.environ.get("BRAIN_TOKEN", ""))
    parser.add_argument("--samples", default=str(SAMPLES), help="voice service sample replies (full audio)")
    parser.add_argument("--extra-capture", default="", help="replay another device's session concurrently")
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--apple-close-at", type=float, default=None, help="Apple closes its side after s seconds")
    parser.add_argument("--apple-garbage-at", type=float, default=None, help="Apple sends non-ACE bytes after s seconds")
    parser.add_argument("--switch-off-at", type=float, default=None, help="switch the bridge off after s seconds")
    parser.add_argument("--apple-first", action="store_true",
                        help="Apple's first frame arrives before the HomePod's LoadAssistant")
    parser.add_argument("--repeat", type=int, default=1, help="replay the recording again on new connections")
    args = parser.parse_args()
    SAMPLES = Path(args.samples)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
