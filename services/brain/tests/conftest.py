"""测试用的服务：真实启动 HTTP 接口，外部服务换成本机的替身服务器。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from fake_model import FakeModel, Step, answered_tool, asked

from homepod_brain import secrets as secret_store
from homepod_brain.server import create_app
from homepod_brain.settings import Settings

ROOT = Path(__file__).parents[1]
REPO_ROOT = Path(__file__).parents[3]
SAMPLES = Path(__file__).with_name("samples")
TEST_CONFIG = SAMPLES / "test_brain.yaml"


def sample(name: str):
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def demo_env(monkeypatch, tmp_path):
    """每个测试从干净隔离的默认测试环境开始，避免污染本机环境变量和密钥存储。"""
    secret_store.reset()
    defaults = {
        "BRAIN_DATA_DIR": str(tmp_path / "data"),
        "ASS_MCP_URL": "",
        "ASS_MCP_TOKEN": "",
        "ASS_MCP_TOKEN_FILE": "",
        "ASS_MCP_FEATURES": "memory",
        "BRAIN_SHORTCUT_TOKEN": "",
        "BRAIN_API_TOKEN": "",
        "BRAIN_ADMIN_TOKEN": "",
        "PROXY_MGMT_URL": "",
        "PROXY_MGMT_TOKEN": "",
        "HA_BACKEND": "mock",
        "HA_URL": "",
        "HA_TOKEN": "",
        "ASR_ORDER": "test",
        "ASR_ON_FAILURE": "passthrough",
        "TTS_ORDER": "test",
        "JEV_URL": "",
        "JEV_TOKEN": "",
        "JEV_MODEL": "jev-test",
        "ASSISTANT_AUTH_MODE": "api_key",
        "ASSISTANT_OAUTH_MODEL": "gpt-6.2-sol",
        "ASSISTANT_BASE_URL": "",
        "ASSISTANT_TOKEN": "",
        "ASSISTANT_MODEL": "test-model",
        "ASSISTANT_THINKING": "off",
        "WEB_SEARCH_PROVIDER": "generic",
        "WEB_SEARCH_URL": "",
        "WEB_SEARCH_TOKEN": "",
        "WEB_FETCH_PROVIDER": "generic",
        "WEB_FETCH_ENABLED": "false",
        "WEB_FETCH_URL": "",
        "WEB_FETCH_TOKEN": "",
        "FISH_URL": "",
        "FISH_API_KEY": "",
        "TTS_URL": "",
        "TTS_TOKEN": "",
        "OPENAI_API_KEY": "",
        "OPENAI_API_KEY_FILE": "",
        "GOOGLE_APPLICATION_CREDENTIALS": "",
    }
    for key, value in defaults.items():
        monkeypatch.setenv(key, value)
    yield
    secret_store.reset()


@pytest.fixture
async def brain(aiohttp_servers) -> Callable:
    """启动服务并返回客户端。要在设置好环境变量之后调用。"""

    async def start() -> TestClient:
        app = create_app(Settings(TEST_CONFIG))
        client = TestClient(TestServer(app))
        await client.start_server()
        aiohttp_servers.append(client)
        return client

    return start


@pytest.fixture
async def stub(aiohttp_servers) -> Callable:
    """用一个处理函数充当外部服务，返回它的地址。"""

    async def start(handler) -> str:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        server = TestServer(app)
        await server.start_server()
        aiohttp_servers.append(server)
        return str(server.make_url("")).rstrip("/")

    return start


@pytest.fixture
async def aiohttp_servers():
    opened: list = []
    yield opened
    for item in reversed(opened):
        await item.close()


@pytest.fixture
async def console(brain, monkeypatch) -> Callable:
    """像界面那样带着管理令牌访问。"""
    monkeypatch.setenv("BRAIN_ADMIN_TOKEN", "test-admin-token")

    async def start() -> TestClient:
        client = await brain()
        client.session.headers["Authorization"] = "Bearer test-admin-token"
        return client

    return start


async def ask(client: TestClient, **body) -> dict:
    response = await client.post("/v1/process", json=body)
    assert response.status == 200, await response.text()
    return await response.json()


class FakeHome:
    """按 Home Assistant REST 回应作答，并记住收到的服务调用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.service_handler = None
        self.states = sample("ha_states.json")

    async def answer(self, request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != "Bearer test-ha-token":
            return web.Response(status=401, text="401: Unauthorized")
        if request.path == "/api/states":
            return web.json_response(list(self.states.values()))
        if request.method == "GET":
            entity = request.path.removeprefix("/api/states/")
            if entity not in self.states:
                return web.json_response({"message": "Entity not found."}, status=404)
            return web.json_response(self.states[entity])
        self.calls.append((request.path.removeprefix("/api/services/"), await request.json()))
        if self.service_handler:
            return await self.service_handler(request)
        return web.json_response([])


@pytest.fixture
async def fake_home(stub, monkeypatch) -> FakeHome:
    home = FakeHome()
    monkeypatch.setenv("HA_BACKEND", "rest")
    monkeypatch.setenv("HA_URL", await stub(home.answer))
    monkeypatch.setenv("HA_TOKEN", "test-ha-token")
    return home


def echo(body: dict) -> list[Step]:
    if (result := answered_tool(body)) is not None:
        return [("text", f"查到了：{result}")]
    return [("text", f"这是助手的回答：{asked(body)}")]


@pytest.fixture
async def model(stub, monkeypatch) -> FakeModel:
    fake = FakeModel(echo)
    monkeypatch.setenv("ASSISTANT_BASE_URL", await stub(fake.answer) + "/v1")
    monkeypatch.setenv("ASSISTANT_TOKEN", "test-assistant-token")
    monkeypatch.setenv("ASSISTANT_MODEL", "test-model")
    return fake
