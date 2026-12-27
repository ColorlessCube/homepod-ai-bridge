"""边说边送：录音随说话送到识别，说完才执行；半路断开时什么都不能执行；回复的声音合成一点送一点。"""

import asyncio
import base64

import fake_model
import numpy as np
import pytest
from aiohttp import WSMsgType, web
from conftest import ask

from homepod_brain.audio import encode_ogg_opus, split_ogg_opus, to_pcm
from homepod_brain.models import AudioClip

PACKETS, _ = split_ogg_opus(encode_ogg_opus((np.sin(np.arange(24000) / 5) * 8000).astype(np.int16), 24000))


def batch(packets) -> dict:
    return {"type": "audio", "packets_base64": [base64.b64encode(packet).decode() for packet in packets]}


class FakeVoicekey:
    """像 asr-voicekey 那样：/stream 边说边识别，其余路径收整段录音。"""

    def __init__(self) -> None:
        self.models: list[str] = []
        self.samples = 0
        self.heard_some = asyncio.Event()
        self.left = asyncio.Event()
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        self.reply = {"text": "打开书房灯。"}

    async def answer(self, request: web.Request) -> web.StreamResponse:
        if not request.path.endswith("/stream"):
            self.models.append(f"整段 {(await request.post())['model']}")
            return web.json_response({"text": "关闭书房灯"})
        self.models.append(request.query["model"])
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            if message.type is WSMsgType.BINARY:
                self.samples += len(message.data) // 2
                self.heard_some.set()
            else:
                await self.may_answer.wait()
                await socket.send_json(self.reply)
                break
        else:
            self.left.set()
        return socket


@pytest.fixture
async def voicekey(stub, monkeypatch) -> FakeVoicekey:
    fake = FakeVoicekey()
    monkeypatch.setenv("ASR_ORDER", "doubao,wechat-offline")
    monkeypatch.setenv("VOICEKEY_URL", await stub(fake.answer) + "/v1/audio/transcriptions")
    return fake


def packets_in(speech: list[dict]) -> list[str]:
    return [packet for message in speech for packet in message["packets_base64"]]


async def test_quiet_before_speech_is_not_sent_to_recognition(brain, voicekey):
    """开头的安静送给豆包，会把“关闭厨房灯”听成“关闭后方灯”。HomePod 每批只有两包，安静的那几批自己看不出来。"""
    room = np.random.default_rng(0).integers(-40, 40, 48000).astype(np.int16)
    voice = (np.sin(np.arange(48000) / 10) * 8000).astype(np.int16)
    packets, _ = split_ogg_opus(encode_ogg_opus(np.concatenate([room, voice]), 48000))
    async with (await brain()).ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start"})
        for at in range(0, len(packets), 2):
            await socket.send_json(batch(packets[at : at + 2]))
        await socket.send_json({"type": "end"})
        await socket.receive_json()
    assert 16000 <= voicekey.samples <= 16000 * 1.2  # 说了 1 秒，前面最多留 0.2 秒


async def test_speech_is_recognized_while_it_arrives(brain, voicekey, fake_home):
    voicekey.reply = {"text": "打开喂食器。"}
    client = await brain()
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "request_id": "live", "times": {"speech_start": 1}})
        await socket.send_json(batch(PACKETS[:20]))
        await asyncio.wait_for(voicekey.heard_some.wait(), 2)  # 还没说完，识别就已经收到了
        await socket.send_json(batch(PACKETS[20:]))
        assert fake_home.calls == []
        await socket.send_json({"type": "end", "times": {"speech_end": 2}})
        plan, *speech, done = [message.json() async for message in socket]
    assert (voicekey.models, voicekey.samples) == (["doubao"], len(PACKETS) * 320)
    assert (plan["type"], plan["request_id"], plan["mode"]) == ("plan", "live", "own_reply_own_tts")
    assert (plan["debug"]["own_text"], plan["debug"]["times"]) == ("打开喂食器。", {"speech_start": 1, "speech_end": 2})
    assert len(fake_home.calls) == 1
    whole = await (await client.get(plan["audio"]["url"], params={"format": "packets"})).json()
    assert packets_in(speech) == whole["packets_base64"]
    assert done == {"type": "done"}


