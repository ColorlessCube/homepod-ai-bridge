"""使用本机 aiohttp 替身及内存回调，不生成真实操作。"""

import asyncio
import json
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from homepod_brain.assistant import approvals
from homepod_brain.assistant.approvals import Approvals
from homepod_brain.assistant.ass_transport import AssError

KEY = secrets.token_urlsafe(32)
AUTH = {"Authorization": "Bearer " + KEY}
PATH = "/approval/requests"


@pytest.fixture
async def phone():
    queue = Approvals(KEY)
    app = web.Application()
    queue.install(app)
    async with TestClient(TestServer(app)) as client:
        yield queue, client


async def rows(client):
    response = await client.get(PATH, headers=AUTH)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers
    data = await response.json()
    assert KEY not in json.dumps(data)
    return data["requests"]


async def decide(client, rid, decision="approve"):
    origin = str(client.make_url("/").origin())
    response = await client.post(PATH + "/" + rid, headers={**AUTH, "Origin": origin}, json={"decision": decision})
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers
    return response.status, await response.json()


async def terminal(client):
    async with asyncio.timeout(1):
        while True:
            item = (await rows(client))[0]
            if item["status"] != "running":
                return item
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("key", ["", "short", "a" * 50, "many words" * 6, "unsafe\r\n" + KEY])
def test_key(key):
    with pytest.raises(ValueError):
        Approvals(key)


async def test_phone_auth_same_origin_and_no_ambient_credentials(phone):
    queue, client = phone
    run = AsyncMock()
    queue.submit("tool", {}, "审批案例", run)
    rid = (await rows(client))[0]["id"]
    for headers, status in (
        ({}, 401),
        ({"Authorization": "Bearer brain-admin"}, 401),
        ({"Authorization": KEY}, 401),
        ({"Cookie": "token=" + KEY}, 401),
        ([("Authorization", AUTH["Authorization"])] * 2, 401),
        ({**AUTH, "Origin": "https://untrusted.invalid"}, 403),
        ({**AUTH, "Origin": "null"}, 403),
        ({**AUTH, "Sec-Fetch-Site": "cross-site"}, 403),
        ({**AUTH, "Cookie": "admin=1"}, 403),
    ):
        for response in [
            await client.get(PATH, headers=headers),
            await client.post(PATH + "/" + rid, headers=headers, json={"decision": "approve"}),
        ]:
            assert response.status == status
            assert response.headers["Cache-Control"] == "no-store"
            assert "Access-Control-Allow-Origin" not in response.headers
            assert rid not in await response.text()
    assert (await client.get(PATH + "?key=fake", headers=AUTH)).status == 403
    assert (await rows(client))[0]["status"] == "pending"
    run.assert_not_called()


async def test_replay_and_nonblocking_poll(phone):
    queue, client = phone
    started, release = asyncio.Event(), asyncio.Event()

    async def perform():
        started.set()
        await release.wait()
        return "  完成了   " + "好" * 300

    run = AsyncMock(side_effect=perform)
    prompt = queue.submit("add_note", {"data": {"title": "示例"}}, "写一条", run)
    pending = (await rows(client))[0]
    rid = pending["id"]
    assert KEY not in prompt and rid not in prompt and "手机" in prompt
    assert 0 < pending["expires_in"] <= 180
    assert pending == {
        "id": rid,
        "tool": "add_note",
        "arguments": {"data": {"title": "示例"}},
        "question": "写一条",
        "status": "pending",
        "summary": None,
        "expires_in": pending["expires_in"],
    }
    run.assert_not_called()
    async with asyncio.timeout(2):
        results = await asyncio.gather(*(decide(client, rid) for _ in range(8)))
        await started.wait()
    assert sorted(r[0] for r in results) == [202] + [409] * 7
    assert (await rows(client))[0]["status"] == "running"
    assert (await decide(client, rid, "deny"))[0] == 409
    release.set()
    row = await terminal(client)
    assert row["status"] == "succeeded" and row["summary"].startswith("完成了")
    assert len(row["summary"]) <= 200 and row["expires_in"] == 0
    assert (await decide(client, rid))[0] == 409
    run.assert_awaited_once_with()


