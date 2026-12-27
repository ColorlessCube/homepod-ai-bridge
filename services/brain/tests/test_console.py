"""界面用的接口：改设置、只判断不执行、请求记录，以及上游补报 Siri 的结果。"""

import asyncio
import base64
import json
import re

import numpy as np
import pytest
from aiohttp import web
from conftest import TEST_CONFIG, ask

from homepod_brain.audio import to_wav
from homepod_brain.config import ConfigError
from homepod_brain.settings import Settings

SPEECH = to_wav((np.sin(np.arange(16000) / 5) * 8000).astype(np.int16), 16000)
HEARD = {"encoding": "wav", "data_base64": base64.b64encode(SPEECH).decode()}
SIRI_SAID = {"encoding": "wav", "data_base64": base64.b64encode(SPEECH[: 44 + 16000]).decode()}


async def change(client, patch: dict) -> dict:
    response = await client.patch("/admin/settings", json=patch)
    assert response.status == 200, await response.text()
    return await response.json()


async def judge(client, *texts: str, **more) -> list[dict]:
    response = await client.post("/admin/try", json={"texts": texts, **more})
    assert response.status == 200, await response.text()
    return (await response.json())["results"]


async def requests(client, **query) -> list[dict]:
    return (await (await client.get("/admin/requests", params=query)).json())["requests"]


async def test_switching_asr_is_remembered_and_keeps_speech_at_home(console, stub, monkeypatch):
    heard = []

    async def transcribe(request):
        heard.append((await request.post())["model"])
        return web.Response(status=502)

    monkeypatch.setenv("ASR_ORDER", "doubao,wechat-offline")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    client = await console()
    for wrong in (["没有这个来源"], ["doubao", "doubao"]):
        assert (await client.patch("/admin/settings", json={"asr": {"order": wrong}})).status == 400
    await change(client, {"asr": {"order": ["wechat-offline"]}})
    for each in (client, await console()):  # 第二个是重启后的服务
        plan = await ask(each, audio=HEARD)
        assert plan["degraded"] == ["asr_failed"]
    assert heard == ["wechat-offline"] * 2  # 离线识别失败时，语音也不会发给豆包


async def test_unreadable_settings_stop_the_service(console, tmp_path):
    # 当作没改过继续运行的话，语音会发给已经关掉的来源
    client = await console()
    await change(client, {"asr": {"order": ["test"]}})
    (saved,) = tmp_path.rglob("settings.json")
    for broken in ("{", json.dumps({"asr": {"order": ["已经删掉的来源"]}})):
        saved.write_text(broken, encoding="utf-8")
        with pytest.raises(ConfigError, match="settings.json"):
            Settings(TEST_CONFIG)


async def test_saved_changes_to_removed_features_do_not_stop_the_service(console, tmp_path):
    # 出过的事：删掉问答服务以后，网页上存过的提示词和先后会让新版本起不来
    client = await console()
    await change(client, {"asr": {"order": ["test"]}})
    (saved,) = tmp_path.rglob("settings.json")
    old = {
        "asr": {"order": ["test"]},
        "connectors": {"web_ai": {"system_prompt": "旧的提示词"}},
        "routing": {"fast_qa": {"order": ["builtin", "fast_ai"]}},
    }
    saved.write_text(json.dumps(old), encoding="utf-8")
    settings = Settings(TEST_CONFIG)
    assert (settings.changes, settings.config.asr.order) == ({"asr": {"order": ["test"]}}, ["test"])


async def test_settings_that_cannot_be_saved_do_not_take_effect(console, fake_home, tmp_path):
    client = await console()
    (tmp_path / "data").chmod(0o500)
    try:
        response = await client.patch("/admin/settings", json={"devices": {"study_light": {"enabled": False}}})
        assert response.status == 500
    finally:
        (tmp_path / "data").chmod(0o700)
    assert (await ask(client, text="打开书房灯"))["actions"]