@pytest.mark.parametrize("breaks", [False, True])
async def test_reply_is_sent_while_it_is_still_being_made(console, stub, monkeypatch, model, breaks):
    second = (np.sin(np.arange(44100) / 16) * 8000).astype("<i2").tobytes()
    go_on, asked = asyncio.Event(), []

    async def speak(request):
        asked.append((await request.json())["text"])
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(second)
        if "助手" in asked[-1]:  # 问题的回答；设备的确认语启动时就准备好了
            await go_on.wait()
            if breaks:
                request.transport.close()
                return response
        await response.write(second)
        return response

    monkeypatch.setenv("TTS_ORDER", "fish")
    monkeypatch.setenv("FISH_URL", await stub(speak))
    model.script = lambda body: [("text", "这是助手的回答。")]  # 一句，中间没有逗号，只合成一次
    client = await console()
    await ask(client, text="打开喂食器")  # 第一次用一个声音要整句合成完，才知道它有多响
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "text": "为什么天空是蓝色的"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        plan, first = [await socket.receive_json(timeout=3) for _ in range(2)]
        assert first["type"] == "audio"  # 合成服务才给了一半
        go_on.set()
        *rest, done = [message.json() async for message in socket]
    seconds = len(packets_in([first, *rest])) / 50
    assert done == {"type": "done"} and seconds == pytest.approx(1 if breaks else 2, abs=0.2)

    records = (await (await client.get("/admin/requests")).json())["requests"]
    kept = next(record for record in records if record["plan"]["request_id"] == plan["request_id"])
    assert kept["plan"]["degraded"] == (["tts_cut"] if breaks else [])
    reply = await (await client.get(f"/admin/requests/{kept['id']}/audio/reply")).read()
    assert len(split_ogg_opus(reply)[0]) / 50 == seconds


async def test_failed_live_recognition_falls_back_to_the_whole_recording(brain, voicekey, fake_home):
    voicekey.reply = {"error": {"message": "协议变了"}}
    async with (await brain()).ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        plan = await socket.receive_json()
    assert voicekey.models == ["doubao", "整段 wechat-offline"]
    assert (plan["debug"]["asr_backend"], plan["actions"][0]["action"]) == ("wechat-offline", "turn_off")


@pytest.mark.parametrize("cancel", [True, False])
async def test_leaving_while_speaking_does_nothing(brain, voicekey, fake_home, cancel):
    async with (await brain()).ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start"})
        await socket.send_json(batch(PACKETS))
        await asyncio.wait_for(voicekey.heard_some.wait(), 2)
        if cancel:
            await socket.send_json({"type": "cancel"})
            assert (await socket.receive()).type is WSMsgType.CLOSE
    await asyncio.wait_for(voicekey.left.wait(), 2)  # 识别也停了
    assert fake_home.calls == []


async def test_leaving_before_the_plan_does_not_control_devices(brain, voicekey, fake_home):
    # 代理没等到计划就会放行 Apple 的回复，这边再执行，同一台设备就被控制两次
    voicekey.reply = {"text": "打开喂食器"}
    voicekey.may_answer.clear()
    client = await brain()
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "request_id": "late"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        await asyncio.wait_for(voicekey.heard_some.wait(), 2)
    voicekey.may_answer.set()
    news = await client.post("/v1/requests/late", json={"siri": {"reply_text": "好的"}})  # 会等它停下来
    assert (news.status, fake_home.calls) == (404, [])


@pytest.mark.parametrize(
    "messages",
    [
        [{"type": "audio", "packets_base64": []}],
        [{"type": "start", "audio": {"encoding": "wav"}}],
        [{"type": "start"}, {"type": "audio", "packets_base64": ["不是编码"]}],
        [{"type": "start"}, {"type": "end"}],
        [{"type": "start"}, {"type": "pause"}],
    ],
)
async def test_messages_out_of_order_are_refused(brain, messages):
    async with (await brain()).ws_connect("/v1/stream") as socket:
        for message in messages:
            await socket.send_json(message)
        reply = await socket.receive_json()
        assert (reply["type"], reply["error"]["code"]) == ("error", "bad_request")
        assert (await socket.receive()).type is WSMsgType.CLOSE


