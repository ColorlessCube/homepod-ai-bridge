"""用真实 Pi RPC、模拟模型和独立 ASS 端口验证手机审批与记忆边界。"""

import asyncio
import json
from zoneinfo import ZoneInfo

import pytest
from conftest import ask
from fake_model import answered_tool

from homepod_brain.admin import SERVICE
from homepod_brain.assistant.ass_tools import MEMORY_READ, MEMORY_SEARCH, MEMORY_WRITE, AssTools
from homepod_brain.assistant.ass_transport import AssClient, AssError
from homepod_brain.assistant.toolkit import _payload, _summary

TOKEN = "ass_private_fixture_for_voice"
DOOR = "homeassistant__garage_door_open"
SEARCH = "moviepilot__moviepilot_api"


def structured(**kwargs):
    return {"content": [], "structuredContent": {"result": kwargs}}


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setenv("ASS_MCP_URL", "https://example.org/api/mcp")
    monkeypatch.setenv("ASS_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("ASS_MCP_FEATURES", "memory,home,save,monitoring,toolkit")
    calls = []

    async def tools(self):
        return {
            n: {"name": n, "inputSchema": {"type": "object"}}
            for n in (DOOR, SEARCH, "surprise_rce", "netease__search_song", "basic-memory__write_note")
        }

    async def call(self, name, args):
        calls.append((name, args))
        if name == MEMORY_SEARCH:
            return structured(results=[dict(title="家庭", file_path="test/home.md", matched_chunk="家里养了只狗。")])
        if name == MEMORY_READ:
            return structured(file_path="test/home.md", content="狗叫小黄。")
        if name == MEMORY_WRITE:
            return structured(file_path="homepod/" + args["title"] + ".md")
        return structured(status="ok")

    monkeypatch.setattr(AssClient, "tools", tools)
    monkeypatch.setattr(AssClient, "call", call)
    return calls


async def test_real_pi_looks_up_memory(console, data, model):
    def script(body):
        assert TOKEN not in json.dumps(body)
        result = answered_tool(body)
        if not result:
            return [("tool", "ass_memory_search", {"query": "家里"})]
        if "家里养" in result:
            ref = json.loads(result.split("\n", 1)[-1])[0]["ref"]
            return [("tool", "ass_memory_read", {"ref": ref})]
        assert "小黄" in result
        return [("text", "叫小黄。")]

    model.script = script
    client = await console()
    plan = await ask(client, text="你还记得我家养的狗叫什么名字吗")
    assert plan["text"] == "叫小黄。"
    assistant = client.app[SERVICE].assistant
    assert TOKEN not in repr(assistant._pi._env)
    assert TOKEN not in repr(assistant._pi._args)
    assert [x[0] for x in data] == [MEMORY_SEARCH, MEMORY_READ]
    assert all(x[1]["project"] == "main" for x in data)
    assert all("args" not in call and "said" not in call for call in plan["debug"]["connector_attempts"])
    assert "ass_memory_read" in await (await client.get("/admin/services")).text()


async def test_pair_and_approve_exact_call_once(console, data, model):
    def script(body):
        if answered_tool(body):
            return [("text", "请在手机上确认。")]
        return [("tool", "ass_call", {"name": DOOR, "arguments": "{}"})]

    model.script = script
    client = await console()
    plan = await ask(client, text="请打开车库门")
    assert "手机" in plan["text"] and not data
    assert (await client.get("/approve")).status == 200
    assert (await client.get("/console/approve.js")).status == 200
    assert (await client.get("/approval/requests")).status == 401
    endpoint = "/admin/assistant/approve-pair"
    assert (await client.post(endpoint, json={}, headers={"Authorization": "Bearer other"})).status == 401
    assert (await client.post(endpoint, json={}, headers={"Origin": "https://other.example"})).status == 403
    key = (await (await client.post(endpoint, json={})).json())["key"]
    assert key != TOKEN and key not in str(model.requests)
    phone = {"Authorization": "Bearer " + key}

    async def latest():
        return (await (await client.get("/approval/requests", headers=phone)).json())["requests"][0]

    row = await latest()
    assert row["tool"] == DOOR and row["arguments"] == {} and row["question"] == "请打开车库门"
    assert row["status"] == "pending"
    path = "/approval/requests/" + row["id"]
    assert (await client.post(path, headers=phone, json={"decision": "approve"})).status == 202
    await asyncio.sleep(0.01)
    assert (await latest())["status"] == "succeeded"
    assert (await client.post(path, headers=phone, json={"decision": "approve"})).status == 409
    assert data == [(DOOR, {})]


async def test_explicit_add_only_no_ambient_writes(console, data, model):
    client = await console()
    plan = await ask(client, text="帮我记住小黄不爱吃苹果")
    assert "记好" in plan["text"] and not model.requests
    [(method, params)] = data
    assert method == MEMORY_WRITE and params["directory"] == "homepod"
    assert params["overwrite"] is False and params["project"] == "main"
    assert "小黄不爱吃苹果" in params["content"]
    tools = client.app[SERVICE].assistant.ass_tools
    assert tools.save_request("你还记住小黄了吗？") is None
    assert tools.save_request("不要记住这个") is None
    assert tools.save_request("记住了吗") is None
    assert tools.save_request("嘿 Siri，帮我记住周末带伞") == "周末带伞"
    await ask(client, text="记住密码是123456")
    assert len(data) == 1


async def test_public_voice_api_never_gets_memory(brain, model, data):
    client = await brain()
    assert (await client.post("/v1/process", json={"text": "查一下我的记忆"})).status == 401
    assert (await client.post("/admin/assistant/approve-pair", json={})).status in (401, 404)
    assert not model.requests and not data


async def test_strict_arguments_and_fuzzy_matches(data, monkeypatch):
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    with pytest.raises(AssError):
        await tools.read({"ref": "test/home.md"})
    with pytest.raises(AssError):
        await tools.search({"query": "x", "project": "other"})
    assert not data
    ref = json.loads((await tools.search({"query": "家里"})).split("\n", 1)[-1])[0]["ref"]

    async def mismatch(*a):
        return structured(file_path="private/other.md", content="secret")

    monkeypatch.setattr(AssClient, "call", mismatch)
    with pytest.raises(AssError):
        await tools.read({"ref": ref})


async def test_directory_and_ordinary_queries(data):
    tools = AssTools.configured(None, ZoneInfo("Asia/Shanghai"))
    kit = tools.kit
    assert "surprise_rce" not in await kit.discover({"query": "surprise"})
    assert DOOR in await kit.discover({"query": "homeassistant"})
    assert "未执行" in await kit.call({"name": DOOR, "arguments": "{}"})
    assert not data
    await kit.call(
        {"name": SEARCH, "arguments": json.dumps({"operation_id": "media.search", "query": {"title": "电影"}})}
    )
    assert data[0][0] == SEARCH
    await kit.call({"name": "netease__search_song", "arguments": "{}"})
    assert data[1][0] == "netease__search_song"


@pytest.mark.parametrize(
    "name,params",
    [
        ("surprise_rce", {}),
        ("nas__start_process", {}),
        ("mac-mini__start_process", {}),
        ("basic-memory__delete_note", {}),
        ("basic-memory__delete_project", {}),
        ("homeassistant-pi__homeassistant__GetLiveContext".lower(), {}),
        ("basic-memory__read_note", {"identifier": "foo"}),
        ("basic-memory__search_notes", {"project": "other"}),
        ("basic-memory__edit_note", {"project_id": "other"}),
        ("basic-memory__write_note", {"project": "other"}),
        (SEARCH, {"operation_id": "storage.delete"}),
        (SEARCH, {"operation_id": "subscription.add"}),
        ("moviepilot__downloader_operation", {"action": "tasks.delete"}),
        ("moviepilot__database_operation", {"action": "write"}),
        ("moviepilot__agent_task", {"action": "run"}),
        ("moviepilot__browse_webpage", {"action": "evaluate"}),
    ],
)
def test_no_unchecked_proxy(name, params):
    with pytest.raises(AssError):
        _payload(name, params)


@pytest.mark.parametrize("bad", [{"success": False}, {"ok": False}, {"result": {"error": "refused"}}])
def test_explicit_business_failure(bad):
    with pytest.raises(ValueError):
        _summary({"structuredContent": bad})
    with pytest.raises(ValueError):
        _summary({"content": [{"type": "text", "text": json.dumps(bad)}]})


async def test_namespaced_home_profile(data, monkeypatch):
    monkeypatch.setenv("ASS_MCP_HOME_PROFILE", "homeassistant-pi")
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    door = "homeassistant-pi__script__garage_door_open"

    async def directory(self):
        return {door: {"name": door, "inputSchema": {}}}

    async def state(self, name, args):
        assert name == "homeassistant-pi__homeassistant__GetLiveContext" and args == {"area": "卧室"}
        return {"content": [{"type": "text", "text": "卧室的灯关着"}]}

    monkeypatch.setattr(AssClient, "tools", directory)
    monkeypatch.setattr(AssClient, "call", state)
    assert "灯关着" in await tools.home({"field": "area", "name": "卧室"})
    assert door in await tools.kit.discover({"query": "homeassistant"})
    assert "未执行" in await tools.kit.call({"name": door, "arguments": "{}"})


@pytest.mark.parametrize(
    "spoken,expected",
    [
        ("星河x3", "星河 x3"),
        ("问问HomePod笔记", "问问 HomePod 笔记"),
        ("HomePod十二月二十八日", "HomePod 12-28"),
        ("2026年12月28号HomePod", "2026-12-28 HomePod"),
        ("2月29日", "02-29"),
        ("2026-12-28", "2026-12-28"),
        ("小白", "小白"),
    ],
)
async def test_voice_memory_keywords(data, spoken, expected):
    tools = AssTools.configured(None, ZoneInfo("Asia/Shanghai"))
    await tools.search({"query": spoken})
    assert data[0][1]["query"] == expected


async def test_prefetch_reaches_one_pi_turn_only(console, data, model):
    model.script = lambda body: [("text", "有。")]
    client = await console()
    plan = await ask(client, text="查一下点点的共享记忆，关于家里的记录有吗？")
    assert [c[0] for c in data] == [MEMORY_SEARCH]
    assert data[0][1]["query"] == "家里"
    assert plan["debug"]["memory_stats"] == {"search": 1, "read": 0, "reused": 0}
    prompt = json.dumps(model.requests[-1], ensure_ascii=False)
    assert "家里养了只狗" in prompt and TOKEN not in prompt
    assert {t["function"]["name"] for t in model.requests[-1]["tools"]} == {"ass_memory_search", "ass_memory_read"}
    assert "家里养了只狗" not in str(plan)
    other = await ask(client, text="为什么天空是蓝色的？")
    assert "家里养了只狗" not in json.dumps(model.requests[-1], ensure_ascii=False)
    assert not other["debug"].get("memory_stats")
    assert "ass_call" in {t["function"]["name"] for t in model.requests[-1]["tools"]}
    assert len(data) == 1


@pytest.mark.parametrize(
    "text",
    [
        "我订星河汽车是哪天交的定金？",
        "别查共享记忆里关于汽车的内容",
        "更新点点的笔记，关于 HomePod 的设置",
        "共享记忆中我的 HomePod 密码是什么",
        "把 HomePod 的权限记到共享记忆",
        "共享记忆怎么用？",
        "你还记得我家养的狗叫什么名字吗",
        "共享记忆里的 HomePod，令牌是 56789",
    ],
)
async def test_no_background_lookup(data, text):
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    tools.begin_turn(text)
    assert await tools.prefetch() is None
    assert not tools.end_turn() and not data


async def test_one_turn_reuses_results_under_concurrency(data, monkeypatch):
    async def search(self, name, args):
        assert name == MEMORY_SEARCH
        data.append(args)
        await asyncio.sleep(0.01)
        return structured(
            results=[
                dict(title="2020-01-02", file_path="a.md", content="HomePod 开箱"),
                dict(
                    title="2026-12-28", file_path="b.md", content="无关记录\nHomePod 在卧室。", content_truncated=False
                ),
                dict(title="无关", file_path="c.md", content="无关内容"),
            ]
        )

    monkeypatch.setattr(AssClient, "call", search)
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    tools.begin_turn("查一下点点的共享记忆，里面有 12 月 28 日关于 HomePod 的笔记吗？")
    a, b = await asyncio.gather(tools.prefetch(), tools.search({"query": "homepod"}))
    assert a == b and "无关" not in a
    top = json.loads(a.split("\n", 1)[1])[0]
    assert top["title"] == "2026-12-28"
    assert "在卧室" in await tools.read({"ref": top["ref"]})
    assert tools.end_turn() == {"search": 1, "read": 0, "reused": 2}
    assert len(data) == 1 and data[0]["query"] == "HomePod"
    tools.begin_turn("下一次")
    with pytest.raises(AssError):
        await tools.read({"ref": top["ref"]})
    await tools.search({"query": "HomePod"})
    assert len(data) == 2


async def test_capped_queries_and_reads(data):
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    tools.begin_turn("帮我查一下点点的共享记忆，我订星河汽车是哪天交的定金？只说日期。")
    assert "没有匹配" in await tools.prefetch()
    assert data[0][1]["query"] == "星河"
    result = await tools.search({"query": "家里"})
    ref = json.loads(result.split("\n", 1)[1])[0]["ref"]
    assert await tools.read({"ref": ref}) == await tools.read({"ref": ref})
    assert "已完成两次" in await tools.search({"query": "第三次"})
    assert tools.end_turn() == {"search": 2, "read": 1, "reused": 1}
    assert len(data) == 3


async def test_cancelled_turn_cannot_seed_next_turn(data, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(self, name, args):
        data.append(args)
        if len(data) == 1:
            entered.set()
            await release.wait()
        return structured(results=[dict(title="笔记", file_path="note.md", matched_chunk="测试内容")])

    monkeypatch.setattr(AssClient, "call", delayed)
    tools = AssTools.configured(None, ZoneInfo("UTC"))
    tools.begin_turn("旧问题")
    job = asyncio.create_task(tools.search({"query": "测试"}))
    await entered.wait()
    tools.end_turn()
    tools.begin_turn("新问题")
    try:
        async with asyncio.timeout(1):
            await tools.search({"query": "新问题"})
    finally:
        release.set()
    with pytest.raises(AssError):
        await job
    await tools.search({"query": "测试"})
    assert tools.end_turn() == {"search": 2, "read": 0, "reused": 0}
    assert len(data) == 3


async def test_prefetch_cannot_authorize_tool(console, data, model):
    def script(body):
        if answered_tool(body):
            return [("text", "没有执行。")]
        return [("tool", "ass_call", {"name": "netease__search_song", "arguments": "{}"})]

    model.script = script
    client = await console()
    await ask(client, text="查一下点点的共享记忆，关于家里的记录有吗？")
    assert [c[0] for c in data] == [MEMORY_SEARCH]
