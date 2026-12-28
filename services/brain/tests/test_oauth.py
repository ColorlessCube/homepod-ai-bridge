"""控制台授权、进程隔离与热切换。网络、登录账号和模型均为测试替身。"""

import asyncio
import json
from pathlib import Path

import pytest

from homepod_brain.admin import SERVICE
from homepod_brain.assistant import oauth
from homepod_brain.assistant.tools import _fetch_token, _search_token

URL = "/admin/assistant/oauth"
MOCK = Path(__file__).resolve().with_name("mock_oauth.mjs").as_uri()


async def _state(client, action=None):
    response = await client.post(f"{URL}/{action}", json={}) if action else await client.get(URL)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = await response.text()
    assert all(s not in body for s in ("test-refresh-", ".signature", "private-test-", "test-account"))
    return json.loads(body)


async def _until(client, *statuses):
    async with asyncio.timeout(25):
        while True:
            state = await _state(client)
            if state["status"] in statuses:
                return state
            if state["status"] == "error":
                pytest.fail(str(state))
            await asyncio.sleep(0.05)


async def _mode(client, mode):
    response = await client.patch("/admin/settings", json={"assistant": {"auth_mode": mode}})
    assert response.status == 200, await response.text()
    return await response.json()


@pytest.fixture
def offline(monkeypatch, request):
    launch = asyncio.create_subprocess_exec
    environments = []

    async def isolated(*args, **kwargs):
        env = kwargs.get("env", {})
        if "PI_CODING_AGENT_DIR" in env:
            environments.append((args, env.copy()))
            if "HOMEPOD_ASSISTANT_TOKEN" not in env:
                env["NODE_OPTIONS"] = f"--import={MOCK}"
                if request.node.get_closest_marker("parametrize") and "codex_id" in request.node.funcargs:
                    env["EXPECT_MODEL"] = request.node.funcargs["codex_id"]
                if (Path(env["HOME"]) / "fail-grant").exists():
                    env["FAIL_GRANT"] = "refresh_token"
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", isolated)
    return environments


async def test_device_login_and_real_pi_request(console, monkeypatch, offline, tmp_path, caplog):
    monkeypatch.setenv("ASSISTANT_TOKEN", "old-api-key-secret")
    monkeypatch.setenv("ASSISTANT_BASE_URL", "https://old-key-provider.invalid/v1")
    client = await console()
    assistant = client.app[SERVICE].assistant
    assert assistant.ready and not assistant.config.use_oauth
    assert (await _state(client))["status"] == "signed_out"
    settings = await _mode(client, "chatgpt_oauth")
    assert settings["options"]["assistant"]["unavailable"]
    assert not assistant.ready
    assert _search_token(assistant.config) is _fetch_token(assistant.config) is None
    await asyncio.gather(*(_state(client, "start") for _ in range(3)))
    prompt = await _until(client, "pending")
    assert prompt["user_code"] == "ABCD-1234" and prompt["verification_uri"] == oauth.VERIFY_URL
    state = await _until(client, "authorized")
    assert state["authorized"] and "user_code" not in state
    assert len(offline) == 1 and assistant.ready
    path = assistant.oauth.path
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not list(path.parent.glob(".login-*"))
    assert (await (await client.get("/healthz")).json())["capabilities"]["assistant"]
    result = await asyncio.wait_for(assistant.ask("test", "你好", {}), timeout=25)
    assert result.text == "测试成功。", result.problem
    assert (path.parent / "events").read_text().splitlines() == ["refresh_token", "codex_response"]
    assert (await _state(client))["expires_at"] > state["expires_at"]
    args, env = offline[-1]
    assert args[args.index("--provider") + 1] == "openai-codex"
    assert args[args.index("--model") + 1] == "gpt-6.2-sol"
    assert not (path.parent / "models.json").exists()
    for _, environment in offline:
        assert "HOMEPOD_ASSISTANT_TOKEN" not in environment
        assert "old-api-key-secret" not in environment.values()
    assert "BRAIN_ADMIN_TOKEN" not in env
    for url in ("/admin/settings", "/admin/services", "/healthz"):
        body = await (await client.get(url)).text()
        assert all(x not in body for x in ("test-refresh-", ".signature", "private-test-", "ABCD-1234"))
    assert "test-refresh-" not in caplog.text
    assert "test-refresh-" not in (tmp_path / "data/settings.json").read_text()
    await client.close()
    client = await console()
    assistant = client.app[SERVICE].assistant
    assert assistant.config.use_oauth and assistant.ready
    settings = await _mode(client, "api_key")
    assert settings["config"]["assistant"]["model"] == "test-model"
    assert assistant.config.api_key == "old-api-key-secret" and path.exists()
    await _mode(client, "chatgpt_oauth")
    assert (await _state(client, "logout"))["status"] == "signed_out"
    assert not path.exists() and not assistant.ready
    await _mode(client, "api_key")
    assert assistant.ready and assistant.config.api_key == "old-api-key-secret"


async def test_cancel_preserves_previous_login_and_logout_stops_pending_login(console, offline):
    client = await console()
    auth = client.app[SERVICE].assistant.oauth
    auth.home.mkdir(mode=0o700, parents=True)
    before = '{"openai-codex":{"type":"oauth","access":"a","refresh":"r","expires":1}}'
    auth.path.write_text(before)
    for action in ("cancel", "logout"):
        await _state(client, "start")
        await _until(client, "pending")
        result = await _state(client, action)
        assert "user_code" not in result and not list(auth.home.glob(".login-*"))
        if action == "cancel":
            assert result["authorized"] and auth.path.read_text() == before
        else:
            assert not result["authorized"] and not auth.path.exists()


