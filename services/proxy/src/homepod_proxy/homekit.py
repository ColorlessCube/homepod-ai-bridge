"""Home-control turns the HomePod carries out itself, built from user-recorded templates.

Templates live in a runtime JSON file (HOMEKIT_TEMPLATES_FILE, defaulting to the empty
built-in homekit_templates.json). Each template stores only Apple's semantic parse data
(ProtoIntent protobufs) without contact cards or personal identifiers.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from .ace import Frame
from .ace_reply import plist_to_frame

TEMPLATES_PATH = Path(__file__).with_name("homekit_templates.json")
ACTIONS = ("on", "off")
_V = "13.0"
_SYSTEM = "com.apple.ace.system"
_INTENT = "com.apple.ace.command.assistant.intent"
_PROTO_INTENT = "com.apple.siri.product.proto.ProtoIntent"
ERROR_TEXT = "我碰到了点问题。请你再试一次吧。"

_LOCK = threading.RLock()
_ACTIVE_PATH: Path = TEMPLATES_PATH


def load_templates(path: Path = TEMPLATES_PATH) -> dict[tuple[str, str], tuple[bytes, ...]]:
    """(name, action) -> parses, the primary first."""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text("utf-8"))
    return {
        (t["name"], t["action"]): tuple(base64.b64decode(p) for p in t["parses"])
        for t in data.get("templates", [])
    }


TEMPLATES: dict[tuple[str, str], tuple[bytes, ...]] = load_templates()


def configure_templates_file(path: str | Path) -> None:
    global _ACTIVE_PATH
    with _LOCK:
        _ACTIVE_PATH = Path(path)
        TEMPLATES.clear()
        TEMPLATES.update(load_templates(_ACTIVE_PATH))


def list_templates() -> list[dict[str, Any]]:
    with _LOCK:
        return [
            {"name": name, "action": action, "parses": len(parses)}
            for (name, action), parses in sorted(TEMPLATES.items())
        ]


def save_template(name: str, action: str, parses_b64: list[str]) -> dict[str, Any]:
    name = name.strip()
    if not name or action not in ACTIONS or not parses_b64:
        raise ValueError("name must be non-empty, action must be on/off, parses must not be empty")
    decoded = tuple(base64.b64decode(item, validate=True) for item in parses_b64)
    with _LOCK:
        TEMPLATES[(name, action)] = decoded
        _persist_locked()
    return {"name": name, "action": action, "parses": len(decoded)}


def delete_template(name: str, action: str) -> bool:
    with _LOCK:
        removed = TEMPLATES.pop((name, action), None) is not None
        if removed:
            _persist_locked()
        return removed


def extract_parses_from_events(events: list[dict[str, Any]], turn: int) -> list[str]:
    """Extract base64 ProtoIntent parses of RunSiriKitExecutor from a 1-based turn."""
    if turn < 1:
        raise ValueError("turn must be >= 1")
    count = 0
    for event in events:
        plist = event.get("plist")
        if not isinstance(plist, dict):
            continue
        if plist.get("$class") == "StartSpeechRequest":
            count += 1
        if count != turn or event.get("direction") != "response" or plist.get("$class") != "AddResultObjects":
            continue
        for item in plist.get("objects") or []:
            if item.get("$class") != "RunSiriKitExecutor":
                continue
            parse = item.get("parse") or {}
            primary = (parse.get("nlv3Parse") or {}).get("data", {}).get("$base64")
            alternatives = [
                a["data"]["$base64"]
                for a in (parse.get("nlv3ParseWithAlternatives") or [])
                if isinstance(a, dict) and isinstance(a.get("data"), dict) and "$base64" in a["data"]
            ]
            result = alternatives or ([primary] if primary else [])
            if not result:
                continue
            for data in result:
                base64.b64decode(data, validate=True)
            return result
    raise ValueError(f"turn {turn} has no RunSiriKitExecutor")


def _persist_locked() -> None:
    target = _ACTIVE_PATH
    payload = {
        "templates": [
            {
                "name": name,
                "action": action,
                "parses": [base64.b64encode(p).decode("ascii") for p in parses],
            }
            for (name, action), parses in sorted(TEMPLATES.items())
        ]
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".homekit.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def missing_templates(items: tuple[tuple[str, str], ...]) -> list[str]:
    """The items no template covers, as name/action."""
    with _LOCK:
        return [f"{name}/{action}" for name, action in items if (name, action) not in TEMPLATES]


def _callback(code: int, refs: list[str]) -> dict[str, Any]:
    return {"$class": "ResultCallback", "$group": _SYSTEM, "$v": _V, "code": code,
            "commandReferences": refs, "commands": []}


def _protobuf(data: bytes) -> dict[str, Any]:
    return {"$class": "ProtobufMessage", "$group": _INTENT, "$v": _V, "data": data, "typeName": _PROTO_INTENT}


def _executor(parses: tuple[bytes, ...], ace_id: str, turn_id: str | None, request_ace_id: str,
              result_id: str, now_ms: int, on_error: list[str], on_success: list[str]) -> dict[str, Any]:
    executor: dict[str, Any] = {
        "$class": "RunSiriKitExecutor",
        "$group": _INTENT,
        "$v": _V,
        "aceId": ace_id,
        "requiresConditionalMultiUserGrounding": False,
        "appSelectionState": {"$class": "SiriKitAppSelectionState", "$group": _INTENT, "$v": _V,
                              "appCorrectionState": "UNSET", "eligibleApps": [],
                              "appConfirmationState": "UNSET"},
        "parameterMetadata": [],
        "callbacks": [_callback(-1, on_error), _callback(0, on_success)],
        "multiUser": True,
        "parse": {"$class": "Parse", "$group": _INTENT, "$v": _V, "type": "Nlv3Parse",
                  "nlv3Parse": _protobuf(parses[0]),
                  "nlv3ParseWithAlternatives": [_protobuf(p) for p in parses]},
        "sessionHandOffContinuityID": str(uuid.uuid4()),
        "siriKitMetrics": {"$class": "SiriKitMetrics", "$group": _INTENT, "$v": _V,
                           "resultCandidateId": result_id, "taskStepStartTime": now_ms,
                           "interactionId": request_ace_id, "intentTypeName": "UnparsedIntent",
                           "metricsStateOrigin": "Server", "taskId": str(uuid.uuid4()).upper()},
        "mode": "VoiceOnly",
        "voiceTriggerEnabled": True,
        "textToSpeechEnabled": True,
        "parameterPrompts": [],
        "interactionType": "DialogDriven",
        "eyesFree": False,
        "bargeInState": {"$class": "AceBargeInState", "$group": _INTENT, "$v": _V, "bargeInModes": [],
                         "durationSincePreviousTTSStart": 0, "durationSincePreviousTTSFinish": 0},
        "directAction": False,
        "remoteExecution": {"$class": "SiriKitRemoteExecution", "$group": _INTENT, "$v": _V,
                            "runLocation": "InvocationDevice"},
        "inputOrigin": "VoiceTrigger",
    }
    if turn_id:
        executor["turnId"] = turn_id
        executor["siriKitMetrics"]["turnId"] = turn_id
    return executor


def home_control_frames(request_ace_id: str, turn_id: str | None, execute_id: str,
                        result_candidate: dict[str, Any], items: tuple[tuple[str, str], ...],
                        now_ms: int) -> list[Frame]:
    """The whole turn for items (each must have a template): executors run one after
    another, then the request completes; any failure speaks Apple's error view."""
    with _LOCK:
        parses_list = [TEMPLATES[item] for item in items]
    executor_ids = [str(uuid.uuid4()) for _ in items]
    error_view_id, clear_id = str(uuid.uuid4()), str(uuid.uuid4())
    recognized_id, wait_id, done_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    result_id = str(result_candidate.get("resultId", "0"))

    def ref(obj: dict[str, Any]) -> dict[str, Any]:
        return {**obj, "refId": request_ace_id}

    executors = [
        _executor(parses_list[i], executor_ids[i], turn_id, request_ace_id, result_id, now_ms,
                  [error_view_id, clear_id], [executor_ids[i + 1] if i + 1 < len(items) else done_id])
        for i in range(len(items))
    ]
    error_view = {
        "$class": "AddViews", "$group": "com.apple.ace.assistant", "$v": _V, "aceId": error_view_id,
        "temporary": False, "dialogPhase": "Error", "requiresResponse": False,
        "callbacks": [_callback(-1, [done_id])],
        "immersiveExperience": False, "scrollToTop": False, "supplemental": False,
        "persistentAcrossInvocations": False, "displayTarget": "PrimaryDisplay", "mutatingCommand": True,
        "views": [{"$class": "AssistantUtteranceView", "$group": "com.apple.ace.assistant", "$v": _V,
                   "aceId": str(uuid.uuid4()), "text": ERROR_TEXT, "speakableText": ERROR_TEXT,
                   "speakableContextInfo": {"sirifam": "error"}, "dialogIdentifier": "error#genericError",
                   "canUseServerTTS": False, "isTransient": False, "canBeRefreshed": False,
                   "preserveResultSpaceIfPossible": False}],
    }
    clear = {"$class": "SiriKitClearContext", "$group": _INTENT, "$v": _V, "aceId": clear_id,
             "reason": "NativeClientExecutorCommandCallbacks_ErrorCode",
             "callbacks": [_callback(0, [done_id]), _callback(-1, [done_id])]}
    recognized = ref({
        "$class": "SpeechRecognized", "$group": "com.apple.ace.speech", "$v": _V, "aceId": recognized_id,
        "eager": False, "resultId": result_id, "sessionId": request_ace_id, "title": "可能你说的是…",
        "audioAnalytics": {"$class": "AudioAnalytics", "$group": "com.apple.ace.speech", "$v": _V,
                           "speechRecognitionFeatures": {}, "acousticFeatures": {}},
    })
    for key in ("recognition", "processedAudioDuration"):
        if key in result_candidate:
            recognized[key] = result_candidate[key]
    completed: dict[str, Any] = ref({"$class": "RequestCompleted", "$group": _SYSTEM, "$v": _V,
                                     "aceId": done_id, "callbacks": [_callback(0, [executor_ids[0]])]})
    if turn_id:
        completed["turnId"] = turn_id

    def package(objects: list[dict[str, Any]], **extra: Any) -> Frame:
        return plist_to_frame(ref({"$class": "AddResultObjects", "$group": _SYSTEM, "$v": _V,
                                   "aceId": str(uuid.uuid4()), "objects": objects, **extra}))

    return [
        plist_to_frame(ref({"$class": "AceDomainSignal", "$group": _SYSTEM, "$v": _V,
                            "aceId": str(uuid.uuid4()), "domain": "HOME_AUTOMATION"})),
        plist_to_frame(ref({"$class": "SiriKitPluginSignal", "$group": _INTENT, "$v": _V,
                            "aceId": str(uuid.uuid4()),
                            "bundleIdentifier": "com.apple.siri.HomeAutomationFlowDelegatePlugin"})),
        package(executors + [error_view, clear]),
        package([recognized,
                 ref({"$class": "WaitForCommands", "$group": _SYSTEM, "$v": _V, "aceId": wait_id,
                      "commandAceIds": [recognized_id], "callbacks": [_callback(0, [done_id])]}),
                 completed]),
        package([ref({"$class": "ExecuteCallbacks", "$group": _SYSTEM, "$v": _V, "aceId": execute_id,
                      "callbacks": [_callback(0, [recognized_id, wait_id])]})], usefulnessScore=100),
    ]


def handling_status_frame() -> Frame:
    return plist_to_frame({"$class": "ShowRequestHandlingStatus", "$group": "com.apple.ace.assistant", "$v": _V,
                           "aceId": str(uuid.uuid4()), "domain": "homeAutomation", "executionInputSystem": "NLV3"})
