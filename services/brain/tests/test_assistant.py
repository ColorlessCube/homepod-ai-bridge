"""问答助手：跑真的 Pi，模型换成替身。边说边送、静音不断、文件只限自己的目录、插话和停止。"""

import asyncio
import base64
import json
import os
import re
import time

import numpy as np
import pytest
from aiohttp import web
from conftest import ask
from fake_model import answered_tool, asked
from test_live import PACKETS, batch, packets_in

from homepod_brain.audio import FRAME_MS
from homepod_brain.models import AudioClip

# 照 搜索接口 搜索接口 2026-12-23 的真实回应写的，删短了文字、换了网址；有的结果不带 published_at
FOUND = [
    {
        "title": "湖人力克步行者迎5连胜",
        "url": "https://sports.example/1",
        "snippet": "湖人109-108险胜步行者。",
        "summary": "北京时间12月22日，湖人主场109-108险胜步行者，迎来5连胜。",
        "site_name": "央视网",
        "published_at": "2026-12-22T00:00:00+08:00",
    },
    {"title": "赛程", "url": "https://sports.example/2", "snippet": "下一场", "summary": "", "site_name": ""},
]


@pytest.fixture
async def search(stub, monkeypatch) -> list:
    searched = []

    async def answer(request):
        searched.append((request.headers.get("Authorization"), await request.json()))
        await asyncio.sleep(1.2)
        return web.json_response({"provider": "deepseek", "results": FOUND})

    monkeypatch.setenv("WEB_SEARCH_URL", await stub(answer) + "/v1/tools/search")
    return searched


async def asking(console):
    """这几句没配 Jev 时不会交给问答，加一条固定说法。"""
    client = await console()
    rule = {"name": "测试问答", "category": "complex_question", "patterns": ["湖人", "故事", "换个短的", "猫粮", "冷"]}
    assert (await client.patch("/admin/settings", json={"classifier": {"rules": {"test": rule}}})).status == 200
    return client


async def talk(
    client, text: str, device: str = "书房", until_done: bool = True, room: str | None = None, cut: int = 0
) -> tuple[dict, list, list[float]]:
    """边说边送一句，返回计划、之后的消息和每条消息到达的时刻。cut 去掉最后几包，免得 30 秒内同样的录音被当成重发。"""
    socket = await client.ws_connect("/v1/stream")
    context = {"device": device} | ({"room": room} if room else {})
    await socket.send_json({"type": "start", "text": text, "context": context})
    await socket.send_json(batch(PACKETS[: len(PACKETS) - cut]))
    await socket.send_json({"type": "end"})
    plan = await socket.receive_json(timeout=5)
    if not until_done:
        return plan, socket, []
    messages, times = await rest(socket)
    return plan, messages, times


async def rest(socket) -> tuple[list, list[float]]:
    messages, times = [], []
    async for message in socket:
        messages.append(message.json())
        times.append(time.monotonic())
    await socket.close()
    return messages, times


async def final(client, plan: dict) -> dict:
    news = await client.post(f"/v1/requests/{plan['request_id']}", json={"include_audio": False})
    return await news.json()


def sounds(messages: list) -> np.ndarray:
    packets = tuple(map(base64.b64decode, packets_in([m for m in messages if m["type"] == "audio"])))
    from homepod_brain.audio import to_pcm

    return to_pcm(AudioClip("opus", packets=packets), 48000)