async def test_only_admin_can_authorize_and_credentials_cannot_be_injected(brain, monkeypatch):
    monkeypatch.setenv("BRAIN_API_TOKEN", "not-admin")
    monkeypatch.setenv("BRAIN_ADMIN_TOKEN", "admin")
    client = await brain()
    for token in ("", "not-admin"):
        client.session.headers["Authorization"] = "Bearer " + token
        assert (await client.get(URL)).status == 401
        for action in ("start", "cancel", "logout"):
            assert (await client.post(f"{URL}/{action}", json={})).status == 401
    client.session.headers["Authorization"] = "Bearer admin"
    assert (await client.post(URL + "/start", json={"access_token": "no"})).status == 400
    for patch in ({"oauth_token": "no"}, {"auth_mode": "other"}, {"oauth_model": "--flag"}):
        assert (await client.patch("/admin/settings", json={"assistant": patch})).status == 400
    assert (await _state(client))["status"] == "signed_out"


@pytest.mark.parametrize("bad_url", [True, False])
async def test_expiry_and_invalid_prompt_clear_code(console, monkeypatch, bad_url):
    class Child:
        returncode = None
        stdout = asyncio.StreamReader()

        async def wait(self):
            if self.returncode is None:
                await asyncio.sleep(60)
            return self.returncode

        def kill(self):
            self.returncode = -9

    async def launch(command, home):
        url = "https://invalid.example" if bad_url else oauth.VERIFY_URL
        data = {"user_code": "TEST-1234", "verification_uri": url, "expires_in": 1}
        Child.stdout.feed_data(json.dumps(data).encode() + b"\n")
        return Child()

    monkeypatch.setattr(oauth, "_launch", launch)
    client = await console()
    await _state(client, "start")
    state = await _until(client, "error" if bad_url else "expired")
    assert "user_code" not in state and not state["authorized"]


async def test_refresh_failure_does_not_fall_back_to_key_and_recovers(console, model, offline, caplog):
    client = await console()
    assistant = client.app[SERVICE].assistant
    key_reply = await assistant.ask("test", "第一轮", {})
    assert key_reply.text.endswith("第一轮")
    await _state(client, "start")
    await _until(client, "authorized")
    await _mode(client, "chatgpt_oauth")
    auth = assistant.oauth
    previous = auth.path.read_bytes()
    bad = auth.home / "fail-grant"
    bad.touch()
    failed = await assistant.ask("test", "不会发给原有 API", {})
    assert failed.problem == "请检查 ChatGPT 授权"
    assert (await _state(client))["status"] == "error"
    assert auth.path.read_bytes() == previous
    assert len(model.requests) == 1 and "private-test-" not in caplog.text
    bad.unlink()
    assert (await assistant.ask("test", "重试", {})).text == "测试成功。"
    assert (await _state(client))["status"] == "authorized"
    await _mode(client, "api_key")
    assert (await assistant.ask("test", "切回原模型", {})).text.endswith("切回原模型")
    assert len(model.requests) == 2 and "不会发给原有" not in str(model.requests)
    assert offline[-1][1]["HOMEPOD_ASSISTANT_TOKEN"] == "test-assistant-token"
    assert auth.path.exists()


async def test_logout_drains_current_turn_and_denies_new_requests(console):
    client = await console()
    assistant = client.app[SERVICE].assistant
    auth = assistant.oauth
    auth.home.mkdir(mode=0o700, parents=True)
    auth.path.write_text('{"openai-codex":{"type":"oauth","access":"a","refresh":"r","expires":1}}')
    await _mode(client, "chatgpt_oauth")
    async with assistant._lock:
        state = await _state(client, "logout")
        assert state == {"status": "signing_out", "authorized": False}
        assert not assistant.ready and auth.path.exists()
        assert (await _state(client, "start")) == state
    await _until(client, "signed_out")
    assert not auth.path.exists()


async def test_cancel_during_auth_mode_switch_retries_cleanup(console, model, monkeypatch):
    client = await console()
    assistant = client.app[SERVICE].assistant
    assert (await assistant.ask("test", "你好", {})).text
    previous = assistant._server
    original_close = assistant._pi.close
    started = asyncio.Event()

    async def blocked_close():
        started.set()
        await asyncio.Event().wait()

    await _mode(client, "chatgpt_oauth")
    with monkeypatch.context() as m:
        m.setattr(assistant._pi, "close", blocked_close)
        task = asyncio.create_task(assistant._ready())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert assistant._restart and assistant._server is previous
    await original_close()
    await _mode(client, "api_key")
    await assistant.ask("test", "继续", {})
    assert assistant._server is not previous and not assistant._restart


@pytest.mark.parametrize(
    "codex_id",
    (
        "gpt-5.6-luna gpt-5.6-sol gpt-5.6-terra gpt-6-astra gpt-6-luna gpt-6-sol "
        "gpt-6.1-sol gpt-6.1-terra gpt-6.2-astra gpt-6.2-sol gpt-6.3-astra"
    ).split(),
)
async def test_codex_payload_high(console, monkeypatch, offline, codex_id):
    monkeypatch.setenv("ASSISTANT_OAUTH_MODEL", codex_id)
    monkeypatch.setenv("ASSISTANT_THINKING", "high")
    client = await console()
    await _mode(client, "chatgpt_oauth")
    await _state(client, "start")
    await _until(client, "authorized")
    assistant = client.app[SERVICE].assistant
    result = await asyncio.wait_for(assistant.ask("test", "你好", {}), timeout=25)
    assert result.text == "测试成功。", result.problem
