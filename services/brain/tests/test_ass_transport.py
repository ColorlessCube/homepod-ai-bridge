"""只用本机替身，HTTPS 目标在 aiohttp 发出请求前替换为隔离测试地址。"""

import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from homepod_brain.assistant.ass_transport import AssClient, AssError

URL = "https://ass.invalid:18443/api/mcp"
TOKEN = "ass_test_only_private"
VERSION = "2025-11-25"
TOOL = {"name": "list_demo", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
ANSWER = {"content": [{"type": "text", "text": "结果"}], "structuredContent": {"result": {"count": 2}}}


class Stub:
    def __init__(self):
        self.requests = []
        self.headers = []
        self.override = None

    @property
    def methods(self):
        return [body["method"] for body in self.requests]

    async def handle(self, request):
        self.headers.append(request.headers)
        if request.path != "/api/mcp":
            return web.Response(status=403)
        msg = await request.json()
        self.requests.append(msg)
        method = msg["method"]
        if self.override:
            error = self.override(msg, request)
            if error is not None:
                return error
        if method == "initialize":
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {}}}
        elif method == "notifications/initialized":
            return web.Response(status=202)
        elif method == "tools/list":
            if "cursor" in msg["params"]:
                result = {"tools": [dict(TOOL, name="more")]}
            else:
                result = {"tools": [TOOL], "nextCursor": "page2"}
        else:
            result = ANSWER
        reply = web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        reply.set_cookie("backend", "not-for-sharing")
        return reply


@pytest.fixture
async def setup(monkeypatch):
    stub = Stub()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", stub.handle)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            headers={"Cookie": "ambient=1", "Authorization": "Basic ignored"},
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        ) as http,
    ):
        original = aiohttp.ClientSession.post

        def local(session, url, **kwargs):
            assert url == URL
            return original(session, server.make_url("/api/mcp"), **kwargs)

        monkeypatch.setattr(aiohttp.ClientSession, "post", local)
        yield stub, http


@pytest.mark.parametrize(
    "url",
    [
        "http://ass.invalid/api/mcp",
        "https://a:b@ass.invalid/api/mcp",
        "https://@ass.invalid/api/mcp",
        "https://ass.invalid/api/mcp?",
        URL + "#",
        URL + "/",
        URL + "?token=x",
        URL + "#session",
        "https://ass.invalid:0/api/mcp",
        "https://ass.invalid:70000/api/mcp",
        "https://ass.invalid\n/api/mcp",
        "https://ass.invalid\\else/api/mcp",
        "https://ass.invalid/api/%6dcp",
    ],
)
def test_bad_url(url):
    with pytest.raises(AssError):
        AssClient(None, url, TOKEN)


@pytest.mark.parametrize("token", ["", "bad value", "unsafe\r\nFoo: x", "\x00"])
def test_bad_token(token):
    with pytest.raises(AssError):
        AssClient(None, URL, token)


async def test_one_handshake_even_for_concurrent_operations_and_no_ambient_credentials(setup):
    stub, http = setup
    client = AssClient(http, URL, TOKEN)
    catalog, answer = await asyncio.gather(client.tools(), client.call("list_demo", {"limit": 2}))
    assert catalog == {"list_demo": TOOL, "more": dict(TOOL, name="more")}
    assert answer == ANSWER
    assert stub.methods[:2] == ["initialize", "notifications/initialized"]
    assert stub.methods.count("initialize") == stub.methods.count("tools/call") == 1
    assert "id" not in stub.requests[1]
    assert len({p["id"] for p in stub.requests if "id" in p}) == 4
    listing = [p for p in stub.requests if p["method"] == "tools/list"]
    assert listing[-1]["params"] == {"cursor": "page2"}
    assert next(p for p in stub.requests if p["method"] == "tools/call")["params"] == {
        "name": "list_demo",
        "arguments": {"limit": 2},
    }
    for headers in stub.headers:
        assert headers.getall("Authorization") == [f"Bearer {TOKEN}"]
        assert "Cookie" not in headers
        assert headers["MCP-Protocol-Version"] == VERSION
        assert headers["Accept"] == "application/json, text/event-stream"
    assert TOKEN not in json.dumps(stub.requests)
    assert not http.closed and not list(http.cookie_jar)


async def test_sse_with_comments_notifications_and_multiline_data(setup):
    stub, http = setup

    def sse(msg, _):
        if msg["method"] == "tools/call":
            payload = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": ANSWER}, ensure_ascii=False)
            return web.Response(
                content_type="text/event-stream",
                text=(
                    ': alive\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
                    "event: message\r\ndata: {\r\ndata: " + payload[1:] + "\r\n\r\n"
                ),
            )

    stub.override = sse
    assert await AssClient(http, URL, TOKEN).call("list_demo", {}) == ANSWER


@pytest.mark.parametrize(
    "mode",
    [
        "redirect",
        "denied",
        "lost",
        "wrong_id",
        "invalid",
        "tool_error",
        "rpc_error",
        "token_reflection",
        "wrong_type",
        "too_large",
        "sse_duplicate",
    ],
)
async def test_failed_call_never_replayed_or_leaked(setup, mode):
    stub, http = setup
    detail = "private-provider-details " + TOKEN

    def failure(msg, request):
        if msg["method"] != "tools/call":
            return None
        reply = {"jsonrpc": "2.0", "id": msg["id"], "result": ANSWER}
        match mode:
            case "redirect":
                return web.Response(status=307, headers={"Location": "/private"}, text=detail)
            case "denied":
                return web.Response(status=403, text=detail)
            case "lost":
                request.transport.close()
            case "wrong_id":
                reply["id"] = str(msg["id"])
            case "invalid":
                return web.Response(content_type="application/json", text=detail)
            case "tool_error":
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": "private-provider-details"}]}
            case "rpc_error":
                reply["error"] = {"code": -32602, "message": detail}
            case "token_reflection":
                reply["result"] = {"content": [{"type": "text", "text": detail}]}
            case "wrong_type":
                return web.Response(text=json.dumps(reply))
            case "too_large":
                return web.Response(content_type="application/json", text=json.dumps(reply) + " " * (1024 * 1024))
            case "sse_duplicate":
                return web.Response(content_type="text/event-stream", text=("data: " + json.dumps(reply) + "\n\n") * 2)
        return web.json_response(reply)

    stub.override = failure
    with pytest.raises(AssError) as caught:
        await AssClient(http, URL, TOKEN).call("list_demo", {})
    assert stub.methods == ["initialize", "notifications/initialized", "tools/call"]
    assert len(stub.headers) == 3
    assert caught.value.__context__ is None
    assert "private-provider-details" not in str(caught.value) and TOKEN not in str(caught.value)


async def test_timeout_and_cancellation(setup, monkeypatch):
    _, http = setup
    started = asyncio.Event()

    async def stall(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(AssClient, "_post", stall)
    with pytest.raises(AssError):
        await AssClient(http, URL, TOKEN, timeout_s=0.02).tools()
    started.clear()
    pending = asyncio.create_task(AssClient(http, URL, TOKEN).tools())
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_catalog_cycle_fails_closed(setup):
    stub, http = setup

    def loop(msg, _):
        if msg["method"] == "tools/list":
            return web.json_response(
                {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [], "nextCursor": "again"}}
            )

    stub.override = loop
    with pytest.raises(AssError):
        await AssClient(http, URL, TOKEN).tools()
    assert stub.methods.count("tools/list") == 2