async def test_the_same_recording_sent_again_feeds_once(brain, voicekey, fake_home):
    # HomePod 约 11 秒没等到回应会重连，把同一段录音再送一遍；再说一次则是另一段录音
    voicekey.reply = {"text": "给小猫喂点猫粮"}
    client = await brain()

    async def say(name: str, packets) -> tuple[dict, list[str]]:
        async with client.ws_connect("/v1/stream") as socket:
            await socket.send_json({"type": "start", "request_id": name, "session_id": name})
            await socket.send_json(batch(packets))
            await socket.send_json({"type": "end"})
            plan, *speech, _ = [message.json() async for message in socket]
        return plan, packets_in(speech)

    first, speech = await say("first", PACKETS)
    again, speech_again = await say("again", PACKETS)
    assert len(fake_home.calls) == 1
    assert (again["request_id"], again["session_id"], again["degraded"]) == ("again", "again", ["sent_again"])
    assert (again["mode"], again["text"], speech_again) == (first["mode"], first["text"], speech) and speech
    await say("another", PACKETS[:-1])
    assert len(fake_home.calls) == 2


async def test_device_plans_distinguish_homepod_control_from_a_complete_chime(console, fake_home):
    client = await console()
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "text": "打开厨房灯，关掉书房灯"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        plan, done = [message.json() async for message in socket]
    assert (plan["type"], plan["mode"], plan["apple_reply"], plan["audio"]) == (
        "plan",
        "homepod_control",
        "discard",
        None,
    )
    assert plan["homekit"] == [{"name": "厨房灯", "action": "on"}, {"name": "书房灯", "action": "off"}]
    assert [(action["ok"], action["reason"]) for action in plan["actions"]] == [(True, "on_homepod")] * 2
    assert (fake_home.calls, done, plan["listen_after"]) == ([], {"type": "done"}, False)

    mixed = await ask(client, text="打开厨房灯，给小猫喂点猫粮")
    assert (mixed["homekit"], mixed["apple_reply"], mixed["text"]) == ([], "discard", "好的，已经给小猫喂过猫粮了。")
    assert mixed["listen_after"] is False
    assert {path for path, _ in fake_home.calls} == {"light/turn_on", "button/press"}

    change = await client.patch("/admin/settings", json={"devices": {"study_light": {"homekit_name": ""}}})
    assert change.status == 200
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "text": "打开书房灯"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        chime, *sound, done = [message.json() async for message in socket]
    assert (chime["type"], chime["mode"], chime["apple_reply"], chime["homekit"]) == (
        "plan",
        "own_reply_own_tts",
        "discard",
        [],
    )
    assert all(message["type"] == "audio" for message in sound)
    count = len(packets_in(sound))
    assert chime["audio"]["packet_count"] == count
    assert chime["audio"]["duration_ms"] == count * 20 == pytest.approx(350, abs=40)
    assert done == {"type": "done"}


@pytest.mark.parametrize("answers", [False, True])
async def test_question_sends_silence_while_the_assistant_thinks(console, monkeypatch, model, answers):
    may_answer = asyncio.Event()
    model.script = lambda body: [("wait", may_answer), ("text", "蓝光比红光更容易被散射。" if answers else "")]
    monkeypatch.setenv("REPLY_SILENCE_AFTER_S", "0.25")
    client = await console()
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "text": "为什么天空是蓝色的"})
        await socket.send_json(batch(PACKETS))
        await socket.send_json({"type": "end"})
        plan = await socket.receive_json(timeout=2)
        # 分流时就知道是自己回答，提前发出的计划里已经带上说完接着听
        assert (plan["type"], plan["mode"], plan["apple_reply"], plan["text"]) == (
            "plan",
            "own_reply_own_tts",
            "discard",
            "好的。",
        )
        assert plan["listen_after"] is True and plan["homekit"] == []
        assert plan["audio"]["codec"] == "opus"
        assert not {"packet_count", "duration_ms"} & plan["audio"].keys()
        silence = []
        for _ in range(3):
            message = await socket.receive_json(timeout=1)
            assert message["type"] == "audio"
            silence.extend(message["packets_base64"])
        assert 8 < len(silence) <= 15
        blank = to_pcm(AudioClip("opus", packets=tuple(map(base64.b64decode, silence))), 48000)
        assert np.abs(blank).max() <= 1
        may_answer.set()
        *speech, done = [message.json() async for message in socket]

    assert done == {"type": "done"}
    packets = silence + packets_in(speech)
    by_ref = await (await client.get(plan["audio"]["url"], params={"format": "packets"})).json()
    assert by_ref["packets_base64"] == packets
    pcm = to_pcm(AudioClip("opus", packets=tuple(map(base64.b64decode, packets))), 48000)
    assert pcm[len(silence) * 960 :].any()
    news = await client.post(f"/v1/requests/{plan['request_id']}", json={"include_audio": False})
    final = await news.json()
    assert final["text"] == ("蓝光比红光更容易被散射。" if answers else "这个问题我现在答不上来，请稍后再试。")
    assert final["audio"]["packet_count"] == len(packets)


