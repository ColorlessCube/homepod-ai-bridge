"""HTTP client for the voice service (POST /v1/process and POST /v1/requests/{id}), and
the reply plan both its HTTP and streaming forms return.

Every call is sent exactly once: http.client neither retries nor follows redirects,
and a resubmitted request would repeat device actions on the service side.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

APPLE_REPLY_VALUES = ("use", "replace_voice", "discard")
PLAN_MODES = (
    "passthrough",
    "rewrite_text_own_tts",
    "own_reply_own_tts",
    "own_reply_keep_siri_tts",
    "error",
    "homepod_control",  # with apple_reply discard: the HomePod carries out `homekit` itself
)
HOMEKIT_ACTIONS = ("on", "off")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
OUTPUT_SAMPLE_RATE = 48000
OPUS_SAMPLES_PER_PACKET = 960


class BrainError(Exception):
    """The call failed or its answer cannot be used; the caller falls back to Apple's reply."""


class BrainClient:
    def __init__(self, base_url: str, token: str, timeout_s: float) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"invalid voice service URL: {base_url!r}")
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port
        self._prefix = parts.path.rstrip("/")
        self._token = token
        self.timeout_s = timeout_s

    def process(self, body: dict[str, Any]) -> dict[str, Any]:
        status, payload = self._post("/v1/process", body)
        if status != 200:
            raise BrainError(f"process HTTP {status} {payload.get('error', '')}".rstrip())
        return payload

    def report(self, request_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """Returns the updated plan, or None when the service no longer knows the request."""
        status, payload = self._post(f"/v1/requests/{quote(request_id, safe='')}", body)
        if status == 404:
            return None
        if status != 200:
            raise BrainError(f"report HTTP {status} {payload.get('error', '')}".rstrip())
        return payload

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn_cls = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        conn = conn_cls(self._host, self._port, timeout=self.timeout_s)
        try:
            conn.request(
                "POST",
                self._prefix + path,
                body=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._token}",
                },
            )
            response = conn.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise BrainError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise BrainError("response too large")
        if status != 200:
            return status, {"error": raw[:300].decode("utf-8", errors="replace")}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BrainError(f"unparseable response: {exc}") from exc
        if not isinstance(payload, dict):
            raise BrainError("response is not an object")
        return status, payload


@dataclass(frozen=True)
class ReplyPlan:
    apple_reply: str
    mode: str
    text: str
    packets: tuple[bytes, ...] | None
    degraded: tuple[str, ...] = ()
    # Streamed form: the audio follows the plan in separate messages; the first
    # skip_packets of them are dropped.
    streamed: bool = False
    skip_packets: int = 0
    # Packets the audio will have, when the plan says (it may not).
    audio_length: int | None = None
    # homepod_control: (name, action) items; None when the list is missing or malformed.
    homekit: tuple[tuple[str, str], ...] | None = None
    # Our own reply: the HomePod listens again once it has spoken.
    listen_after: bool = False


def _audio_format_ok(audio: dict[str, Any]) -> bool:
    return (
        audio.get("codec", "opus") == "opus"
        and audio.get("sample_rate", OUTPUT_SAMPLE_RATE) == OUTPUT_SAMPLE_RATE
        and audio.get("channels", 1) == 1
        and audio.get("frame_ms", 20) == 20
    )


def skip_packet_count(audio: dict[str, Any]) -> int:
    # ACE stream descriptions carry no pre-skip; a whole packet is the smallest unit we can drop.
    # The service's usual 312 samples (6.5 ms) stays in the first packet.
    pre_skip = audio.get("pre_skip") or 0
    if isinstance(pre_skip, int) and not isinstance(pre_skip, bool) and pre_skip > 0:
        return pre_skip // OPUS_SAMPLES_PER_PACKET
    return 0


def decode_packets(encoded: Any) -> list[bytes] | None:
    """A packets_base64 list as bytes; None if any item is not a non-empty base64 packet."""
    if not isinstance(encoded, list):
        return None
    packets: list[bytes] = []
    for item in encoded:
        if not isinstance(item, str):
            return None
        try:
            packet = base64.b64decode(item, validate=True)
        except (binascii.Error, ValueError):
            return None
        if not packet:
            return None
        packets.append(packet)
    return packets


def decode_audio(audio: Any) -> tuple[bytes, ...] | None:
    """Plan audio as 48 kHz mono 20 ms Opus packets, leading pre_skip packets dropped."""
    if not isinstance(audio, dict) or not _audio_format_ok(audio):
        return None
    packets = decode_packets(audio.get("packets_base64"))
    if not packets:
        return None
    return tuple(packets[skip_packet_count(audio) :]) or None


def audio_length(audio: Any) -> int | None:
    if not isinstance(audio, dict):
        return None
    count, duration = audio.get("packet_count"), audio.get("duration_ms")
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        return count
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
        return int(-(-duration // 20))
    return None


def parse_homekit(items: Any) -> tuple[tuple[str, str], ...] | None:
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            return None
        name, action = item.get("name"), item.get("action")
        if not isinstance(name, str) or not name or action not in HOMEKIT_ACTIONS:
            return None
        out.append((name, action))
    return tuple(out)


def parse_plan(payload: Any, streamed: bool = False) -> ReplyPlan:
    """streamed: the plan came over the stream, so its audio (if any) follows separately."""
    if not isinstance(payload, dict):
        raise BrainError("plan is not an object")
    apple_reply = payload.get("apple_reply")
    if apple_reply not in APPLE_REPLY_VALUES:
        raise BrainError(f"unknown apple_reply {apple_reply!r}")
    mode = payload.get("mode")
    if mode not in PLAN_MODES:
        raise BrainError(f"unknown mode {mode!r}")
    text = payload.get("text")
    if text is not None and not isinstance(text, str):
        raise BrainError("text is not a string")
    degraded = payload.get("degraded") or []
    audio = payload.get("audio")
    audio_follows = streamed and isinstance(audio, dict) and _audio_format_ok(audio)
    return ReplyPlan(
        apple_reply=apple_reply,
        mode=mode,
        text=text or "",
        packets=None if streamed else decode_audio(audio),
        degraded=tuple(str(item) for item in degraded) if isinstance(degraded, list) else (),
        streamed=audio_follows,
        skip_packets=skip_packet_count(audio) if audio_follows else 0,
        audio_length=audio_length(audio),
        homekit=parse_homekit(payload.get("homekit")) if mode == "homepod_control" else None,
        listen_after=payload.get("listen_after") is True,
    )


def opus_audio_field(packets: list[bytes], sample_rate: int) -> dict[str, Any]:
    return {
        "encoding": "opus",
        "sample_rate": sample_rate,
        "channels": 1,
        "packets_base64": [base64.b64encode(p).decode("ascii") for p in packets],
    }