async def test_speaks_first_then_searches_without_gaps(console, model, search):
    """说完很快先说一句，搜索的时候静音不断，相邻两条消息的间隔远小于代理的 8 秒。"""

    def script(body):
        if (result := answered_tool(body)) is not None:
            model.results.append(result)
            return [("text", "湖人赢了，109 比 108。")]
        return [("text", "好，我查一下。"), ("tool", "web_search", {"query": "2026-12-23 湖人"})]

    model.results = []
    model.script = script
    client = await asking(console)
    started = time.monotonic()
    plan, messages, times = await talk(client, "昨天湖人赢了吗")
    assert messages[-1] == {"type": "done"}
    assert max(b - a for a, b in zip([started, *times], times, strict=False)) < 1.0
    assert (await final(client, plan))["text"] == "好，我查一下。湖人赢了，109 比 108。"

    # 第一句在搜索完之前就念出来了
    audio = [m for m, at in zip(messages, times, strict=True) if m["type"] == "audio" and at < times[-1] - 1.0]
    assert sounds(audio).any()

    token, body = search[0]
    assert (token, body) == ("Bearer test-assistant-token", {"query": "2026-12-23 湖人", "count": 5})
    assert "[2026-12-22] 湖人力克步行者迎5连胜\nhttps://sports.example/1\n北京时间12月22日" in model.results[0]
    assert "[日期不明] 赛程\nhttps://sports.example/2\n下一场" in model.results[0]
    record = (await (await client.get("/admin/requests")).json())["requests"][0]
    (call,) = record["plan"]["debug"]["connector_attempts"]
    assert (call["tool"], call["args"], call["said"], call["ok"]) == (
        "web_search",
        {"query": "2026-12-23 湖人"},
        "好，我查一下。",  # 记录里能看出调用前说了什么
        True,
    )


# 照 搜索接口 读网页接口 2026-12-24 读维基百科的真实回应写的：Markdown，链接和图片已去掉，带脚注编号和很多空行
PAGE = {
    "provider": "deepseek",
    "url": "https://zh.wikipedia.org/wiki/珠穆朗玛峰",
    "title": "珠穆朗玛峰 - 维基百科，自由的百科全书",
    "content": "# 珠穆朗玛峰[编辑]\n\n海拔 | 8,848.86米[注 1]\n\n  \n"
    "首次登顶 | 1953年5月29日，埃德蒙·希拉里和丹增·诺尔盖[3]\n\n"
    f"{'后面的内容很长。' * 1000}",
}


async def test_reads_a_page_cut_short(console, model, stub, monkeypatch):
    """读网页：照 搜索接口 的格式发网址；正文去掉脚注编号和空行，截到 page_chars，免得拖慢后面的回答。"""
    fetched = []

    async def answer(request):
        fetched.append((request.headers.get("Authorization"), await request.json()))
        return web.json_response(PAGE)

    monkeypatch.setenv("WEB_FETCH_URL", await stub(answer) + "/v1/tools/fetch")
    results = []

    def script(body):
        if (result := answered_tool(body)) is not None:
            results.append(result)
            return [("text", "1953年，希拉里和丹增·诺尔盖。")]
        return [("text", "好，我看一下。"), ("tool", "web_fetch", {"url": PAGE["url"]})]

    model.script = script
    plan = await ask(await console(), text="为什么天空是蓝色的")
    assert fetched == [("Bearer test-assistant-token", {"url": PAGE["url"]})]
    (page,) = results
    assert page.startswith(
        "珠穆朗玛峰 - 维基百科，自由的百科全书\n# 珠穆朗玛峰\n海拔 | 8,848.86米\n"
        "首次登顶 | 1953年5月29日，埃德蒙·希拉里和丹增·诺尔盖\n后面的内容很长。"
    )
    assert len(page) < 4100 and page.endswith("只给了前 4000 字）")
    assert plan["text"] == "好，我看一下。1953年，希拉里和丹增·诺尔盖。"


async def test_searching_stops_after_three_tries(console, model, stub, monkeypatch):
    # 出过的事：搜不到答案时模型会一直搜下去，有一次用了 59 秒
    async def nothing(request):
        return web.json_response({"results": []})

    monkeypatch.setenv("WEB_SEARCH_URL", await stub(nothing))
    results = []

    def script(body):
        if (result := answered_tool(body)) is not None:
            results.append(result)
        if len(results) < 4:
            return [("tool", "web_search", {"query": f"第 {len(results) + 1} 次"})]
        return [("text", "没查到。")]

    model.script = script
    plan = await ask(await console(), text="为什么天空是蓝色的")
    assert results[:3] == ["没有搜到结果。"] * 3 and "已经用了 3 次" in results[3]
    assert plan["text"] == "没查到。"


