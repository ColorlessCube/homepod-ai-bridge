"""首段人声不包含保持连接用的静音。"""

import time

import numpy as np

from homepod_brain.audio import FRAME_SAMPLES, OpusWriter
from homepod_brain.tts.talk import Talk


def test_initial_silence_and_subframe_do_not_count():
    writer = OpusWriter()
    assert writer.write(np.zeros(8 * FRAME_SAMPLES, dtype=np.int16))
    assert writer.voice_at is None
    writer.write(np.full(FRAME_SAMPLES // 2, 14, dtype=np.int16))
    assert writer.voice_at is None
    before = time.monotonic()
    writer.write(np.full(FRAME_SAMPLES // 2, -4000, dtype=np.int16))
    assert writer.voice_offset_ms == 170
    assert before <= writer.voice_at <= time.monotonic()
    writer.write(np.full(FRAME_SAMPLES, 12000, dtype=np.int16))
    assert writer.voice_offset_ms == 170
    writer.close()


async def test_talk_counts_from_end_of_user_speech():
    end = time.monotonic() - 2
    talk = Talk(None, 32000, end + 1.5, lambda _: None)
    try:
        assert not talk.voice_timing(end)
        _, writer = talk._begin(lead=True)
        assert not talk.voice_timing(end)
        writer.write(np.full(FRAME_SAMPLES, 900, dtype=np.int16))
        timing = talk.voice_timing(end)
        assert timing["ready_ms"] >= 2000 and timing["offset_ms"] == 160
    finally:
        talk.stop()
