"""Build replacement ACE response frames and read Siri's result out of Apple's frames.

The frame shapes copy what Apple sent for a spoken answer in the 2026-12-23 HomePod
captures (PreSynthesizeTTS -> AddResultObjects -> SpeechSynthesisStreaming*), so a
reply we make walks the same client path Apple's own spoken answers use.
"""

from __future__ import annotations

import plistlib
import uuid
from dataclasses import dataclass, field
from typing import Any

from .ace import Frame, pack_audio_packets, parse_audio_packets

ACE_VERSION = "13.0"
PACKETS_PER_CHUNK = 2
OPUS_SAMPLES_PER_PACKET = 960
WAKE_WORDS = {"siri", "嘿", "hey"}

# Server TTS stream description as Apple sent it (48 kHz mono Opus, 20 ms packets).
_DECODER_DESCRIPTION = {
    "$class": "AudioDescription",
    "$group": "com.apple.ace.assistant",
    "$v": ACE_VERSION,
    "format": "AudioFormatOpus",
    "formatID": 1869641075,
    "sampleRate": 48000.0,
    "framesPerPacket": OPUS_SAMPLES_PER_PACKET,
    "channelsPerFrame": 1,
    "bytesPerPacket": 0,
    "bytesPerFrame": 0,
    "bitsPerChannel": 0,
    "formatFlags": 0,
    "reserved": 0,
}
_PLAYER_DESCRIPTION = {
    "$class": "AudioDescription",
    "$group": "com.apple.ace.assistant",
    "$v": ACE_VERSION,
    "format": "AudioFormatLinearPCM",
    "formatID": 1819304813,
    "sampleRate": 48000.0,
    "framesPerPacket": 1,
    "channelsPerFrame": 1,
    "bytesPerPacket": 2,
    "bytesPerFrame": 2,
    "bitsPerChannel": 16,
    "formatFlags": 12,
    "reserved": 0,
}
_DEFAULT_VOICE = {
    "$class": "SpeechSynthesisVoice",
    "$group": "com.apple.ace.tts",
    "$v": ACE_VERSION,
    "languageCode": "zh_CN",
    "gender": "Female",
    "name": "linfei",
    "type": "Neural",
    "quality": "premium",
    "useServer": False,
}


def new_ace_id() -> str:
    return str(uuid.uuid4())


def plist_to_frame(obj: dict[str, Any]) -> Frame:
    payload = plistlib.dumps(obj, fmt=plistlib.FMT_BINARY, sort_keys=False)
    return Frame(2, len(payload), payload)


def _callback(code: int, refs: list[str]) -> dict[str, Any]:
    return {
        "$class": "ResultCallback",
        "$group": "com.apple.ace.system",
        "$v": ACE_VERSION,
        "code": code,
        "commandReferences": refs,
        "commands": [],
    }


@dataclass
class StreamTemplate:
    """Voice fields copied from an Apple SpeechSynthesisStreamingBegin, when one was seen."""

    voice: dict[str, Any] = field(default_factory=lambda: dict(_DEFAULT_VOICE))
    resource: dict[str, Any] | None = None

    @classmethod
    def from_begin(cls, begin: dict[str, Any]) -> "StreamTemplate":
        voice = begin.get("speechSynthesisVoice")
        resource = begin.get("speechSynthesisResource")
        return cls(
            voice=dict(voice) if isinstance(voice, dict) else dict(_DEFAULT_VOICE),
            resource=dict(resource) if isinstance(resource, dict) else None,
        )


# Apple's own Begin for a long answer it streamed in 15 batches over 2.5 s (capture
# 2026-12-24); its short, all-at-once answers carry 0.0. Our voice may arrive in batches.
STREAMING_BUFFER_S = 0.4


def tts_begin_frame(request_ace_id: str, stream_id: str, text: str, template: StreamTemplate,
                    buffer_s: float = STREAMING_BUFFER_S) -> Frame:
    begin: dict[str, Any] = {
        "$class": "SpeechSynthesisStreamingBegin",
        "$group": "com.apple.ace.tts",
        "$v": ACE_VERSION,
        "aceId": new_ace_id(),
        "streamingRefId": request_ace_id,
        "streamId": stream_id,
        "text": text,
        "speechSynthesisVoice": template.voice,
        "decoderStreamDescription": dict(_DECODER_DESCRIPTION),
        "playerStreamDescription": dict(_PLAYER_DESCRIPTION),
        "streamingPlaybackBufferSize": buffer_s,
    }
    if template.resource is not None:
        begin["speechSynthesisResource"] = template.resource
    return plist_to_frame(begin)


