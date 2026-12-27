"""与外部服务的约定：Home Assistant、识别、合成、Jev 收到什么，怎样理解它们的回应。问答助手的在 test_assistant.py。"""

import asyncio
import base64
import io
import wave

import numpy as np
import pytest
from aiohttp import web
from conftest import ask

from homepod_brain.audio import to_wav

SPEECH = to_wav((np.sin(np.arange(16000) / 5) * 8000).astype(np.int16), 16000)
SILENCE = to_wav(np.zeros(16000, np.int16), 16000)
RAW = (np.sin(np.arange(44100) / 16) * 8000).astype("<i2").tobytes()  # Fish Audio 返回的 44.1 kHz 采样，没有文件头


def wav(data: bytes) -> dict:
    return {"encoding": "wav", "data_base64": base64.b64encode(data).decode()}


@pytest.mark.parametrize(("entity", "reason"), [("button.not_there", "not_found"), ("button.offline", "unavailable")])
async def test_missing_or_offline_entity_is_not_called(brain, fake_home, monkeypatch, entity, reason):
    # 实体不存在时 Home Assistant 的服务接口照样返回 200，不先查就会报“已打开”
    fake_home.states["button.offline"] = {"state": "unavailable"}
    monkeypatch.setenv("PET_FEEDER_ENTITY", entity)
    plan = await ask(await brain(), text="打开喂食器")
    assert (plan["mode"], plan["actions"][0]["reason"]) == ("error", reason)
    assert fake_home.calls == []


async def test_wrong_home_assistant_token(brain, fake_home, monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "expired")
    plan = await ask(await brain(), text="打开喂食器")
    assert plan["actions"][0]["reason"] == "unauthorized"


async def test_one_device_failing_does_not_hide_the_other(brain, fake_home, monkeypatch):
    monkeypatch.setenv("KITCHEN_LIGHT_ENTITY", "light.offline")
    plan = await ask(await brain(), text="打开厨房灯，打开书房灯，给小猫喂点猫粮")
    assert plan["mode"] == "own_reply_own_tts"
    assert plan["text"] == "厨房灯现在不在线。好的，已经给小猫喂过猫粮了。"
    assert ("light/turn_on", {"entity_id": "light.study"}) in fake_home.calls
    assert plan["degraded"] == ["action_failed"]


@pytest.mark.parametrize("state", [[], {}, "离线"])
async def test_one_strange_device_does_not_hide_what_was_done(brain, fake_home, monkeypatch, state):
    # 出过的问题：喂食已经执行，书房灯的状态格式不对，结果整句话被当成没做、交回给 Siri
    fake_home.states["light.study"] = state
    plan = await ask(await brain(), text="打开喂食器和书房灯")
    assert [call[0] for call in fake_home.calls] == ["button/press"]
    assert {a["device"]: a["ok"] for a in plan["actions"]} == {"pet_feeder": True, "study_light": False}
    assert plan["mode"] == "own_reply_own_tts" and "喂过猫粮" in plan["text"]


async def test_login_page_is_not_success(brain, fake_home):
    # 出过的问题：控制请求被反向代理转到登录页，返回 200，却播报“已经喂过猫粮”
    async def to_login(request):
        raise web.HTTPFound("/login")

    async def login_page(request):
        return web.Response(text="<html>登录</html>", content_type="text/html")

    client = await brain()
    for handler in (to_login, login_page):
        fake_home.service_handler = handler
        plan = await ask(client, text="打开喂食器")
        assert (plan["mode"], plan["actions"][0]["ok"]) == ("error", False)