async def test_own_sayings_work_and_stay_protected(console, fake_home):
    client = await console()
    lamp = {
        "name": "台灯",
        "aliases": ["台灯", "小夜灯"],
        "entity_id": "light.kitchen",
        "actions": {"turn_on": {"phrases": ["打开", "弄亮。"]}, "turn_off": {}},
    }
    (draft,) = await judge(client, "把小夜灯弄亮", changes={"devices": {"lamp": lamp}})
    assert [c["device"] for c in draft["commands"]] == ["lamp"]
    assert (await judge(client, "把小夜灯弄亮"))[0]["commands"] == []  # 只是试一下，没有保存

    await change(client, {"devices": {"lamp": lamp}})
    refused = ["不要打开台灯", "五分钟后打开台灯", "台灯打开了吗", "刚打开台灯", "打开台灯和空调"]
    notes = [result["device_note"] for result in await judge(client, *refused)]
    assert notes == [
        "提到了设备，但句子是否定或取消",
        "提到了设备，但句子是延时或有条件",
        "提到了设备，但句子是提问",
        "提到了设备，但句子是已经发生",
        "提到了设备，但没听懂“空调”",
    ]
    assert fake_home.calls == []
    await ask(client, text="把小夜灯弄亮")
    assert fake_home.calls == [("light/turn_on", {"entity_id": "light.kitchen"})]

    # 末尾的句点是标点，不是“任意一个字”；两台喂食器的说法重叠时，不猜是哪一台
    feeder = {
        "name": "咪咪的喂食器",
        "aliases": ["咪咪的喂食器"],
        "entity_id": "button.mimi",
        "actions": {"feed": {"phrases": ["打开"], "sentences": ["咪咪开饭.", "给咪咪喂点猫粮"]}},
    }
    mine, medicine, overlap = await judge(
        client, "咪咪开饭", "咪咪开饭药", "给咪咪喂点猫粮", changes={"devices": {"mimi": feeder}}
    )
    assert [c["device"] for c in mine["commands"]] == ["mimi"]
    assert medicine["commands"] == overlap["commands"] == []
    assert "喂食器、咪咪的喂食器" in overlap["device_note"]

    await change(client, {"devices": {"lamp": None, "study_light": {"enabled": False}}})
    client = await console()
    results = await judge(client, "打开台灯", "打开书房灯", "打开厨房灯")
    assert [len(result["commands"]) for result in results] == [0, 0, 1]
    restored = await change(client, {"devices": None})
    assert restored["changes"] == {}
    assert (await judge(client, "打开书房灯"))[0]["commands"]


async def test_words_that_decided_are_marked_in_the_original(console):
    words = {
        "name": "客厅灯",
        "category": "fast_qa",
        # 界面写的“几个词都出现”；同一条规则里两种说法用同样的分组名
        "patterns": ["(?=.*(?P<w1>客厅))(?=.*(?P<w2>灯))", "(?=.*(?P<w1>客厅))(?=.*(?P<w2>亮))"],
    }
    client = await console()
    await change(client, {"classifier": {"rules": {"living": words}}})
    expected = {
        "嘿 Siri，把 厨房的灯 打开。": ["厨房的灯/device/kitchen_light", "打开/action/turn_on"],
        "Turn on the Kitchen Light!": ["Turn on/action/turn_on", "Kitchen Light/device/kitchen_light"],
        "给小猫喂点猫粮吧": ["给小猫喂点猫粮/device/pet_feeder"],
        "五分钟后，关掉书房灯": [
            "五分钟后/blocker/延时或有条件",
            "关掉/action/turn_off",
            "书房灯/device/study_light",
        ],
        "把客厅的灯，弄好": ["客厅/rule/living", "灯/rule/living"],
        "客厅好亮": ["客厅/rule/living", "亮/rule/living"],
        "嗯那个": [],
    }
    for text, result in zip(expected, await judge(client, *expected), strict=True):
        marked = [f"{text[h['start'] : h['end']]}/{h['kind']}/{h['id']}" for h in result["highlights"]]
        assert marked == expected[text], text


