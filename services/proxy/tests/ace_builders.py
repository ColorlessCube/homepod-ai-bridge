"""Synthetic ACE frames shaped like the 2026-12-23 HomePod captures (no captured data)."""

from __future__ import annotations

import plistlib
from typing import Any

from homepod_proxy.ace import Frame, pack_audio_packets

SPEECH_ID = "11111111-2222-3333-4444-555555555555"
ASSISTANT_ID = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
OTHER_ID = "99999999-8888-7777-6666-555555555555"


def plist(obj: dict[str, Any]) -> Frame:
    payload = plistlib.dumps(obj, fmt=plistlib.FMT_BINARY)
    return Frame(2, len(payload), payload)


def decode(frame: Frame) -> dict[str, Any] | None:
    if frame.type != 2 or frame.payload is None:
        return None
    return plistlib.loads(frame.payload)


def classes(frames: list[Frame]) -> list[str]:
    out = []
    for frame in frames:
        obj = decode(frame)
        out.append(obj.get("$class") if obj else f"t{frame.type}")
    return out


def load_assistant(speech_id: str = SPEECH_ID, assistant_id: str = ASSISTANT_ID) -> Frame:
    return plist(
        {
            "$class": "LoadAssistant",
            "speechId": speech_id,
            "assistantId": assistant_id,
            "linkedSpeechId": OTHER_ID,
            "linkedAssistantId": OTHER_ID,
            "language": "zh-CN",
            "aceId": "LA",
        }
    )


def start_speech(ace_id: str, turn_id: str = "TURN-1", origin: str = "VoiceTrigger") -> Frame:
    return plist({"$class": "StartSpeechRequest", "aceId": ace_id, "turnId": turn_id, "origin": origin})


def update_audio(ace_id: str, codec: str = "OPUS_Mono_16000Hz") -> Frame:
    return plist({"$class": "UpdateAudioInfo", "refId": ace_id, "aceId": "UA", "codec": codec})


def speech(ace_id: str, packets: list[bytes], total: int) -> Frame:
    ref = ace_id.encode("ascii")
    body = bytes([len(ref)]) + ref + total.to_bytes(2, "big") + len(packets).to_bytes(2, "big")
    body += b"".join(len(p).to_bytes(2, "big") + p for p in packets)
    return Frame(7, len(body), body)


def finish_speech(ace_id: str) -> Frame:
    return plist({"$class": "FinishSpeech", "refId": ace_id, "aceId": "FS", "packetCount": 4})


def cancel(ace_id: str) -> Frame:
    return plist({"$class": "CancelRequest", "refId": ace_id, "aceId": "CR"})


def result_candidate(ace_id: str, exec_id: str, words: tuple[str, ...] = ("打开", "厨房", "灯"),
                     result_id: str = "1") -> Frame:
    phrases = [
        {"$class": "Phrase", "interpretations": [{"tokens": [{"text": "Siri"}]}, {"tokens": [{"text": "嘿"}, {"text": "Siri"}]}]}
    ] + [{"$class": "Phrase", "interpretations": [{"tokens": [{"text": w}]}]} for w in words]
    return plist(
        {
            "$class": "ResultCandidate",
            "aceId": f"RC{result_id}-" + ace_id,
            "refId": ace_id,
            "resultId": result_id,
            "recognition": {
                "$class": "Recognition",
                "utterances": [{"interpretationIndices": [1] + [0] * len(words)}],
                "phrases": phrases,
            },
            "callbacks": [{"$class": "ResultCallback", "code": 0, "commandReferences": [exec_id]}],
        }
    )


def endpoint(ace_id: str) -> Frame:
    return plist({"$class": "SpeechServerEndpointIdentified", "refId": ace_id, "aceId": "SSEI"})


def endpoint_features(ace_id: str) -> Frame:
    return plist({"$class": "ServerEndpointFeatures", "refId": ace_id, "aceId": "SEF"})


