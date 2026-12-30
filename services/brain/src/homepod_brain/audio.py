"""音频格式转换：上游送来的编码解成采样，合成出来的声音编成 Opus。"""

from __future__ import annotations

import io
import time
import wave
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from fractions import Fraction

import av
import numpy as np

from .models import AudioClip

OPUS_RATE = 48000
FRAME_MS = 20
FRAME_SAMPLES = OPUS_RATE * FRAME_MS // 1000


class AudioError(Exception):
    """音频无法解码。"""


def to_pcm(clip: AudioClip, rate: int) -> np.ndarray:
    """解成指定采样率的单声道 int16 采样。"""
    if clip.encoding == "opus":
        return OpusReader(clip.channels, rate).read(clip.packets, last=True)
    with _decoding(clip.encoding):
        return _resample(_wrap_pcm(clip) if clip.encoding == "pcm_s16le" else _decode_container(clip.data), rate)


class OpusReader:
    """把裸 Opus 包解成单声道 int16 采样，可以来一批解一批。"""

    def __init__(self, channels: int, rate: int) -> None:
        self._decoder = av.CodecContext.create("opus", "r")
        self._decoder.sample_rate = OPUS_RATE  # Opus 总能按 48 kHz 解码，与编码时的采样率无关
        self._decoder.layout = "stereo" if channels == 2 else "mono"
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)

    def read(self, packets: Iterable[bytes], last: bool = False) -> np.ndarray:
        """last 表示后面没有了，把还留在重采样器里的也取出来。"""
        with _decoding("opus"):
            frames = [frame for packet in packets for frame in self._decoder.decode(av.Packet(packet))]
            return _pass_through(self._resampler, [*frames, None] if last else frames)


class Mp3Reader:
    """把 MP3 解成 48 kHz 单声道 int16 采样，来一段解一段。"""

    def __init__(self) -> None:
        self._decoder = av.CodecContext.create("mp3", "r")
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=OPUS_RATE)

    def read(self, data: bytes, last: bool = False) -> np.ndarray:
        with _decoding("mp3"):
            packets = self._decoder.parse(data)
            if last:
                packets += [*self._decoder.parse(b""), None]
            frames = [frame for packet in packets for frame in self._decoder.decode(packet)]
            return _pass_through(self._resampler, [*frames, None] if last else frames)


class PcmReader:
    """把没有文件头的 16 位单声道采样换成 48 kHz，来一段换一段；一段可以断在一个采样的中间。"""

    def __init__(self, rate: int) -> None:
        self._rate = rate
        self._rest = b""
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=OPUS_RATE)

    def read(self, data: bytes, last: bool = False) -> np.ndarray:
        data = self._rest + data
        whole = len(data) // 2 * 2
        self._rest = data[whole:]
        frames = [_frame(np.frombuffer(data[:whole], "<i2"), self._rate)] if whole else []
        return _pass_through(self._resampler, [*frames, None] if last else frames)


@contextmanager
def _decoding(encoding: str) -> Iterator[None]:
    try:
        yield
    except (av.FFmpegError, ValueError, IndexError) as exc:
        raise AudioError(f"无法解码 {encoding} 音频：{type(exc).__name__}") from exc


def to_wav(pcm: np.ndarray, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.astype("<i2").tobytes())
    return buffer.getvalue()


def level_dbfs(pcm: np.ndarray) -> float:
    """整段的均方根音量；空音频和全零返回 -120。"""
    if not pcm.size:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(pcm.astype(np.float64)))))
    return max(-120.0, 20 * np.log10(rms / 32768)) if rms else -120.0


class OpusWriter:
    """把 48 kHz 单声道采样编成每包 20 毫秒的 Opus，来一段编一段；同时装进一份完整的 Ogg。"""

    def __init__(self, bitrate: int = 32000) -> None:
        self._file = io.BytesIO()
        self._ogg = av.open(self._file, "w", format="ogg")
        self._stream = self._ogg.add_stream(
            "libopus",
            rate=OPUS_RATE,
            layout="mono",
            options={"frame_duration": str(FRAME_MS), "application": "voip", "b": str(bitrate)},
        )
        self._stream.codec_context.open()
        self.pre_skip = _pre_skip(self._stream)
        self._rest = np.zeros(0, np.int16)  # 还不够一包的
        self._written = 0
        self.voice_at: float | None = None
        self.voice_offset_ms: int | None = None

    def write(self, pcm: np.ndarray) -> list[bytes]:
        pcm = np.concatenate([self._rest, pcm])
        whole = len(pcm) // FRAME_SAMPLES * FRAME_SAMPLES
        self._rest = pcm[whole:]
        if not whole:
            return []
        samples = pcm[:whole]
        packets = self._encode(samples)
        # 在实际编码的幅度上计时，流式等待期间写入的静音不算人声。
        if self.voice_at is None:
            audible = np.abs(samples.astype(np.int32)) > 250
            if audible.any():
                self.voice_at = time.monotonic()
                offset = self._written - whole + int(audible.argmax())
                self.voice_offset_ms = round(offset * 1000 / OPUS_RATE)
        return packets

    def close(self) -> tuple[list[bytes], bytes]:
        """返回最后几包和整份 Ogg；不够一包的用静音补齐。"""
        packets = self.write(np.zeros(-len(self._rest) % FRAME_SAMPLES, np.int16))
        packets += self._encode(None)
        self._ogg.close()
        return packets, self._file.getvalue()

    def _encode(self, pcm: np.ndarray | None) -> list[bytes]:
        """None 表示后面没有了，把编码器里剩下的也取出来。"""
        frame = None
        if pcm is not None:
            frame = _frame(pcm, OPUS_RATE)
            frame.pts, frame.time_base = self._written, Fraction(1, OPUS_RATE)
            self._written += len(pcm)
        packets = self._stream.encode(frame)
        content = [bytes(packet) for packet in packets]  # 装进 Ogg 之后就取不到了
        self._ogg.mux(packets)
        return content


