"""需求文档第 4 节的验收场景，从 HTTP 接口走完整流程。场景 9（容器）由 scripts/verify.sh 检查。"""

import asyncio
import base64

import pytest
from aiohttp import web
from conftest import ask


def heard(text: str) -> dict:
    """测试识别能认的音频。"""
    return {"encoding": "test-text", "data_base64": base64.b64encode(text.encode()).decode()}


def assert_untouched(plan: dict) -> None:
    assert (plan["mode"], plan["text"], plan["audio"], plan["actions"]) == ("passthrough", None, None, [])


async def test_1_and_7_music_is_left_to_siri(brain, fake_home):
    plan = await ask(await brain(), audio=heard("放点音乐"), siri={"reply_text": "好的，正在播放"})
    assert plan["debug"]["category"] == "pass_to_siri"
    assert_untouched(plan)
    assert fake_home.calls == []


async def test_2_pet_feeder(brain, fake_home):
    client = await brain()
    for text in ("打开喂食器", "给小猫喂点猫粮"):
        plan = await ask(client, audio=heard(text), siri={"transcript": text, "reply_text": "找不到这个设备"})
        assert plan["debug"]["category"] == "local_home_control"
        assert plan["mode"] == "own_reply_own_tts"
        assert "小猫" in plan["text"]
        assert plan["audio"]["packets_base64"]
    assert fake_home.calls == [("button/press", {"entity_id": "button.pet_feeder"})] * 2


async def test_3_own_recognition_beats_siri(brain, fake_home):
    plan = await ask(await brain(), audio=heard("打开书房灯"), siri={"transcript": "打开厨房灯"})
    assert fake_home.calls == []
    assert plan["homekit"] == [{"name": "书房灯", "action": "on"}]
    assert plan["debug"]["own_text"] == "打开书房灯"
    assert plan["debug"]["siri_transcript"] == "打开厨房灯"
    assert plan["debug"]["transcript_conflict"] is True


@pytest.mark.parametrize("said", ["为什么天空是蓝色的", "Siri，为什么天空是蓝色的？", "sir瑞为什么天空是蓝色的？"])
async def test_4_question_goes_to_the_assistant(brain, model, said):
    plan = await ask(await brain(), audio=heard(said), siri={"transcript": "为什么天空是蓝色的"})
    assert plan["debug"]["transcript_conflict"] is False
    assert (plan["mode"], plan["debug"]["connector"]) == ("own_reply_own_tts", "assistant")
    assert plan["text"].startswith("这是助手的回答：为什么天空是蓝色的") and plan["audio"]
    assert model.requests[-1]["model"] == "test-model"


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("次日关掉书房灯。", "关掉书房灯。"),
        ("新日的还是后房灯？", "的还是后房灯？"),
        ("新瑞，你说你是奶龙。", "你说你是奶龙。"),
        ("昔瑞重复一句，我是奶龙。", "重复一句，我是奶龙。"),
        ("system昨天火箭发射成功了吗？", "昨天火箭发射成功了吗？"),
        ("的开书房灯。", "开书房灯。"),
        ("Siri，重复一句，次日新日新瑞昔瑞system的。", "重复一句，次日新日新瑞昔瑞system的。"),
        ("Siri，次日关掉书房灯。", "次日关掉书房灯。"),
        ("四月是春天吗？", "四月是春天吗？"),
    ],
)
async def test_recognition_only_removes_a_wake_word_at_the_start(brain, said, expected):
    plan = await ask(await brain(), audio=heard(said))
    assert plan["debug"]["own_text"] == expected
    if expected in ("关掉书房灯。", "开书房灯。"):
        assert plan["mode"] == "homepod_control"
        assert plan["homekit"] == [{"name": "书房灯", "action": "off" if expected.startswith("关") else "on"}]


async def test_5_assistant_failing_is_spoken(brain, stub, monkeypatch):
    async def refused(request):
        return web.json_response({"error": {"message": "Invalid token"}}, status=401)

    monkeypatch.setenv("ASSISTANT_BASE_URL", await stub(refused) + "/v1")
    monkeypatch.setenv("ASSISTANT_TOKEN", "wrong")
    plan = await ask(await brain(), audio=heard("为什么天空是蓝色的"))
    assert (plan["mode"], plan["degraded"]) == ("error", ["assistant_failed"])
    assert plan["text"] == "这个问题我现在答不上来，请稍后再试。" and plan["audio"]