async def test_follow_up_continues_only_on_the_same_homepod(console, monkeypatch, model, voicekey):
    def chat(body: dict) -> list:
        return [("text", "你喜欢喜剧还是动作片？" if fake_model.asked(body) == "推荐一部电影" else "那就看功夫吧。")]

    model.script = chat
    asked = model.requests
    client = await console()

    async def say(device: str, text: str | None = None, follow_up: bool = False) -> dict:
        """说完之后的样子：边说边送的计划里只有占位的文字。"""
        start = {"type": "start", "context": {"device": device}} | ({"text": text} if text else {})
        if follow_up:
            start["follow_up"] = True
        async with client.ws_connect("/v1/stream") as socket:
            await socket.send_json(start)
            await socket.send_json(batch(PACKETS))
            await socket.send_json({"type": "end"})
            plan, *_ = [message.json() async for message in socket]
        news = await client.post(f"/v1/requests/{plan['request_id']}", json={"include_audio": False})
        return await news.json()

    first = await say("书房", "推荐一部电影")
    assert (first["text"], first["listen_after"]) == ("你喜欢喜剧还是动作片？", True)
    # 另一台设备说的同一个字不接上书房的问答，没有命中说法就交给 Siri
    elsewhere = await say("客厅", "喜剧", follow_up=True)
    assert (elsewhere["mode"], elsewhere["listen_after"], len(asked)) == ("passthrough", False, 1)

    reply = await say("书房", "喜剧", follow_up=True)
    assert (reply["text"], reply["listen_after"], reply["debug"]["follow_up"]) == ("那就看功夫吧。", True, True)
    # 同一台设备的会话里有上一轮
    assert (fake_model.asked(asked[-1], 2), fake_model.asked(asked[-1])) == ("推荐一部电影", "喜剧")
    assert asked[-1]["messages"][-2]["content"] == "你喜欢喜剧还是动作片？"

    # 上一轮是 Siri 答的，追问也交给 Siri，哪怕这句本来自己能答；听不听照上一轮
    assert (await say("卧室", "放点音乐"))["listen_after"] is False
    after_siri = await say("卧室", "推荐一部电影", follow_up=True)
    assert (after_siri["mode"], after_siri["apple_reply"], after_siri["listen_after"], len(asked)) == (
        "passthrough",
        "use",
        False,
        2,
    )
    weather = await say("厨房", "明天会下雨吗")
    assert (weather["mode"], weather["listen_after"]) == ("passthrough", True)
    assert (await say("厨房", "那后天呢", follow_up=True))["listen_after"] is True
    rules = {"classifier": {"rules": {"music": {"listen_after": True}}}}
    assert (await client.patch("/admin/settings", json=rules)).status == 200
    assert (await say("卧室", "放点音乐"))["listen_after"] is True

    # 反问后没人接着说：不自己回答，交给 Siri 结束
    assert (await say("书房", "推荐一部电影"))["listen_after"]
    voicekey.reply = {"text": ""}
    quiet = await say("书房", follow_up=True)
    assert (quiet["mode"], quiet["degraded"], quiet["listen_after"], len(asked)) == (
        "passthrough",
        ["asr_no_speech"],
        False,
        3,
    )