def tts_chunk_frames(
    request_ace_id: str, stream_id: str, packets: list[bytes], first_index: int
) -> list[Frame]:
    """PACKETS_PER_CHUNK packets per chunk (the last may hold fewer), indexes counting on."""
    frames = []
    for offset, start in enumerate(range(0, len(packets), PACKETS_PER_CHUNK)):
        frames.append(
            plist_to_frame(
                {
                    "$class": "SpeechSynthesisStreamingChunk",
                    "$group": "com.apple.ace.tts",
                    "$v": ACE_VERSION,
                    "aceId": new_ace_id(),
                    "streamingRefId": request_ace_id,
                    "streamId": stream_id,
                    "index": first_index + offset,
                    "audioData": pack_audio_packets(packets[start : start + PACKETS_PER_CHUNK]),
                }
            )
        )
    return frames


def tts_end_frame(request_ace_id: str, stream_id: str, count: int) -> Frame:
    return plist_to_frame(
        {
            "$class": "SpeechSynthesisStreamingEnd",
            "$group": "com.apple.ace.tts",
            "$v": ACE_VERSION,
            "aceId": new_ace_id(),
            "streamingRefId": request_ace_id,
            "streamId": stream_id,
            "count": count,
            "errorCode": 200,
        }
    )


def own_reply_head(
    request_ace_id: str,
    turn_id: str | None,
    execute_callbacks_id: str,
    text: str,
    stream_id: str | None,
    listen_after: bool = False,
) -> list[Frame]:
    """A spoken turn up to its voice: one utterance view, then RequestCompleted.

    execute_callbacks_id must be the id Apple's ResultCandidate callback names; the
    HomePod asks for exactly that object (GetResultObjects) once it selects the result.
    With stream_id the voice follows as that TTS stream; without it the view is spoken by
    the HomePod's own voice. listen_after: the HomePod listens again once it has spoken
    (Apple's views carry it in the Completion and Summary phases alike).
    """
    has_audio = stream_id is not None
    view_cmd_id = new_ace_id()
    wait_id = new_ace_id()
    done_id = new_ace_id()
    presynth: dict[str, Any] = {
        "$class": "PreSynthesizeTTS",
        "$group": "com.apple.ace.system",
        "$v": ACE_VERSION,
        "aceId": new_ace_id(),
        "refId": request_ace_id,
        "dialogStrings": [text],
    }
    if has_audio:
        presynth["streamIds"] = [stream_id]
    completed: dict[str, Any] = {
        "$class": "RequestCompleted",
        "$group": "com.apple.ace.system",
        "$v": ACE_VERSION,
        "aceId": done_id,
        "refId": request_ace_id,
        "callbacks": [],
    }
    if turn_id:
        completed["turnId"] = turn_id
    objects = {
        "$class": "AddResultObjects",
        "$group": "com.apple.ace.system",
        "$v": ACE_VERSION,
        "aceId": new_ace_id(),
        "refId": request_ace_id,
        "objects": [
            {
                "$class": "AddViews",
                "$group": "com.apple.ace.assistant",
                "$v": ACE_VERSION,
                "aceId": view_cmd_id,
                "refId": request_ace_id,
                "dialogPhase": "Completion",
                "displayTarget": "PrimaryDisplay",
                "temporary": False,
                "requiresResponse": False,
                "immersiveExperience": False,
                "scrollToTop": False,
                "supplemental": False,
                "persistentAcrossInvocations": False,
                "mutatingCommand": True,
                "views": [
                    {
                        "$class": "AssistantUtteranceView",
                        "$group": "com.apple.ace.assistant",
                        "$v": ACE_VERSION,
                        "aceId": new_ace_id(),
                        "text": text,
                        "speakableText": text,
                        "canUseServerTTS": has_audio,
                        "isTransient": False,
                        "canBeRefreshed": False,
                        "preserveResultSpaceIfPossible": False,
                        "listenAfterSpeaking": listen_after,
                    }
                ],
            },
            {
                "$class": "WaitForCommands",
                "$group": "com.apple.ace.system",
                "$v": ACE_VERSION,
                "aceId": wait_id,
                "refId": request_ace_id,
                "commandAceIds": [view_cmd_id],
                "callbacks": [_callback(0, [done_id])],
            },
            completed,
        ],
    }
    execute = {
        "$class": "AddResultObjects",
        "$group": "com.apple.ace.system",
        "$v": ACE_VERSION,
        "aceId": new_ace_id(),
        "refId": request_ace_id,
        "usefulnessScore": 100,
        "objects": [
            {
                "$class": "ExecuteCallbacks",
                "$group": "com.apple.ace.system",
                "$v": ACE_VERSION,
                "aceId": execute_callbacks_id,
                "refId": request_ace_id,
                "callbacks": [_callback(0, [view_cmd_id, wait_id])],
            }
        ],
    }
    return [plist_to_frame(presynth), plist_to_frame(objects), plist_to_frame(execute)]


