"""Edge 首次出声前可以重试，出声后不能把同一句重新念一次。"""

import asyncio
from collections import OrderedDict

import numpy as np
import pytest

from homepod_brain.audio import FRAME_SAMPLES
from homepod_brain.config import EdgeTts, ToneTts, Tts
from homepod_brain.tts import Speaker, edge
from homepod_brain.usage import Usage

_VOICE = "zh-CN-XiaoxiaoNeural"
_TEXT = "今天是星期三。"


@pytest.fixture
def speech(monkeypatch):
    def make(*attempts, backup=None):
        calls = []
        make.backup = asyncio.Event()
        waiting = asyncio.Event()
        resume = asyncio.Event()

        class Connection:
            def __init__(self, text, voice, *, rate, **kwargs):
                calls.append((text, voice, rate))
                if len(calls) == 2:
                    make.backup.set()
                self.steps = attempts[len(calls) - 1]

            async def stream(self):
                yield {"type": "WordBoundary"}
                for step in self.steps:
                    if step == "wait":
                        waiting.set()
                        await resume.wait()
                    elif isinstance(step, Exception):
                        raise step
                    else:
                        yield {"type": "audio", "data": step}

        class Decoder:
            def read(self, data, last=False):
                return np.array(list(data), dtype=np.int16)

        monkeypatch.setattr(edge.edge_tts, "Communicate", Connection)
        monkeypatch.setattr(edge, "Mp3Reader", Decoder)
        config = EdgeTts(type="edge", voices={"zh": _VOICE}, rate="+4%", timeout_s=8)
        backend = edge.EdgeTtsBackend(config)
        if backup is not None:
            backend._backup = backup
        stream = backend.synthesize(_TEXT, "zh")
        return stream, calls, waiting, resume

    return make


async def collect(stream):
    return [sample async for pcm in stream for sample in pcm.tolist() if sample]


@pytest.mark.parametrize("first", [[ConnectionError()], [], [b""], [b"\x00"], [b"\x00", "wait"]])
async def test_retry_before_first_sound(speech, monkeypatch, first):
    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.03)
    stream, calls, _, _ = speech(first, [b"\x01", b"\x02"])
    async with asyncio.timeout(1):
        assert await collect(stream) == [1, 2]
    assert calls == [(_TEXT, _VOICE, "+4%")] * 2


@pytest.mark.parametrize("attempt", [[], [b"\x00"], [b"", b"\x00"]])
async def test_silence_is_not_success(speech, attempt):
    stream, calls, _, _ = speech(attempt, attempt)
    with pytest.raises(ValueError):
        await collect(stream)
    assert len(calls) == 2


async def test_last_error_propagates_without_third_try(speech):
    stream, calls, _, _ = speech([ConnectionError()], [ConnectionError("unavailable")])
    with pytest.raises(ConnectionError, match="unavailable"):
        await collect(stream)
    assert len(calls) == 2


async def test_both_attempts_stall(speech, monkeypatch):
    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.03)
    stream, calls, _, _ = speech(["wait"], ["wait"])
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await collect(stream)
    assert len(calls) == 2


async def test_first_chunk_streams_before_end_and_disarms_first_audio_timeout(speech, monkeypatch):
    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.03)
    stream, calls, _, resume = speech([b"\x01", "wait", b"\x02"])
    async with asyncio.timeout(1):
        assert (await anext(stream)).tolist() == [1]
        await asyncio.sleep(0.06)
        resume.set()
        assert await collect(stream) == [2]
    assert len(calls) == 1


async def test_no_replay_after_first_sound(speech):
    stream, calls, _, _ = speech([b"\x01", ConnectionError("interrupted")])
    assert (await anext(stream)).tolist() == [1]
    with pytest.raises(ConnectionError, match="interrupted"):
        await collect(stream)
    assert len(calls) == 1


async def test_cancellation_stops_without_retry(speech):
    stream, calls, waiting, _ = speech(["wait"])
    async with asyncio.timeout(1):
        task = asyncio.create_task(collect(stream))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(calls) == 1


