import sys
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from homepod_proxy.ace import (  # noqa: E402
    MAGIC,
    AceFormatError,
    AceStreamDecoder,
    AceStreamEncoder,
    Frame,
    decode_plist_frame,
    pack_audio_packets,
    parse_audio_packets,
    plist_frame,
    to_jsonable,
    vlq_encode,
)


class AceStreamTests(unittest.TestCase):
    def test_frames_roundtrip_across_arbitrary_chunks(self) -> None:
        plist = {
            "$class": "StartSpeechRequest",
            "codec": "OPUS_Mono_16000Hz",
            "data": b"\x00\x01\x02",
        }
        raw_plist = plist_frame(plist)[5:]
        frames = [
            Frame(2, len(raw_plist), raw_plist),
            Frame(3, 1),
            Frame(4, 2),
            Frame(7, 4, b"\xde\xad\xbe\xef"),
            Frame(2, 0, b""),
        ]

        encoder = AceStreamEncoder()
        stream = encoder.encode(frames)
        decoder = AceStreamDecoder()
        got: list[Frame] = []
        for index in range(0, len(stream), 3):
            got.extend(decoder.feed(stream[index : index + 3]))
        self.assertEqual(got, frames)
        parsed = decode_plist_frame(got[0])
        self.assertEqual(parsed["$class"], "StartSpeechRequest")
        self.assertEqual(parsed["data"], b"\x00\x01\x02")

    def test_invalid_magic_raises(self) -> None:
        decoder = AceStreamDecoder()
        with self.assertRaises(AceFormatError):
            decoder.feed(b"nope" + b"\x00" * 8)

    def test_frame_split_across_zlib_flushes(self) -> None:
        comp = zlib.compressobj()
        part1 = MAGIC + comp.compress(b"\x07\x00\x00\x00\x05abc") + comp.flush(
            zlib.Z_SYNC_FLUSH
        )
        part2 = comp.compress(b"de") + comp.flush(zlib.Z_SYNC_FLUSH)
        decoder = AceStreamDecoder()
        self.assertEqual(decoder.feed(part1), [])
        self.assertEqual(decoder.feed(part2), [Frame(7, 5, b"abcde")])


class AudioFramingTests(unittest.TestCase):
    def test_vlq_is_big_endian_base128(self) -> None:
        self.assertEqual(vlq_encode(0), b"\x00")
        self.assertEqual(vlq_encode(127), b"\x7f")
        self.assertEqual(vlq_encode(128), b"\x81\x00")
        self.assertEqual(vlq_encode(300), b"\x82\x2c")

    def test_packets_roundtrip(self) -> None:
        packets = [b"\x01\x02", b"x" * 300, b"z"]
        encoded = pack_audio_packets(packets)
        self.assertEqual(parse_audio_packets(encoded), packets)

    def test_invalid_packet_length_raises(self) -> None:
        with self.assertRaises(AceFormatError):
            parse_audio_packets(b"\x05ab")
        with self.assertRaises(AceFormatError):
            parse_audio_packets(b"\x80")


class JsonableTests(unittest.TestCase):
    def test_binary_and_nested_values(self) -> None:
        value = {"a": b"\xff", "b": [1, "x", None]}
        self.assertEqual(
            to_jsonable(value),
            {"a": {"$base64": "/w=="}, "b": [1, "x", None]},
        )


if __name__ == "__main__":
    unittest.main()