def result_callback_ids(result_candidate: dict[str, Any]) -> list[str]:
    """Ids a ResultCandidate's success callbacks point at (the ExecuteCallbacks object)."""
    ids: list[str] = []
    for callback in result_candidate.get("callbacks") or []:
        if not isinstance(callback, dict) or callback.get("code", 0) != 0:
            continue
        for ref in callback.get("commandReferences") or []:
            if isinstance(ref, str) and ref not in ids:
                ids.append(ref)
    return ids


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def recognition_text(recognition: Any) -> str:
    """Best transcript from a Recognition: first utterance's interpretation choices, wake word dropped."""
    if not isinstance(recognition, dict):
        return ""
    phrases = recognition.get("phrases") or []
    utterances = recognition.get("utterances") or []
    indices: list[int] = []
    if utterances and isinstance(utterances[0], dict):
        indices = [i for i in utterances[0].get("interpretationIndices") or [] if isinstance(i, int)]
    words: list[str] = []
    for pos, phrase in enumerate(phrases):
        interps = phrase.get("interpretations") if isinstance(phrase, dict) else None
        if not interps:
            continue
        choice = indices[pos] if pos < len(indices) and indices[pos] < len(interps) else 0
        for token in interps[choice].get("tokens") or []:
            text = str(token.get("text", "")) if isinstance(token, dict) else ""
            if text:
                words.append(text)
    while words and words[0].strip().lower().strip(",，") in WAKE_WORDS:
        words.pop(0)
    out = ""
    for word in words:
        if out and not (_has_cjk(out[-1]) or _has_cjk(word[0])):
            out += " "
        out += word
    return out


@dataclass
class SiriObservation:
    """What Apple answered in one turn, collected for the follow-up report."""

    transcript: str = ""
    dialog_strings: list[str] = field(default_factory=list)
    view_texts: list[str] = field(default_factory=list)
    domain: str = ""
    object_classes: list[str] = field(default_factory=list)
    tts_packets: list[bytes] = field(default_factory=list)
    tts_text: str = ""

    def observe(self, obj: dict[str, Any]) -> None:
        cls = obj.get("$class")
        if cls == "ResultCandidate" and not self.transcript:
            self.transcript = recognition_text(obj.get("recognition"))
        elif cls == "AceDomainSignal" and isinstance(obj.get("domain"), str):
            self.domain = obj["domain"]
        elif cls == "PreSynthesizeTTS":
            self.dialog_strings += [s for s in obj.get("dialogStrings") or [] if isinstance(s, str)]
        elif cls == "AddResultObjects":
            for item in obj.get("objects") or []:
                if isinstance(item, dict):
                    self._observe_object(item)
        elif cls == "SpeechSynthesisStreamingBegin" and isinstance(obj.get("text"), str):
            self.tts_text = obj["text"]
        elif cls == "SpeechSynthesisStreamingChunk":
            data = obj.get("audioData")
            if isinstance(data, bytes):
                try:
                    self.tts_packets += parse_audio_packets(data)
                except ValueError:
                    pass

    def _observe_object(self, item: dict[str, Any]) -> None:
        cls = str(item.get("$class", ""))
        label = cls
        if cls == "AddViews":
            phase = item.get("dialogPhase")
            if phase:
                label = f"{cls}({phase})"
            # Error-phase views are fallbacks the HomePod uses only if its own execution fails.
            if phase != "Error":
                for view in item.get("views") or []:
                    if isinstance(view, dict) and isinstance(view.get("speakableText"), str):
                        self.view_texts.append(view["speakableText"])
        elif cls == "SpeechRecognized" and not self.transcript:
            self.transcript = recognition_text(item.get("recognition"))
        if cls:
            self.object_classes.append(label)

    @property
    def reply_text(self) -> str:
        if self.dialog_strings:
            return " ".join(self.dialog_strings)
        if self.tts_text:
            return self.tts_text
        return " ".join(self.view_texts)

    @property
    def summary(self) -> str:
        parts = []
        if self.domain:
            parts.append(f"domain={self.domain}")
        if self.object_classes:
            parts.append("objects=" + ",".join(self.object_classes))
        return "; ".join(parts)