async def test_http_asr(brain, stub, monkeypatch, fake_home):
    replies = [
        {"text": "打开书房灯。", "segments": [{"text": "打开书房灯。", "start": 0, "end": 1, "avg_logprob": -0.1}]},
        {"text": "打开书房灯。", "segments": [{"text": "打开书房灯。", "start": 0, "end": 1, "avg_logprob": -1.5}]},
    ]
    received = []

    async def transcribe(request):
        form = await request.post()
        with wave.open(io.BytesIO(form["file"].file.read())) as audio:
            received.append((audio.getframerate(), audio.getnchannels(), form["model"], form["language"]))
        return web.json_response(replies[len(received) - 1])

    monkeypatch.setenv("ASR_ORDER", "doubao")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    client = await brain()
    confident = await ask(client, audio=wav(SPEECH))
    assert (confident["debug"]["asr_status"], confident["debug"]["asr_confidence"]) == ("ok", 0.905)
    unsure = await ask(client, audio=wav(SPEECH))
    assert (unsure["mode"], unsure["degraded"]) == ("passthrough", ["asr_low_confidence"])
    silent = await ask(client, audio=wav(SILENCE))
    assert silent["debug"]["asr_status"] == "no_speech"
    assert received == [(16000, 1, "doubao", "zh")] * 2  # 静音不送去识别
    assert confident["homekit"] == [{"name": "书房灯", "action": "on"}]
    assert fake_home.calls == []


async def test_asr_falls_back_to_the_next_service(brain, stub, monkeypatch, fake_home):
    models = []

    async def transcribe(request):
        models.append((await request.post())["model"])
        if models[-1] == "doubao":
            return web.json_response({"error": {"message": "协议变了"}}, status=502)
        return web.json_response({"text": "打开书房灯"})

    monkeypatch.setenv("ASR_ORDER", "doubao,wechat-offline")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    plan = await ask(await brain(), audio=wav(SPEECH))
    assert models == ["doubao", "wechat-offline"]
    assert (plan["debug"]["asr_backend"], plan["actions"][0]["ok"]) == ("wechat-offline", True)


async def test_asr_with_a_strange_reply_falls_back_too(brain, stub, monkeypatch):
    async def transcribe(request):
        if (await request.post())["model"] == "doubao":
            return web.json_response({"text": "打开书房灯", "confidence": "很高"})
        return web.json_response({"text": "打开书房灯", "confidence": "0.92"})

    monkeypatch.setenv("ASR_ORDER", "doubao,wechat-offline")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    plan = await ask(await brain(), audio=wav(SPEECH))
    assert (plan["debug"]["asr_backend"], plan["debug"]["asr_confidence"]) == ("wechat-offline", 0.92)


async def test_tts_services_get_what_they_expect_and_fall_back(brain, stub, monkeypatch):
    received = []

    async def broken(request):
        received.append((request.headers["Authorization"], None, await request.json()))
        return web.Response(status=503)

    async def speak(request):
        received.append((request.headers["Authorization"], request.headers["model"], await request.json()))
        response = web.StreamResponse()
        await response.prepare(request)
        for at in range(0, len(RAW), 9999):  # 网络上断开的位置不管采样是否完整
            await response.write(RAW[at : at + 9999])
        return response

    monkeypatch.setenv("TTS_ORDER", "service,fish")
    monkeypatch.setenv("TTS_URL", await stub(broken))
    monkeypatch.setenv("TTS_TOKEN", "test-tts-token")
    monkeypatch.setenv("TTS_MODEL", "tts-1")
    monkeypatch.setenv("FISH_URL", await stub(speak))
    monkeypatch.setenv("FISH_API_KEY", "test-fish-key")
    monkeypatch.setenv("FISH_VOICE", "11111111111111111111111111111111")
    plan = await ask(await brain(), siri={"reply_text": "今天多云。"}, reply_mode="rewrite_text_own_tts")
    assert plan["debug"]["tts_backend"] == "fish"
    assert 1000 <= plan["audio"]["duration_ms"] <= 1040
    mine = [item for item in received if "今天多云。" in item[2].values()]
    assert mine == [
        ("Bearer test-tts-token", None, {"model": "tts-1", "input": "今天多云。", "response_format": "mp3"}),
        (
            "Bearer test-fish-key",
            "s3-pro",
            {
                "text": "今天多云。",
                "reference_id": "11111111111111111111111111111111",
                "format": "pcm",
                "sample_rate": 44100,
                "latency": "low",
            },
        ),
    ]


async def test_reply_already_spoken_does_not_wait_for_a_dead_service(brain, stub, monkeypatch, fake_home):
    tried = []

    async def asleep(request):
        tried.append((await request.json())["input"])
        return web.Response(status=503)

    monkeypatch.setenv("TTS_ORDER", "service,test")
    monkeypatch.setenv("TTS_URL", await stub(asleep))
    client = await brain()
    for _ in range(3):
        plan = await ask(client, siri={"reply_text": "今天多云。"}, reply_mode="rewrite_text_own_tts")
        assert plan["debug"]["tts_backend"] == "test"
    assert tried.count("今天多云。") == 1


