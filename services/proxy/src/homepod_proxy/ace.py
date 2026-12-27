from __future__ import annotations

import base64
import datetime as _dt
import plistlib
import zlib
from dataclasses import dataclass
from typing import Any

MAGIC = b"\xaa\xcc\xee\x02"
CONTROL_TYPES = (3, 4)


class AceFormatError(ValueError):
    """Raised when an ACE stream cannot be decompressed or framed."""


@dataclass(frozen=True)
class Frame:
    type: int
    value: int
    payload: bytes | None = None


def frame_to_bytes(frame: Frame) -> bytes:
    if frame.type in CONTROL_TYPES:
        return bytes([frame.type]) + (frame.value & 0xFFFFFFFF).to_bytes(4, "big")
    payload = frame.payload or b""
    return bytes([frame.type]) + len(payload).to_bytes(4, "big") + payload


def plist_frame(obj: Any) -> bytes:
    payload = plistlib.dumps(obj, fmt=plistlib.FMT_BINARY, sort_keys=False)
    return bytes([2]) + len(payload).to_bytes(4, "big") + payload


def parse_buffered_frames(buffer: bytearray) -> list[Frame]:
    frames: list[Frame] = []
    while len(buffer) >= 5:
        typ = buffer[0]
        value = int.from_bytes(buffer[1:5], "big")
        if typ in CONTROL_TYPES:
            frames.append(Frame(typ, value, None))
            del buffer[:5]
            continue
        total = 5 + value
        if len(buffer) < total:
            break
        payload = bytes(buffer[5:total])
        del buffer[:total]
        frames.append(Frame(typ, value, payload))
    return frames


class AceStreamDecoder:
    """Incremental decoder for one direction of an ACE long-lived stream."""

    def __init__(self) -> None:
        self._header = bytearray()
        self._started = False
        self._dec: Any = None
        self._buffer = bytearray()
        self.input_bytes = 0
        self.frame_count = 0

    def feed(self, data: bytes) -> list[Frame]:
        if not data:
            return []
        self.input_bytes += len(data)
        if not self._started:
            self._header.extend(data)
            if len(self._header) < 4:
                return []
            if bytes(self._header[:4]) != MAGIC:
                raise AceFormatError(
                    f"unexpected ACE magic: {bytes(self._header[:4]).hex()}"
                )
            data = bytes(self._header[4:])
            self._header.clear()
            self._started = True
            self._dec = zlib.decompressobj()
        if self._dec is None:
            raise AceFormatError("ACE decoder used before magic was received")
        try:
            decompressed = self._dec.decompress(data)
        except zlib.error as exc:
            raise AceFormatError(f"ACE zlib error: {exc}") from exc
        if decompressed:
            self._buffer.extend(decompressed)
        frames = parse_buffered_frames(self._buffer)
        self.frame_count += len(frames)
        return frames


class AceStreamEncoder:
    """Incremental encoder for an ACE stream (magic + zlib + frames)."""

    def __init__(self, level: int = 6) -> None:
        self._comp = zlib.compressobj(level)
        self._started = False
        self.output_bytes = 0

    def encode(self, frames: list[Frame]) -> bytes:
        if not frames:
            return b""
        out = bytearray()
        if not self._started:
            out.extend(MAGIC)
            self._started = True
        for frame in frames:
            out.extend(self._comp.compress(frame_to_bytes(frame)))
        out.extend(self._comp.flush(zlib.Z_SYNC_FLUSH))
        self.output_bytes += len(out)
        return bytes(out)

    def flush(self) -> bytes:
        if not self._started:
            return b""
        out = self._comp.flush(zlib.Z_FINISH)
        self.output_bytes += len(out)
        return out


def decode_plist_frame(frame: Frame) -> Any:
    if frame.type != 2 or frame.payload is None:
        raise AceFormatError("frame is not a plist frame")
    try:
        return plistlib.loads(frame.payload)
    except Exception as exc:
        raise AceFormatError(f"invalid binary plist payload: {exc}") from exc


def vlq_encode(number: int) -> bytes:
    if number < 0:
        raise ValueError("VLQ number must be non-negative")
    parts = [number & 0x7F]
    number >>= 7
    while number:
        parts.append((number & 0x7F) | 0x80)
        number >>= 7
    return bytes(reversed(parts))


def parse_audio_packets(data: bytes) -> list[bytes]:
    """Split Siri audioData (big-endian base-128 VLQ length + packet) into packets."""
    packets: list[bytes] = []
    offset = 0
    length = len(data)
    while offset < length:
        value = 0
        consumed = 0
        while True:
            if offset >= length:
                raise AceFormatError("truncated VLQ length in audioData")
            byte = data[offset]
            offset += 1
            consumed += 1
            if consumed > 8:
                raise AceFormatError("VLQ length is too long")
            value = (value << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
        if value <= 0 or offset + value > length:
            raise AceFormatError(
                f"invalid audio packet length {value} at offset {offset}"
            )
        packets.append(data[offset : offset + value])
        offset += value
    return packets


def pack_audio_packets(packets: list[bytes]) -> bytes:
    return b"".join(vlq_encode(len(packet)) + packet for packet in packets)


def to_jsonable(value: Any) -> Any:
    """Convert plist values to JSON-safe values without losing binary data."""
    if isinstance(value, bytes):
        return {"$base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, bytearray):
        return to_jsonable(bytes(value))
    if isinstance(value, _dt.datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, plistlib.UID):
        return {"$uid": value.data}
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def parse_speech_packets(payload: bytes) -> tuple[str, list[bytes]]:
    """Split a type 7 speech frame into its request reference and raw Opus packets.

    Layout seen in HomePod captures (2026-12-23): u8 refId length, refId (ASCII),
    u16 cumulative packet count, u16 packet count, then per packet u16 length + bytes.
    """
    if not payload:
        raise AceFormatError("empty speech frame")
    ref_len = payload[0]
    offset = 1 + ref_len
    if len(payload) < offset + 4:
        raise AceFormatError("truncated speech frame header")
    ref_id = payload[1:offset].decode("ascii", errors="replace")
    count = int.from_bytes(payload[offset + 2 : offset + 4], "big")
    offset += 4
    packets: list[bytes] = []
    for _ in range(count):
        if offset + 2 > len(payload):
            raise AceFormatError("truncated speech packet length")
        size = int.from_bytes(payload[offset : offset + 2], "big")
        offset += 2
        if size <= 0 or offset + size > len(payload):
            raise AceFormatError(f"invalid speech packet length {size}")
        packets.append(payload[offset : offset + size])
        offset += size
    if offset != len(payload):
        raise AceFormatError("trailing bytes in speech frame")
    return ref_id, packets