async def test_files_stay_in_its_own_folder(console, model, tmp_path):
    """读写只限自己的目录，跟着符号链接也出不去；没有执行命令的工具。"""
    files = tmp_path / "data" / "assistant" / "files"
    files.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("不该被读到的内容", encoding="utf-8")
    (files / "link.txt").symlink_to(secret)
    (files / "linked").symlink_to(tmp_path)
    (files / "dangling.md").symlink_to(tmp_path / "outside.md")  # 链接的目标还不存在
    os.link(secret, files / "alias.txt")  # 硬链接：真实路径就在目录里，指的却是目录外的文件
    calls = [
        ("write", {"path": "notes.md", "content": "猫粮放在阳台柜子第二层\n"}),
        ("write", {"path": "家里/钥匙.md", "content": "备用钥匙在鞋柜\n"}),
        ("read", {"path": str(secret)}),
        ("read", {"path": "link.txt"}),
        ("read", {"path": "../../secret.txt"}),
        ("read", {"path": "~/.ssh/id_rsa"}),
        ("read", {"path": f"file://{secret}"}),
        ("write", {"path": "linked/escaped.txt", "content": "x"}),
        ("write", {"path": str(tmp_path / "escaped.txt"), "content": "x"}),
        ("write", {"path": "dangling.md", "content": "x"}),
        ("read", {"path": "alias.txt"}),
        ("write", {"path": "alias.txt", "content": "x"}),
        ("edit", {"path": "link.txt", "edits": [{"oldText": "不该", "newText": "改了"}]}),
        ("ls", {"path": "linked"}),
        ("ls", {"path": "/"}),
        ("bash", {"command": f"cat {secret}"}),
        ("grep", {"pattern": "不该", "path": str(tmp_path)}),
    ]
    results = []

    def script(body):
        if (result := answered_tool(body)) is not None:
            results.append(result)
        if len(results) < len(calls):
            return [("tool", *calls[len(results)])]
        return [("text", "记好了。")]

    model.script = script
    client = await asking(console)
    await ask(client, text="帮我记一下猫粮放在阳台柜子第二层")
    assert len(results) == len(calls)
    assert (files / "notes.md").read_text(encoding="utf-8") == "猫粮放在阳台柜子第二层\n"
    assert (files / "家里" / "钥匙.md").exists()
    for (tool, args), result in zip(calls[2:], results[2:], strict=True):
        refused = "只能使用自己目录里的文件" in result or "EACCES" in result  # edit 只报错误码
        assert refused or tool in ("bash", "grep"), (tool, args, result)
    assert "不该被读到的内容" not in json.dumps(model.requests, ensure_ascii=False)
    assert secret.read_text(encoding="utf-8") == "不该被读到的内容"
    assert not (tmp_path / "escaped.txt").exists() and not (tmp_path / "outside.md").exists()
    tools = {tool["function"]["name"] for tool in model.requests[0]["tools"]}
    assert tools == {"read", "write", "edit", "ls"}  # 没配搜索地址时连搜索也没有

    # 下一句发问时，笔记已经在系统提示词里
    model.script = lambda body: [("text", "在阳台柜子第二层。")]
    await ask(client, text="猫粮放在哪")
    system = model.requests[-1]["messages"][0]["content"]
    assert "<notes>\n猫粮放在阳台柜子第二层\n</notes>" in json.dumps(model.requests[-1], ensure_ascii=False) or (
        "猫粮放在阳台柜子第二层" in system
    )

    # 笔记换成指向目录外的链接，也不会带进提示词
    for make in (os.symlink, os.link):
        (files / "notes.md").unlink()
        make(secret, files / "notes.md")
        await ask(client, text="猫粮放在哪")
        assert "不该被读到的内容" not in json.dumps(model.requests[-1], ensure_ascii=False)