async def test_refused_changes_are_explained_in_chinese(console):
    client = await console()
    rule = {"name": "新规则", "category": "fast_qa", "patterns": ["新"]}
    device = {"name": "台灯", "aliases": ["台灯"], "entity_id": "light.desk", "actions": {"turn_on": {}}}
    wrong = [
        {"jev": {"min_probability": 3}},
        {"asr": {"order": {"doubao": 1}}},
        {"apple": {"send": "随便"}},
        {"tts": {"backends": {"edge": {"rate": "快"}}}},
        *(
            {"classifier": {"rules": {"new": rule | bad}}}
            for bad in ({"patterns": ["(新"]}, {"patterns": []}, {"a": 1})
        ),
        # 单独能用，和别的说法合在一起就不行的写法
        {"classifier": {"rules": {"new": rule | {"patterns": ["新", "(?i)旧"]}}}},
        *({"devices": {"desk": device | bad}} for bad in ({"entity_id": "台灯"}, {"actions": 5}, {"enabled": "也许"})),
        {"devices": {"desk": {"name": "台灯"}}},
        {"devices": {"带 空格": device}},
    ]
    for patch in wrong:
        response = await client.patch("/admin/settings", json=patch)
        message = (await response.json())["error"]["message"]
        assert response.status == 400 and not re.search(r"[A-Za-z]+ [a-z]+ [a-z]+|error", message), message
    settings = await change(client, {"jev": {"min_probability": 0.5}})
    assert (settings["config"]["jev"]["min_probability"], settings["defaults"]["jev"]["min_probability"]) == (0.5, 0.7)


async def test_own_rule_decides_who_answers(console):
    client = await console()
    rule = {"name": "快递", "category": "complex_question", "patterns": ["快递"]}
    await change(client, {"classifier": {"rules": {"parcel": rule, "weather": {"enabled": False}}}})
    parcel, weather, music = await judge(client, "我的快递到哪了", "今天天气怎么样", "放点音乐")
    assert (parcel["category"], parcel["matched"]) == ("complex_question", ["parcel"])
    assert weather["matched"] != ["weather"]
    assert (music["matched"], music["handled_by"]) == (["music"], ["siri"])


async def test_siri_reply_arrives_later_and_gets_own_voice(console, monkeypatch, fake_home):
    # 同时发送时，请求发来那一刻 Siri 还没有回复
    monkeypatch.setenv("SIRI_REPLY_MODE", "rewrite_text_own_tts")
    client = await console()
    early = await ask(client, request_id="r1", text="今天天气怎么样", times={"speech_start": 1, "speech_end": 2})
    assert (early["mode"], early["apple_reply"], early["degraded"]) == ("passthrough", "replace_voice", [])
    news = {
        "siri": {"transcript": "今天天气怎么样", "reply_text": "多云。", "summary": ["天气"], "audio": SIRI_SAID},
        "times": {"apple_replied": 9},
    }
    late = await (await client.post("/v1/requests/r1", json=news)).json()
    assert (late["mode"], late["text"], late["apple_reply"]) == ("rewrite_text_own_tts", "多云。", "replace_voice")
    assert late["audio"]["packets_base64"]

    # 我们接管的那句，Siri 后来的回复只记下来，设备不会再动一次
    await ask(client, request_id="r2", text="打开书房灯")
    news = {"siri": {"transcript": "打开厨房灯", "reply_text": "厨房灯已打开。"}}
    taken = await (await client.post("/v1/requests/r2", json=news)).json()
    assert (taken["text"], taken["apple_reply"]) == ("已经打开书房灯。", "discard")
    assert taken["debug"]["transcript_conflict"] is True
    assert (taken["mode"], fake_home.calls) == ("homepod_control", [])
    assert (await client.post("/v1/requests/没有这个", json=news)).status == 404

    newest, oldest = await requests(client)
    assert (newest["outcome"], newest["plan"]["debug"]["siri_reply_text"]) == ("ours", "厨房灯已打开。")
    assert oldest["plan"]["debug"]["times"] == {"speech_start": 1, "speech_end": 2, "apple_replied": 9}
    assert [step["name"] for step in oldest["plan"]["debug"]["steps"]] == ["classify", "tts", "total", "siri_tts"]
    sizes = {}
    for which in ("siri", "reply"):
        response = await client.get(f"/admin/requests/{oldest['id']}/audio/{which}")
        assert response.status == 200
        sizes[which] = len(await response.read())
    assert sizes["siri"] == 44 + 8000 * 3 * 2  # 半秒，48 kHz
    assert (await client.get(f"/admin/requests/{oldest['id']}/audio/heard")).status == 404
    record = await (await client.get(f"/admin/requests/{oldest['id']}")).json()
    assert record["siri"] == {"transcript": "今天天气怎么样", "reply_text": "多云。", "summary": ["天气"]}