async def test_deny_and_invalid_decisions(phone):
    queue, client = phone
    run = AsyncMock()
    queue.submit("tool", {}, "拒绝", run)
    rid = (await rows(client))[0]["id"]
    for raw in [
        b"",
        b"[]",
        b'{"decision":"yes"}',
        b'{"decision":"approve","arguments":{}}',
        b'{"decision":"deny","decision":"approve"}',
        b'{"decision":"approve"}' + b" " * 513,
    ]:
        res = await client.post(PATH + "/" + rid, data=raw, headers={**AUTH, "Content-Type": "application/json"})
        assert res.status == 400
    assert (await client.post(PATH + "/" + rid, headers=AUTH, data='{"decision":"approve"}')).status == 400
    assert (await decide(client, "unknown"))[0] == 404
    assert await decide(client, rid, "deny") == (200, {"status": "denied"})
    assert (await decide(client, rid))[0] == 409
    assert (await rows(client))[0]["status"] == "denied"
    run.assert_not_called()


async def test_approval_rechecks_expiry_and_retires_history(phone, monkeypatch):
    queue, client = phone
    now = 1000
    monkeypatch.setattr(approvals, "time", SimpleNamespace(monotonic=lambda: now))
    run = AsyncMock()
    queue.submit("tool", {}, "过期", run)
    rid = (await rows(client))[0]["id"]
    now += 180
    assert await decide(client, rid) == (410, {"status": "expired"})
    assert (await rows(client))[0]["expires_in"] == 0
    now += approvals._KEEP_S
    assert not await rows(client)
    assert (await decide(client, rid))[0] == 404
    run.assert_not_called()


async def test_snapshot_tampering_and_limits(phone):
    queue, client = phone
    args = {"a": [1]}
    run = AsyncMock()
    queue.submit("tool", args, "写 1", run)
    for n in range(20):
        queue.submit(f"other{n}", {"n": n}, "写１", run)
    args["a"][0] = 3
    (row,) = await rows(client)
    assert row["arguments"] == {"a": [1]}
    assert await decide(client, row["id"]) == (409, {"status": "failed"})
    for n in range(40):
        queue.submit("tool", {}, f"别的问题{n}", run)
    assert sum(item["status"] == "pending" for item in await rows(client)) == approvals._ACTIVE
    run.assert_not_called()


@pytest.mark.parametrize("error,status", [(RuntimeError, "failed"), (AssError, "unknown"), (TimeoutError, "unknown")])
async def test_safe_failure_and_no_retry(phone, error, status):
    queue, client = phone
    run = AsyncMock(side_effect=error("private details " + KEY))
    queue.submit("tool", {}, "异常", run)
    rid = (await rows(client))[0]["id"]
    assert (await decide(client, rid))[0] == 202
    row = await terminal(client)
    assert row["status"] == status and row["summary"] is None
    assert "private details" not in json.dumps(row)
    assert (await decide(client, rid))[0] == 409
    run.assert_awaited_once()


async def test_timeout_and_shutdown(phone, monkeypatch):
    queue, client = phone
    monkeypatch.setattr(approvals, "_RUN_S", 0.02)
    run = AsyncMock(side_effect=asyncio.Event().wait)
    queue.submit("tool", {}, "超时", run)
    rid = (await rows(client))[0]["id"]
    await decide(client, rid)
    assert (await terminal(client))["status"] == "unknown"
    assert (await decide(client, rid))[0] == 409
    run.assert_awaited_once()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def pending():
        try:
            started.set()
            await asyncio.Future()
        finally:
            cancelled.set()

    queue.submit("tool", {}, "停机", pending)
    await decide(client, (await rows(client))[0]["id"])
    async with asyncio.timeout(1):
        await started.wait()
        await queue.close()
        await cancelled.wait()
    assert (await client.get(PATH, headers=AUTH)).status == 401
    assert not queue._tasks and not queue._items


async def test_no_keys_in_questions_or_summaries(phone):
    queue, client = phone
    run = AsyncMock(return_value=KEY)
    queue.submit("tool", {"arg": KEY}, "不展示密钥", run)
    queue.submit("tool", {}, KEY, run)
    assert not await rows(client)
    queue.submit("tool", {}, "摘要", run)
    await decide(client, (await rows(client))[0]["id"])
    assert (await terminal(client))["summary"] is None
