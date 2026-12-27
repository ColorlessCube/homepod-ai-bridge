"""与上游约定的音频格式：48 kHz、单声道、每包 20 毫秒的 Opus。"""

import base64

import numpy as np
import pytest
from conftest import ask

from homepod_brain.audio import encode_ogg_opus, split_ogg_opus, to_pcm
from homepod_brain.models import AudioClip


def tone(rate: int, seconds: float) -> np.ndarray:
    return (np.sin(2 * np.pi * 440 * np.arange(int(rate * seconds)) / rate) * 12000).astype(np.int16)


def dominant_hz(pcm: np.ndarray, rate: int) -> float:
    return np.argmax(np.abs(np.fft.rfft(pcm))) * rate / len(pcm)


@pytest.mark.parametrize("rate", [16000, 24000, 44100, 48000])
def test_every_packet_is_one_20ms_mono_frame(rate):
    packets, pre_skip = split_ogg_opus(encode_ogg_opus(tone(rate, 1.013), rate))
    # RFC 6716 第 3.1 节：首字节高 5 位是编码配置，第 3 位是立体声，低 2 位是帧数
    for toc in (packet[0] for packet in packets):
        assert toc >> 3 in {1, 5, 9, 13, 15, 19, 23, 27, 31}  # 时长为 20 毫秒的配置
        assert toc & 0b111 == 0
    assert 51 <= len(packets) <= 53  # 1.013 秒补齐到 20 毫秒，加上编码器自身的延迟
    assert pre_skip == 312


def test_bare_packets_from_upstream_can_be_decoded():
    packets, _ = split_ogg_opus(encode_ogg_opus(tone(16000, 1), 16000))
    pcm = to_pcm(AudioClip("opus", packets=packets), 16000)
    assert abs(len(pcm) - 16000) < 800
    assert abs(dominant_hz(pcm, 16000) - 440) < 5


async def test_reply_audio_is_the_same_inline_and_by_reference(brain):
    client = await brain()
    audio = (await ask(client, text="打开喂食器"))["audio"]
    assert (audio["codec"], audio["sample_rate"], audio["channels"], audio["frame_ms"]) == ("opus", 48000, 1, 20)
    by_reference = await (await client.get(audio["url"], params={"format": "packets"})).json()
    assert by_reference["packets_base64"] == audio["packets_base64"]
    assert len(audio["packets_base64"]) == audio["packet_count"]

    ogg = await (await client.get(audio["url"])).read()
    assert [base64.b64encode(p).decode() for p in split_ogg_opus(ogg)[0]] == audio["packets_base64"]

    repeat = await ask(client, text="打开喂食器", include_audio=False)
    assert repeat["audio"]["id"] == audio["id"] and "packets_base64" not in repeat["audio"]