async def test_siri_result_can_come_early_in_pieces_and_during_changes(console, stub, monkeypatch):
    heard, speaking = asyncio.Event(), asyncio.Event()

    async def transcribe(request):
        await request.post()
        heard.set()
        await asyncio.sleep(0.1)
        return web.json_response({"text": "今天天气怎么样"})

    async def slow_speech(request):
        speaking.set()
        await asyncio.sleep(0.1)
        return web.Response(body=SPEECH)

    monkeypatch.setenv("SIRI_REPLY_MODE", "rewrite_text_own_tts")
    monkeypatch.setenv("ASR_ORDER", "doubao")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    monkeypatch.setenv("TTS_ORDER", "service")
    monkeypatch.setenv("TTS_URL", await stub(slow_speech))
    client = await console()

    async def report(**siri) -> dict:
        response = await client.post("/v1/requests/r1", json={"siri": siri})
        assert response.status == 200
        return await response.json()

    request = asyncio.create_task(ask(client, request_id="r1", audio=HEARD))
    await heard.wait()  # 还在识别，Siri 的结果就到了
    waiting = await report(transcript="今天天气怎么样", audio=SIRI_SAID)
    assert (waiting["apple_reply"], waiting["audio"]) == ("replace_voice", None)
    await request
    speaking.clear()
    first = asyncio.create_task(report(reply_text="多云。"))
    await speaking.wait()
    second = asyncio.create_task(report(reply_text="多云转晴。"))
    await asyncio.sleep(0)
    await change(client, {"tts": {"order": []}})  # 已经答应换声音的，不受之后的设置影响
    assert ((await first)["text"], (await second)["text"]) == ("多云。", "多云转晴。")

    (entry,) = await requests(client)
    debug = entry["plan"]["debug"]
    assert (entry["plan"]["text"], entry["plan"]["apple_reply"]) == ("多云转晴。", "replace_voice")
    assert (debug["siri_transcript"], debug["siri_reply_text"]) == ("今天天气怎么样", "多云转晴。")
    kept = (await (await client.get(f"/admin/requests/{entry['id']}")).json())["audio"]
    assert kept == {"heard": True, "siri": True, "reply": True}


async def test_trying_a_voice_does_not_change_replies(console, stub, monkeypatch):
    async def speech(request):
        return web.Response(body=SPEECH)

    monkeypatch.setenv("TTS_ORDER", "service,test")
    monkeypatch.setenv("TTS_URL", await stub(speech))
    client = await console()
    other = {"tts": {"order": ["test", "service"]}}
    assert (await client.post("/admin/speak", json={"text": "已经打开书房灯。", "changes": other})).status == 200
    assert (await ask(client, text="打开喂食器"))["debug"]["tts_backend"] == "service"
    await change(client, other)
    assert (await ask(client, text="打开喂食器"))["debug"]["tts_backend"] == "test"


async def test_a_kept_voice_is_used_until_it_is_dropped(console, stub, monkeypatch, model):
    used = []

    async def fish(request):
        """照 Fish Audio 2026-12-24 的回应。"""
        if request.method == "GET":
            if request.path == "/model/0f08cacd3e354471a4b94dd00b4cc4a3":
                return web.json_response({"_id": "0f08cacd3e354471a4b94dd00b4cc4a3", "type": "tts", "title": "曼波"})
            return web.json_response({"status": 404, "message": "Model not found"}, status=404)
        used.append((await request.json())["reference_id"])
        return web.Response(body=b"\x00\x10" * 4410)

    address = await stub(fish)
    first = "11111111111111111111111111111111"
    voice = "0f08cacd3e354471a4b94dd00b4cc4a3"
    monkeypatch.setenv("TTS_ORDER", "fish")
    monkeypatch.setenv("FISH_URL", address + "/v1/tts")
    monkeypatch.setenv("FISH_VOICE_URL", address + "/model")
    monkeypatch.setenv("FISH_VOICE", first)
    client = await console()
    assert (await client.get("/admin/voices/fish/no-such-voice")).status == 404
    name = (await (await client.get(f"/admin/voices/fish/{voice}")).json())["name"]
    settings = await change(
        client, {"tts": {"backends": {"fish": {"choices": {voice: name}, "voices": {"zh": voice}}}}}
    )
    assert settings["config"]["tts"]["backends"]["fish"]["choices"] == {voice: "曼波"}
    await ask(client, text="为什么天空是蓝色的")
    assert used[-1] == voice
    settings = await change(client, {"tts": {"backends": {"fish": {"choices": {voice: None}, "voices": {"zh": None}}}}})
    assert settings["config"]["tts"]["backends"]["fish"]["choices"] == {}
    await ask(client, text="为什么天空是蓝色的")
    assert used[-1] == first