async def test_device_replies_are_ready_before_they_are_needed(console, stub, monkeypatch, fake_home):
    spoken = []

    async def speak(request):
        spoken.append((await request.json())["input"])
        return web.Response(body=SPEECH, content_type="audio/wav")

    monkeypatch.setenv("TTS_ORDER", "service")
    monkeypatch.setenv("TTS_URL", await stub(speak))
    client = await console()
    async with asyncio.timeout(5):
        while True:
            async with client.get("/admin/services") as response:
                services = (await response.json())["services"]
            if any(service["id"] == "tts.service" and service["last_ok"] for service in services):
                break
            await asyncio.sleep(0.01)
    plan = await ask(client, text="打开喂食器")
    assert plan["audio"] and spoken == ["好的，已经给小猫喂过猫粮了。"]


KINDS = [
    "music_playback",
    "smart_home_control",
    "speaker_function",
    "simple_question",
    "complex_question",
    "unclear",
]


def jev_reply(choice: str, chance: float) -> dict:
    """照官方文档（2026-12-23）的回应格式。"""
    others = (1 - chance) / (len(KINDS) - 1)
    chances = {kind: chance if kind == choice else others for kind in KINDS}
    answer = {"type": "choice", "choice": choice, "confidence": chance, "probabilities": chances}
    return {
        "model": "jev-1.16.0",
        "answers": {"kind": answer},
        "usage": {"input_tokens": 357, "output_tokens": 38},
    }


async def test_weather_mention_in_food_question_reaches_jev(brain, stub, monkeypatch, model):
    question = "你觉得这个天气适合吃火锅还是适合吃烤肉呢？"
    asked = []

    async def jev(request):
        asked.append((await request.json())["state"])
        return web.json_response(jev_reply("simple_question", 0.95))

    monkeypatch.setenv("JEV_URL", await stub(jev))
    monkeypatch.setenv("JEV_TOKEN", "test-jev-token")
    client = await brain()
    plan = await ask(client, text=question)
    assert (plan["debug"]["matched"], plan["debug"]["decided_by"]) == ([], "jev")
    assert plan["apple_reply"] == "discard" and asked == [question]

    for text in ("明天什么天气", "今天上海天气怎么样", "明天会下雨吗", "要带伞吗"):
        weather = await ask(client, text=text)
        assert (weather["debug"]["matched"], weather["apple_reply"]) == (["weather"], "use")


async def test_jev_decides_what_no_saying_matched(console, stub, monkeypatch, fake_home, model):
    asked, replies = [], {}

    async def jev(request):
        asked.append((request.headers["Authorization"], await request.json()))
        return web.json_response(jev_reply(*replies[asked[-1][1]["state"]]))

    monkeypatch.setenv("JEV_URL", await stub(jev))
    monkeypatch.setenv("JEV_TOKEN", "test-jev-token")
    client = await console()
    replies |= {
        "三点八英寸是几厘米": ("simple_question", 0.9),
        "帮我把周末安排一下": ("complex_question", 0.9),
        "屋里太暗了": ("smart_home_control", 0.96),
        "帮我找一下手机": ("speaker_function", 0.9),
        "那个什么来着": ("simple_question", 0.4),
        "嗯那个就是": ("unclear", 0.9),
        # 再确定也不能动设备：它只决定交给谁，喂食要整句命中说法
        "小猫好像饿了": ("smart_home_control", 1.0),
    }
    outcomes = {}
    for text in replies:
        plan = await ask(client, text=text)
        debug = plan["debug"]
        outcomes[text] = (debug["category"], debug["jev"]["status"], plan["apple_reply"], plan["listen_after"])
    # 接不接着听照 Jev 选的那一项：问题接着听，交给 Siri 的和听不清的默认不听
    assert outcomes == {
        "三点八英寸是几厘米": ("fast_qa", "ok", "discard", True),
        "帮我把周末安排一下": ("complex_question", "ok", "discard", True),
        "屋里太暗了": ("pass_to_siri", "ok", "use", False),
        "帮我找一下手机": ("pass_to_siri", "ok", "use", False),
        "那个什么来着": ("pass_to_siri", "unsure", "use", False),
        "嗯那个就是": ("fast_qa", "ok", "discard", False),  # 听不清的助手简短回一句，不接着听
        "小猫好像饿了": ("pass_to_siri", "ok", "use", False),
    }
    change = {"jev": {"options": {"speaker_function": {"listen_after": True}}}}
    assert (await client.patch("/admin/settings", json=change)).status == 200
    assert (await ask(client, text="帮我找一下手机"))["listen_after"] is True
    assert fake_home.calls == []
    assert (await ask(client, text="三点八英寸是几厘米"))["text"] == "这是助手的回答：三点八英寸是几厘米。"

    token, body = asked[0]
    assert token == "Bearer test-jev-token"
    assert body["model"] and list(body["questions"]) == ["kind"]
    assert (body["questions"]["kind"]["type"], list(body["questions"]["kind"]["criteria"])) == ("choice", KINDS)

    asked.clear()
    for text in ("放点音乐", "打开书房灯"):  # 命中了说法就不用等 Jev
        await ask(client, text=text)
    assert asked == []