async def test_6_siri_text_with_own_voice(brain):
    # 录自 HomePod：中间是给 Siri 自己的合成用的停顿记号，不能念出来
    reply = "信息来自百度百科。\x1b\\pause=500\\需要我继续吗？"
    plan = await ask(await brain(), siri={"reply_text": reply}, reply_mode="rewrite_text_own_tts")
    assert (plan["mode"], plan["text"]) == ("rewrite_text_own_tts", "信息来自百度百科。需要我继续吗？")
    assert plan["audio"]["packets_base64"]


async def test_6_configured_for_everything_siri_answers(brain, monkeypatch):
    monkeypatch.setenv("SIRI_REPLY_MODE", "rewrite_text_own_tts")
    client = await brain()
    plan = await ask(client, audio=heard("今天天气怎么样"), siri={"reply_text": "多云。"})
    assert (plan["mode"], plan["text"]) == ("rewrite_text_own_tts", "多云。")
    assert_untouched(await ask(client, audio=heard("放点音乐")))  # Siri 没给文字，只能放行


async def test_8_asr_failure_never_touches_devices(brain, fake_home):
    broken = {"encoding": "wav", "data_base64": base64.b64encode(b"not audio").decode()}
    plan = await ask(await brain(), audio=broken, siri={"transcript": "打开厨房灯"})
    assert_untouched(plan)
    assert plan["degraded"] == ["asr_failed"]
    assert fake_home.calls == []


async def test_8_home_assistant_timeout_is_spoken_and_not_retried(brain, fake_home, monkeypatch):
    async def slow(request):
        await asyncio.sleep(30)

    fake_home.service_handler = slow
    monkeypatch.setenv("HA_TIMEOUT", "0.3")
    client = await brain()
    waiting = asyncio.create_task(ask(client, audio=heard("打开喂食器")))
    await asyncio.sleep(0.1)
    assert (await client.get("/healthz")).status == 200  # 等设备时健康检查照常
    plan = await waiting
    assert (plan["mode"], plan["actions"][0]["reason"]) == ("error", "timeout")
    assert "没有回应" in plan["text"] and plan["audio"]
    assert len(fake_home.calls) == 1  # 重试会多喂一次


async def test_8_tts_failure_still_returns_text(brain, fake_home, monkeypatch, stub):
    async def broken(request):
        return web.Response(status=500)

    monkeypatch.setenv("TTS_ORDER", "service")
    monkeypatch.setenv("TTS_URL", await stub(broken))
    plan = await ask(await brain(), audio=heard("打开喂食器"))
    assert (plan["mode"], plan["text"], plan["audio"]) == ("own_reply_own_tts", "好的，已经给小猫喂过猫粮了。", None)
    assert plan["degraded"] == ["tts_unavailable"]

    monkeypatch.setenv("SIRI_TTS_SUPPORTED", "true")
    plan = await ask(await brain(), audio=heard("打开喂食器"))
    assert (plan["mode"], plan["audio"]) == ("own_reply_keep_siri_tts", None)


async def test_8_nothing_configured_leaves_everything_to_siri(brain, monkeypatch):
    for name in ("HA_BACKEND", "ASR_ORDER", "TTS_ORDER"):
        monkeypatch.delenv(name)
    client = await brain()
    for text in ("打开喂食器", "为什么天空是蓝色的"):
        assert_untouched(await ask(client, text=text))
    assert_untouched(await ask(client, audio=heard("打开书房灯")))


async def test_concurrent_requests_do_not_mix(brain, fake_home):
    client = await brain()
    texts = ["打开书房灯", "打开喂食器", "放点音乐", "今天几号", "为什么会下雪呢"] * 10
    plans = await asyncio.gather(*(ask(client, request_id=str(i), audio=heard(text)) for i, text in enumerate(texts)))
    for i, (text, plan) in enumerate(zip(texts, plans, strict=True)):
        assert (plan["request_id"], plan["debug"]["own_text"]) == (str(i), text)
    assert fake_home.calls == [("button/press", {"entity_id": "button.pet_feeder"})] * 10