async def test_records_can_be_filtered_replayed_and_do_not_pile_up(console, monkeypatch, tmp_path, fake_home):
    monkeypatch.setenv("RECORDS_KEEP", "3")
    client = await console()
    body = {"request_id": "../../逃出去", "audio": HEARD, "siri": {"transcript": "打开厨房灯"}}
    await ask(client, text="第一句，会被挤掉")
    await ask(client, **body)
    await ask(client, text="打开书房灯")
    fake_home.states["light.study"]["state"] = "unavailable"
    await ask(client, text="关掉书房灯，打开喂食器")

    client = await console()  # 重启后还在
    assert [entry["outcome"] for entry in await requests(client)] == ["failed", "ours", "failed"]
    assert len(await requests(client, matched="study_light")) == 2
    (ours,) = await requests(client, outcome="ours")
    (kept,) = await requests(client, before=ours["id"])
    replay = await client.get(f"/admin/requests/{kept['id']}/request")
    assert await replay.json() == body
    (database,) = tmp_path.rglob("records.db")
    assert database.parent == tmp_path / "data" and database.stat().st_mode & 0o777 == 0o600


async def test_recordings_are_not_kept_when_turned_off(console, monkeypatch, tmp_path):
    monkeypatch.setenv("RECORDS_AUDIO", "false")
    client = await console()
    await ask(client, audio=HEARD, siri={"reply_text": "好的", "audio": SIRI_SAID})
    (entry,) = await requests(client)
    kept = await (await client.get(f"/admin/requests/{entry['id']}/request")).json()
    assert kept == {"siri": {"reply_text": "好的"}}
    (database,) = tmp_path.rglob("records.db")
    assert HEARD["data_base64"][:200].encode() not in database.read_bytes()


async def test_entities_come_from_home_assistant(console, fake_home):
    client = await console()
    entities = (await (await client.get("/admin/entities")).json())["entities"]
    assert {"entity_id": "light.kitchen", "name": "kitchen", "state": "off"} in entities
    fake_home.states = {"message": "不是列表里该有的东西"}
    assert (await client.get("/admin/entities")).status == 502


async def control(client, request_id: str, device: str, action: str) -> tuple[int, dict]:
    response = await client.post("/admin/control", json={"id": request_id, "device": device, "action": action})
    return response.status, await response.json()


async def test_feeding_twice_with_one_id_feeds_once(console, fake_home):
    pressed = asyncio.Event()

    async def slow(request):
        await pressed.wait()
        return web.json_response([])

    fake_home.service_handler = slow
    client = await console()
    first = asyncio.create_task(control(client, "a", "pet_feeder", "feed"))
    again = asyncio.create_task(control(client, "a", "pet_feeder", "feed"))  # 第一次还没做完就重发
    await asyncio.sleep(0.1)
    pressed.set()
    results = [await first, await again, await control(client, "a", "pet_feeder", "feed")]
    assert results[0][1]["ok"] and results == [results[0]] * 3
    assert fake_home.calls == [("button/press", {"entity_id": "button.pet_feeder"})]
    assert (await control(client, "a", "kitchen_light", "turn_on"))[0] == 400  # 编号不能挪作他用
    await control(client, "b", "pet_feeder", "feed")
    assert len(fake_home.calls) == 2