async def test_interrupting_and_stopping(console, model):
    """同一台设备说了新的一句：还在说的那一轮马上结束，助手接着新的话；叫停时什么都不说。"""
    hold = asyncio.Event()

    def script(body):
        if asked(body).endswith("讲个长故事"):
            return [("text", "从前有座山。"), ("wait", hold), ("text", "山里有座庙。")]
        return [("text", "好，换个短的。")]

    model.script = script
    client = await asking(console)
    plan, socket, _ = await talk(client, "讲个长故事", until_done=False)
    while not sounds([await socket.receive_json(timeout=3)]).any():
        pass  # 第一句已经念出来了
    started = time.monotonic()
    second, messages, _ = await talk(client, "那换个短的")
    old, _ = await asyncio.wait_for(rest(socket), 3)
    assert old[-1] == {"type": "done"} and time.monotonic() - started < 3
    assert messages[-1] == {"type": "done"}
    assert asked(model.requests[-1]) == "（上一个回答说到一半被打断了）那换个短的"
    assert (await final(client, second))["text"] == "好，换个短的。"
    records = (await (await client.get("/admin/requests")).json())["requests"]
    cut = next(record for record in records if record["plan"]["request_id"] == plan["request_id"])
    assert (cut["plan"]["text"], cut["plan"]["degraded"]) == ("从前有座山。", ["interrupted"])

    asked_before = len(model.requests)
    plan, socket, _ = await talk(client, "讲个长故事", until_done=False)
    stop, messages, _ = await talk(client, "Siri，闭嘴")
    old, _ = await asyncio.wait_for(rest(socket), 3)
    assert old[-1] == {"type": "done"}
    assert (stop["mode"], stop["text"], stop["listen_after"], stop["apple_reply"]) == (
        "own_reply_own_tts",
        "好的。",
        False,
        "discard",
    )
    assert len(packets_in(messages[:-1])) * FRAME_MS == pytest.approx(200, abs=40)
    assert np.abs(sounds(messages[:-1])).max() < 100  # 编码后的空白不是严格的 0
    assert len(model.requests) == asked_before + 1  # 叫停不问助手
    hold.set()


async def test_interrupting_after_the_answer_is_written_stops_the_speech(console, stub, monkeypatch, model):
    """出过的事（2026-12-24 用真实模型试）：模型很快写完整段，后面的句子还在合成，插话时旧的一轮念完才停。"""
    second = (np.sin(np.arange(44100) / 16) * 8000).astype("<i2").tobytes()
    never = asyncio.Event()

    async def speak(request):
        text = (await request.json())["text"]
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(second)
        if text.startswith("山里"):
            await never.wait()  # 第二句合成得很慢
        return response

    monkeypatch.setenv("TTS_ORDER", "fish")
    monkeypatch.setenv("FISH_URL", await stub(speak))
    monkeypatch.setenv("FISH_TIMEOUT", "30")
    story = "从前有座山。山里有座庙。"
    model.script = lambda body: [("text", "好，换个短的。" if "换个短的" in asked(body) else story)]
    client = await asking(console)
    await ask(client, text="打开喂食器")  # 第一次用一个声音要整句合成完，才知道它有多响
    plan, socket, _ = await talk(client, "讲个长故事", until_done=False)
    while not sounds([await socket.receive_json(timeout=3)]).any():
        pass
    await asyncio.sleep(0.5)  # 模型早已写完，第二句卡在合成里
    _, messages, _ = await talk(client, "那换个短的")
    old, _ = await asyncio.wait_for(rest(socket), 3)
    assert old[-1] == {"type": "done"} and messages[-1] == {"type": "done"}
    records = (await (await client.get("/admin/requests")).json())["requests"]
    cut = next(record for record in records if record["plan"]["request_id"] == plan["request_id"])
    assert (cut["plan"]["text"], cut["plan"]["degraded"]) == ("从前有座山。", ["interrupted"])


def said_to(body) -> str:
    """最后一句用户的话，带着前面的时间和房间。"""
    content = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content)