def home_control_results(ace_id: str, exec_id: str, turn_id: str = "TURN-1") -> list[Frame]:
    """Apple's reply to a light command: the device runs RunSiriKitExecutor itself."""
    return [
        plist({"$class": "AceDomainSignal", "refId": ace_id, "aceId": "DS", "domain": "HOME_AUTOMATION"}),
        plist({"$class": "SiriKitPluginSignal", "refId": ace_id, "aceId": "PS"}),
        plist({"$class": "VoiceIdentificationSignal", "refId": ace_id, "aceId": "VI"}),
        plist(
            {
                "$class": "AddResultObjects",
                "refId": ace_id,
                "aceId": "ARO1",
                "objects": [
                    {"$class": "RunSiriKitExecutor", "aceId": "EXEC", "turnId": turn_id},
                    {
                        "$class": "AddViews",
                        "aceId": "ERRVIEW",
                        "dialogPhase": "Error",
                        "views": [{"$class": "AssistantUtteranceView", "speakableText": "备用错误提示"}],
                    },
                ],
            }
        ),
        plist(
            {
                "$class": "AddResultObjects",
                "refId": ace_id,
                "aceId": "ARO2",
                "objects": [
                    {"$class": "WaitForCommands", "aceId": "W"},
                    {"$class": "RequestCompleted", "aceId": "RQ", "turnId": turn_id},
                ],
            }
        ),
        plist(
            {
                "$class": "AddResultObjects",
                "refId": ace_id,
                "aceId": "ARO3",
                "objects": [{"$class": "ExecuteCallbacks", "aceId": exec_id}],
            }
        ),
    ]


def spoken_results(ace_id: str, exec_id: str, text: str, packets: list[bytes], stream_id: str = "S1") -> list[Frame]:
    """Apple's reply with a server voice stream (like the date question)."""
    frames = [
        plist({"$class": "PreSynthesizeTTS", "refId": ace_id, "aceId": "PT", "dialogStrings": [text], "streamIds": [stream_id]}),
        plist(
            {
                "$class": "AddResultObjects",
                "refId": ace_id,
                "aceId": "ARO1",
                "objects": [
                    {"$class": "AddViews", "aceId": "V", "dialogPhase": "Summary",
                     "views": [{"$class": "AssistantUtteranceView", "speakableText": text}]},
                    {"$class": "RequestCompleted", "aceId": "RQ"},
                ],
            }
        ),
        plist({"$class": "AddResultObjects", "refId": ace_id, "aceId": "ARO2",
               "objects": [{"$class": "ExecuteCallbacks", "aceId": exec_id}]}),
        plist({"$class": "SpeechSynthesisStreamingBegin", "streamingRefId": ace_id, "streamId": stream_id,
               "aceId": "B", "text": text, "speechSynthesisVoice": {"name": "apple-voice"}}),
    ]
    for index in range(0, len(packets), 2):
        frames.append(
            plist({"$class": "SpeechSynthesisStreamingChunk", "streamingRefId": ace_id, "streamId": stream_id,
                   "aceId": f"C{index}", "index": index // 2, "audioData": pack_audio_packets(packets[index:index + 2])})
        )
    frames.append(plist({"$class": "SpeechSynthesisStreamingEnd", "streamingRefId": ace_id, "streamId": stream_id,
                         "aceId": "E", "count": (len(packets) + 1) // 2, "errorCode": 200}))
    return frames


def abort_speech(ace_id: str) -> list[Frame]:
    """Apple heard nobody in a follow-up (capture 831b82c3, 2026-12-24 03:52:09)."""
    return [plist({"$class": "AbortSpeechRequest", "aceId": "AB", "refId": ace_id, "reason": "NON_PROMPT_SILENCE"}),
            plist({"$class": "RequestCompleted", "aceId": "RC", "refId": ace_id, "turnId": "TURN-1"})]


def show_status() -> Frame:
    return plist({"$class": "ShowRequestHandlingStatus", "aceId": "SRHS", "domain": "homeAutomation"})


def pong(value: int) -> Frame:
    return Frame(4, value)