async def test_only_configured_devices_can_be_controlled(console, fake_home):
    async def switch(request):
        fake_home.states["light.kitchen"]["state"] = "on"
        return web.json_response([])

    fake_home.service_handler = switch
    client = await console()
    status, done = await control(client, "1", "kitchen_light", "turn_on")
    assert (status, done["ok"], done["state"]) == (200, True, "on")

    await change(client, {"devices": {"study_light": {"enabled": False}}})
    for wrong in (("light.kitchen", "turn_on"), ("kitchen_light", "toggle"), ("study_light", "turn_on")):
        assert (await control(client, "2", *wrong))[0] == 400
    assert len(fake_home.calls) == 1

    fake_home.states["light.kitchen"]["state"] = "unavailable"
    status, offline = await control(client, "3", "kitchen_light", "turn_off")
    assert (status, offline["ok"], offline["reason"], offline["state"]) == (200, False, "unavailable", "unavailable")
    assert "厨房灯" in offline["text"] and len(fake_home.calls) == 1


async def test_service_status_follows_real_calls(console, stub, monkeypatch, fake_home):
    answer = {"status": 401}

    async def transcribe(request):
        return web.json_response({"text": "打开喂食器"}, **answer)

    monkeypatch.setenv("ASR_ORDER", "doubao")
    monkeypatch.setenv("VOICEKEY_URL", await stub(transcribe))
    client = await console()

    async def services() -> dict[str, dict]:
        body = await (await client.get("/admin/services")).json()
        return {item["id"]: item for item in body["services"]}

    before = await services()
    assert before["asr.doubao"]["working"] is None and before["asr.doubao"]["today"] == []
    assert before["asr.doubao"]["in_use"] and not before["asr.wechat-offline"]["in_use"]
    assert before["assistant"]["unavailable"] == "没有设置地址" and before["jev"]["unavailable"]

    await ask(client, audio=HEARD)
    failed = (await services())["asr.doubao"]
    assert failed["working"] is False and failed["last_ok"] is None
    assert failed["last_problem"]["problem"] == "不接受密钥"

    answer["status"] = 200
    await change(client, {"devices": {"study_light": {"enabled": False}}})  # 换设置不清掉之前的情况
    await ask(client, audio=HEARD)
    after = await services()
    assert after["asr.doubao"]["working"] is True and after["asr.doubao"]["last_ok"]
    assert [call["ok"] for call in after["asr.doubao"]["today"]] == [False, True]
    assert after["home_assistant"]["working"] is True


async def test_record_shows_what_was_heard_before_the_reply(console, model):
    may_answer = asyncio.Event()
    model.script = lambda body: [("wait", may_answer), ("text", "蓝光更容易被散射。")]
    client = await console()
    seen = (await (await client.get("/admin/requests")).json())["version"]

    async def changed() -> list[dict]:
        nonlocal seen
        reply = await (await client.get("/admin/requests", params={"changed_after": seen})).json()
        seen = reply["version"]
        return reply["requests"]

    asking = asyncio.create_task(ask(client, text="为什么天空是蓝色的"))
    (working,) = await asyncio.wait_for(changed(), 2)
    assert (working["outcome"], working["plan"]["debug"]["own_text"]) == ("working", "为什么天空是蓝色的")
    assert working["plan"]["text"] is None
    may_answer.set()
    await asking
    while (entries := await asyncio.wait_for(changed(), 2))[0]["outcome"] == "working":
        pass
    (done,) = entries
    assert (done["id"], done["outcome"], done["plan"]["text"]) == (working["id"], "ours", "蓝光更容易被散射。")

    # 代理没等到计划就断开：处理中的那条也不留
    may_answer.clear()
    async with client.ws_connect("/v1/stream") as socket:
        await socket.send_json({"type": "start", "text": "为什么天空是蓝色的"})
        await socket.send_json({"type": "audio", "packets_base64": [base64.b64encode(b"\xf8").decode()]})
        await socket.send_json({"type": "end"})
        while (await asyncio.wait_for(changed(), 2))[0]["outcome"] != "working":
            pass
    while (entries := await asyncio.wait_for(changed(), 2))[0]["outcome"] == "working":
        pass
    assert [entry["id"] for entry in entries] == [working["id"]]