def encode_ogg_opus(pcm: np.ndarray, rate: int, bitrate: int = 32000) -> bytes:
    writer = OpusWriter(bitrate)
    writer.write(_resample([_frame(pcm, rate)], OPUS_RATE))
    return writer.close()[1]


def split_ogg_opus(ogg: bytes) -> tuple[tuple[bytes, ...], int]:
    """从 Ogg 里取出裸 Opus 包和文件头里的 pre-skip。"""
    with av.open(io.BytesIO(ogg)) as source:
        stream = source.streams.audio[0]
        return tuple(bytes(packet) for packet in source.demux(stream) if packet.size), _pre_skip(stream)


def chime_pcm(duration_s: float = 0.35) -> np.ndarray:
    """约 0.35 秒、柔和的短确认音，48 kHz 单声道 int16；启动时编成 Opus 复用。"""
    total = round(OPUS_RATE * duration_s)
    t = np.arange(total, dtype=np.float64) / OPUS_RATE

    def note(start: float, hz: float, decay: float, weight: float) -> np.ndarray:
        age = np.maximum(0.0, t - start)
        active = t >= start
        attack = np.minimum(1.0, age / 0.012)
        envelope = active * (0.5 - 0.5 * np.cos(np.pi * attack)) * np.exp(-age / decay)
        tone = np.sin(2 * np.pi * hz * age) + 0.12 * np.sin(4 * np.pi * hz * age)
        return weight * envelope * tone

    wave_f = note(0.0, 587.33, 0.09, 0.8) + note(0.085, 880.0, 0.11, 1.0)
    tail = min(total, OPUS_RATE // 50)  # 末尾 20 毫秒淡出到零，不留截断声
    wave_f[-tail:] *= np.linspace(1.0, 0.0, tail)
    peak = float(np.max(np.abs(wave_f))) or 1.0
    return np.clip(wave_f / peak * 8200, -32768, 32767).astype(np.int16)


def fade_in(pcm: np.ndarray, samples: int = 240) -> np.ndarray:
    """开头 5 毫秒从零淡入，接在静音后面时不会出现阶跃爆音。"""
    n = min(samples, len(pcm))
    if not n:
        return pcm
    out = pcm.copy()
    out[:n] = np.round(out[:n].astype(np.float64) * np.linspace(0.0, 1.0, n)).astype(np.int16)
    return out


def _pre_skip(stream: av.AudioStream) -> int:
    """播放时开头要丢掉的采样数，写在 Opus 的文件头里。"""
    return int.from_bytes(bytes(stream.codec_context.extradata)[10:12], "little")


def _decode_container(data: bytes) -> list[av.AudioFrame]:
    with av.open(io.BytesIO(data)) as source:
        return list(source.decode(source.streams.audio[0]))


def _wrap_pcm(clip: AudioClip) -> list[av.AudioFrame]:
    samples = np.frombuffer(clip.data, "<i2")
    if clip.channels > 1:
        samples = samples.reshape(-1, clip.channels).mean(axis=1).astype(np.int16)
    return [_frame(samples, clip.sample_rate)] if samples.size else []


def _frame(pcm: np.ndarray, rate: int) -> av.AudioFrame:
    frame = av.AudioFrame.from_ndarray(pcm.astype(np.int16)[None, :], format="s16", layout="mono")
    frame.sample_rate = rate
    return frame


def _resample(frames: list[av.AudioFrame], rate: int) -> np.ndarray:
    return _pass_through(av.AudioResampler(format="s16", layout="mono", rate=rate), [*frames, None])


def _pass_through(resampler: av.AudioResampler, frames: list[av.AudioFrame | None]) -> np.ndarray:
    """None 表示后面没有了。"""
    chunks = [np.zeros(0, np.int16)]
    for frame in frames:
        if frame:
            frame.pts = None
        chunks += [out.to_ndarray()[0] for out in resampler.resample(frame)]
    return np.concatenate(chunks)