@pytest.mark.parametrize("is_edge", [True, False], ids=["edge", "other"])
async def test_only_edge_streams_before_first_sentence_finishes(is_edge):
    """卡住后半句，验证首句发包不依赖计时误差或真实网络。"""
    waiting, resume = asyncio.Event(), asyncio.Event()

    class Voice:
        async def synthesize(self, text, language):
            yield np.full(3 * FRAME_SAMPLES, 5000, np.int16)
            waiting.set()
            await resume.wait()
            yield np.full(3 * FRAME_SAMPLES, 16000, np.int16)

    source = EdgeTts(type="edge", voices={"zh": _VOICE}) if is_edge else ToneTts(type="test")
    config = Tts(order=["voice"], backends={"voice": source}, peak_dbfs=-3, opus_bitrate=32000, cache_entries=2)
    speaker = Speaker(config, {"voice": (Voice(), source)}, OrderedDict(), Usage("UTC"))
    async with asyncio.timeout(1):
        task = asyncio.create_task(speaker.say(_TEXT))
        try:
            await waiting.wait()
            if is_edge:
                audio = await task
                assert audio and audio.packets and not audio.finished
            else:
                assert not task.done()
        finally:
            resume.set()
        audio = await task
        assert audio is not None
        await audio.done()
        assert audio.packets and audio.ogg and not audio.cut


async def test_original_can_finish_if_backup_fails(speech, monkeypatch):
    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.10)
    stream, calls, _, resume = speech(["wait", b"\x01"], [ConnectionError()])
    async with asyncio.timeout(1):
        task = asyncio.create_task(collect(stream))
        await speech.backup.wait()
        resume.set()
        assert await task == [1]


async def test_two_ready_streams_play_one_answer(speech, monkeypatch):
    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.10)
    stream, calls, _, resume = speech(["wait", b"\x01", b"\x02"], ["wait", b"\x03", b"\x04"])
    async with asyncio.timeout(1):
        task = asyncio.create_task(collect(stream))
        await speech.backup.wait()
        resume.set()
        assert await task in ([1, 2], [3, 4])


@pytest.mark.parametrize("fail", [False, True])
async def test_short_phrases_share_request_and_failure_does_not_skip_words(fail):
    from homepod_brain.tts.talk import Talk

    calls = []

    class Voice:
        async def synthesize(self, text, language):
            calls.append(text)
            if fail and len(calls) == 2:
                raise ConnectionError()
            yield np.full(5 * FRAME_SAMPLES, 5000, np.int16)

    source = EdgeTts(type="edge", voices={"zh": _VOICE})
    config = Tts(order=["e"], backends={"e": source}, peak_dbfs=-3, opus_bitrate=32000, cache_entries=2)
    speaker = Speaker(config, {"e": (Voice(), source)}, OrderedDict(), Usage("UTC"))
    await speaker.prepare_notice()
    now = asyncio.get_running_loop().time()
    talk = Talk(speaker, 32000, now + 1.5, lambda _: None)
    talk.arm()
    talk.say("收到，")
    talk.say("这是第二句。")
    if fail:
        talk.say("下面这段是长句。" * 10)
        talk.say("失败后不应单独朗读。")
    talk.close()
    async with asyncio.timeout(1):
        audio = await talk.started()
        assert audio
        await audio.done()
    assert audio.packets and audio.cut is fail
    assert len(calls) == 2 and calls[1].startswith("收到，这是第二句。")
    assert bool(talk.voice_timing(now)) is not fail
    if fail:
        assert not talk.said
        assert "控制台" in calls[0]


@pytest.mark.parametrize("outcome", ["fast", "failed", "slow", "interrupted"])
async def test_azure_only_as_second_source_before_sound(speech, monkeypatch, outcome):
    sent = []

    class Backup:
        async def synthesize(self, text):
            sent.append(text)
            yield np.array([9], dtype=np.int16)

    monkeypatch.setattr(edge, "_FIRST_AUDIO_S", 0.05)
    attempts = {
        "fast": [b"\x01"],
        "failed": [ConnectionError()],
        "slow": ["wait"],
        "interrupted": [b"\x01", ConnectionError()],
    }
    stream, calls, _, _ = speech(attempts[outcome], backup=Backup())
    async with asyncio.timeout(1):
        if outcome == "interrupted":
            assert (await anext(stream)).tolist() == [1]
            with pytest.raises(ConnectionError):
                await collect(stream)
        else:
            assert await collect(stream) == ([1] if outcome == "fast" else [9])
    assert len(calls) == 1
    assert sent == ([_TEXT] if outcome in ("slow", "failed") else [])
