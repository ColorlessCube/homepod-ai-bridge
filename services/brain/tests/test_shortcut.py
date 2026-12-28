"""快捷指令只可主动提问，不能管理服务或控制设备。"""


import pytest

from homepod_brain.admin import SERVICE
from homepod_brain.assistant import Reply

URL = "/v1/ask"
AUTH = {"Authorization": "Bearer shortcut-secret"}


async def test_shortcut_auth_required_even_without_api_token(brain, monkeypatch):
    monkeypatch.delenv("BRAIN_SHORTCUT_TOKEN", raising=False)
    monkeypatch.delenv("BRAIN_SHORTCUT_TOKEN_FILE", raising=False)
    client = await brain()
    assert (await client.post(URL, json={"text": "你好"})).status == 503
    monkeypatch.setenv("BRAIN_SHORTCUT_TOKEN", "shortcut-secret")
    assert (await client.post(URL, json={"text": "你好"})).status == 401
    assert (await client.post(URL, json={"text": "你好"}, headers=AUTH)).status == 503


async def test_shortcut_only_text_and_no_home_actions(brain, monkeypatch, model, fake_home):
    monkeypatch.setenv("BRAIN_API_TOKEN", "other-api")
    monkeypatch.setenv("BRAIN_ADMIN_TOKEN", "my-admin")
    monkeypatch.setenv("BRAIN_SHORTCUT_TOKEN", "shortcut-secret")
    client = await brain()
    for key in ("Bearer other-api", "Bearer my-admin", "shortcut-secret"):
        response = await client.post(URL, json={"text": "你好"}, headers={"Authorization": key})
        assert response.status == 401
    assert (await client.get("/admin/settings", headers=AUTH)).status == 401
    assert (await client.post("/v1/process", json={"text": "你好"}, headers=AUTH)).status == 401
    for body in ({"text": " "}, {"text": "a" * 2001}, {"text": 1}, {"text": "hi", "room": "x"}):
        assert (await client.post(URL, json=body, headers=AUTH)).status == 400
    response = await client.post(URL, json={"text": "打开喂食器"}, headers=AUTH)
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert await response.json() == {"text": "这是助手的回答：打开喂食器。"}
    assert len(model.requests) == 1 and not fake_home.calls


@pytest.mark.parametrize("failure", ["timeout", "error"])
async def test_shortcut_does_not_expose_model_errors(brain, monkeypatch, model, failure):
    monkeypatch.setenv("BRAIN_SHORTCUT_TOKEN", "shortcut-secret")
    client = await brain()

    async def simulated(*args):
        if failure == "timeout":
            raise TimeoutError
        return Reply(problem="sensitive upstream error")

    monkeypatch.setattr(client.app[SERVICE].assistant, "ask", simulated)
    response = await client.post(URL, json={"text": "你好"}, headers=AUTH)
    assert response.status == (504 if failure == "timeout" else 502)
    assert "sensitive" not in await response.text()