async def test_jev_adds_up_options_that_go_to_the_same_place(console, stub, monkeypatch, model):
    """出过的事（2026-12-24）：“家里多少度”家电控制 0.89、音箱功能 0.08、听不清 0.02，三项都交给 Siri，
    合起来 0.99；只看最高的一项没过 0.92 的门槛，交给了助手，答“我没法读家里的温度传感器”。"""
    chances = {kind: 0.0 for kind in KINDS} | {
        "smart_home_control": 0.89,
        "speaker_function": 0.08,
        "unclear": 0.02,
        "complex_question": 0.01,
    }

    async def jev(request):
        answer = {"type": "choice", "choice": "smart_home_control", "confidence": 0.89, "probabilities": chances}
        return web.json_response({"model": "jev-1.16.0", "answers": {"kind": answer}})

    monkeypatch.setenv("JEV_URL", await stub(jev))
    monkeypatch.setenv("JEV_TOKEN", "test-jev-token")
    client = await console()
    change = {"jev": {"min_probability": 0.92, "unsure": "fast_qa"}}
    assert (await client.patch("/admin/settings", json=change)).status == 200
    plan = await ask(client, text="家里多少度")
    debug = plan["debug"]
    assert (debug["category"], debug["jev"]["status"], plan["apple_reply"]) == ("pass_to_siri", "ok", "use")
    # 听不清现在交给助手，交给 Siri 的是家电控制和音箱功能两项，合计 0.97
    assert (debug["jev"]["choice"], debug["confidence"]) == ("smart_home_control", pytest.approx(0.97))
    assert "97%" in debug["reason"]  # 记录里看得出为什么过了门槛

    # 快速问答和复杂问题都由助手回答，但分类不同，不合在一起
    chances |= {"smart_home_control": 0.0, "speaker_function": 0.0, "unclear": 0.05}
    chances |= {"simple_question": 0.55, "complex_question": 0.4}  # 合起来 0.95 会过门槛
    plan = await ask(client, text="家里多少度呀")
    assert (plan["debug"]["category"], plan["debug"]["jev"]["status"]) == ("fast_qa", "unsure")


async def test_jev_failing_leaves_the_request_to_siri(brain, stub, monkeypatch):
    async def slow(request):
        await asyncio.sleep(30)

    async def refused(request):
        return web.json_response({"detail": "Too Many Requests"}, status=429)

    async def strange(request):
        return web.json_response({"answers": {"kind": {"type": "choice", "choice": "别的", "probabilities": {}}}})

    monkeypatch.setenv("JEV_TOKEN", "test-jev-token")
    monkeypatch.setenv("JEV_TIMEOUT", "0.1")
    for handler, problem in ((slow, "jev_timeout"), (refused, "jev_failed"), (strange, "jev_failed")):
        monkeypatch.setenv("JEV_URL", await stub(handler))
        plan = await ask(await brain(), text="屋里太暗了")
        assert (plan["mode"], plan["degraded"]) == ("passthrough", [problem])