async def test_one_conversation_for_the_whole_home(console, model):
    """全家一个会话：卧室聊过的厨房接得上；同时问时排队、各拿各的回答；插话和叫停只停自己那台。"""
    holds: list[asyncio.Event] = []

    def script(body):
        question = asked(body)
        if question.endswith("讲个长故事"):
            holds.append(hold := asyncio.Event())
            return [("text", "从前有座山。"), ("wait", hold), ("text", "山里有座庙。")]
        return [("text", f"回答：{question}")]

    model.script = script
    client = await asking(console)
    cuts = iter(range(1, 20))
    bedroom, kitchen = {"device": "hp-1", "room": "卧室"}, {"device": "hp-2"}

    def at(where: dict) -> dict:
        return where | {"cut": next(cuts)}

    async def speaking(socket):
        while not sounds([await socket.receive_json(timeout=3)]).any():
            pass

    # 卧室正在说，厨房同时问：厨房排队，照常先收到空白，等卧室那一轮生成完才问，不打断卧室
    first, bedroom_socket, _ = await talk(client, "讲个长故事", until_done=False, **at(bedroom))
    await speaking(bedroom_socket)
    second, kitchen_socket, _ = await talk(client, "猫粮放在哪", until_done=False, **at(kitchen))
    await asyncio.sleep(0.5)
    assert len(model.requests) == 1
    holds[0].set()
    (old, _), (news, _) = await asyncio.wait_for(asyncio.gather(rest(bedroom_socket), rest(kitchen_socket)), 10)
    assert old[-1] == news[-1] == {"type": "done"}
    assert (await final(client, first))["text"] == "从前有座山。山里有座庙。"
    assert (await final(client, second))["text"] == "回答：猫粮放在哪。"
    asked_kitchen = model.requests[-1]
    assert "，设备 hp-2] 猫粮放在哪" in said_to(asked_kitchen)
    # 出过的事：没写年份时模型常把“昨天”“最近”搜成去年的
    assert re.match(r"\[\d{4}年\d{1,2}月\d{1,2}日 星期", said_to(asked_kitchen))
    assert asked(asked_kitchen, back=2).startswith("讲个长故事")  # 卧室那一轮在同一个会话里
    assert "从前有座山。山里有座庙。" in json.dumps(asked_kitchen, ensure_ascii=False)

    # 厨房叫停：卧室正在说的不受影响
    plan, bedroom_socket, _ = await talk(client, "讲个长故事", until_done=False, **at(bedroom))
    await speaking(bedroom_socket)
    stop, messages, _ = await talk(client, "Siri，闭嘴", **at(kitchen))
    assert stop["text"] == "好的。" and messages[-1] == {"type": "done"}
    assert not bedroom_socket.closed
    holds[1].set()
    old, _ = await asyncio.wait_for(rest(bedroom_socket), 10)
    assert old[-1] == {"type": "done"}
    assert (await final(client, plan))["text"] == "从前有座山。山里有座庙。"

    # 卧室插话：只停卧室；“被打断了”的提示只加在卧室的下一句
    plan, bedroom_socket, _ = await talk(client, "讲个长故事", until_done=False, **at(bedroom))
    await speaking(bedroom_socket)
    _, kitchen_socket, _ = await talk(client, "今天冷吗", until_done=False, **at(kitchen))
    stop, _, _ = await talk(client, "Siri，闭嘴", **at(bedroom))
    old, _ = await asyncio.wait_for(rest(bedroom_socket), 3)
    news, _ = await asyncio.wait_for(rest(kitchen_socket), 10)
    assert old[-1] == news[-1] == {"type": "done"}
    assert "] 今天冷吗" in said_to(model.requests[-1])
    await talk(client, "那换个短的", **at(bedroom))
    assert "，卧室] （上一个回答说到一半被打断了）那换个短的" in said_to(model.requests[-1])
    holds[2].set()


async def test_no_long_silence_while_a_slow_sentence_is_made(console, stub, monkeypatch, model):
    """出过的事（2026-12-24 用真实模型试）：前一句的声音一下子都送出去了，下一句合成得慢，8 秒多没有消息。"""
    long = (np.sin(np.arange(44100 * 6) / 16) * 8000).astype("<i2").tobytes()

    async def speak(request):
        text = (await request.json())["text"]
        response = web.StreamResponse()
        await response.prepare(request)
        if text.startswith("第二"):
            await asyncio.sleep(7)  # 这一句合成得很慢
        await response.write(long if text.startswith("第一") else long[: 44100 * 2])
        return response

    monkeypatch.setenv("TTS_ORDER", "fish")
    monkeypatch.setenv("FISH_URL", await stub(speak))
    monkeypatch.setenv("FISH_TIMEOUT", "30")
    model.script = lambda body: [("text", "第一句很长。第二句。")]
    client = await asking(console)
    await ask(client, text="打开喂食器")  # 第一次用一个声音要整句合成完，才知道它有多响
    started = time.monotonic()
    _, messages, times = await talk(client, "讲个故事")
    assert messages[-1] == {"type": "done"}
    # 代理要求不超过 8 秒；送出去的最多比播放早 3 秒，再加一批 1 秒，最长约 4 秒。修之前是 5.8 秒
    assert max(b - a for a, b in zip([started, *times], times, strict=False)) < 5
