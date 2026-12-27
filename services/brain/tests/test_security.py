"""令牌、密钥隔离、安全配置边界和环境变量文件校验。"""

import logging

import pytest
from conftest import REPO_ROOT, ask

from homepod_brain.config import ConfigError, load_config, secret


async def test_api_token_is_required_once_set(brain, fake_home, monkeypatch):
    monkeypatch.setenv("BRAIN_API_TOKEN", "test-api-token")
    client = await brain()
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        response = await client.post("/v1/process", json={"text": "打开喂食器"}, headers=headers)
        assert response.status == 401
    assert (await client.get("/v1/audio/x")).status == 401
    assert fake_home.calls == []
    allowed = {"Authorization": "Bearer test-api-token"}
    assert (await client.post("/v1/process", json={"text": "打开喂食器"}, headers=allowed)).status == 200
    assert (await client.get("/healthz")).status == 200


async def test_console_exists_only_with_its_own_token(brain, fake_home, monkeypatch):
    paths = ["/admin/settings", "/admin/requests", "/admin/entities", "/admin/services"]
    client = await brain()
    for path in paths:
        assert (await client.get(path)).status == 401

    monkeypatch.setenv("BRAIN_API_TOKEN", "test-api-token")
    monkeypatch.setenv("BRAIN_ADMIN_TOKEN", "test-admin-token")
    client = await brain()
    for path in paths:
        assert (await client.get(path, headers={"Authorization": "Bearer test-api-token"})).status == 401
        assert (await client.get(path)).status == 401
    feed = {"id": "1", "device": "pet_feeder", "action": "feed"}
    assert (
        await client.post("/admin/control", json=feed, headers={"Authorization": "Bearer test-api-token"})
    ).status == 401
    assert fake_home.calls == []
    admin = {"Authorization": "Bearer test-admin-token"}
    settings = await client.get("/admin/settings", headers=admin)
    assert settings.status == 200 and "test-ha-token" not in await settings.text()


@pytest.mark.parametrize(
    "patch",
    [
        {"server": None},
        {"server": {"port": 9999}},
        {"home_assistant": {"token_env": "ASSISTANT_TOKEN"}},
        {"jev": {"token_env": "HA_TOKEN"}},
        {"assistant": {"token_env": "HA_TOKEN"}},
        {"tts": {"backends": {"service": {"token_env": "HA_TOKEN"}}}},
        {"secrets": {"BRAIN_ADMIN_TOKEN": "unauthorized-override"}},
        {
            "devices": {
                "door": {"name": "门锁", "aliases": ["门锁"], "entity_id": "lock.door", "actions": {"turn_on": {}}}
            }
        },
        {"devices": {"kitchen_light": {"actions": {"turn_on": {"phrases": ["打开", ""]}}}}},
        {"classifier": {"rules": {"feed": {"name": "喂", "category": "local_home_control", "patterns": ["喂"]}}}},
        {"jev": {"options": {"smart_home_control": {"then": "local_home_control"}}}},
        {"apple": {"send": "never"}},
    ],
)
async def test_console_cannot_make_the_service_unsafe(console, patch):
    client = await console()
    before = await (await client.get("/admin/settings")).json()
    assert (await client.patch("/admin/settings", json=patch)).status == 400
    assert await (await client.get("/admin/settings")).json() == before


async def test_text_from_the_console_cannot_read_the_environment(console, fake_home):
    client = await console()
    patch = {"devices": {"pet_feeder": {"actions": {"feed": {"say": "${HA_TOKEN}"}}}}}
    for _ in range(2):
        assert (await client.patch("/admin/settings", json=patch)).status == 200
        assert (await ask(client, text="打开喂食器"))["text"] == "${HA_TOKEN}"
        client = await console()


async def test_secrets_never_reach_the_log(brain, fake_home, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("BRAIN_API_TOKEN", "test-api-token")
    monkeypatch.setenv("ASSISTANT_TOKEN", "test-agent-token")
    monkeypatch.setenv("ASSISTANT_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("JEV_URL", "http://127.0.0.1:9")
    for jev_token in ("", "test-jev-token"):
        monkeypatch.setenv("JEV_TOKEN", jev_token)
        client = await brain()
        client.session.headers["Authorization"] = "Bearer test-api-token"
        await ask(client, text="打开书房灯")
        await ask(client, text="为什么天空是蓝色的")
    logged = " ".join(str(record.__dict__) for record in caplog.records)
    assert all(said in logged for said in ("assistant_failed", "jev_failed", "打开书房灯"))
    for value in ("test-api-token", "test-agent-token", "test-ha-token", "test-jev-token"):
        assert value not in logged


def test_secret_from_mounted_file(monkeypatch, tmp_path):
    (tmp_path / "token").write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("HA_TOKEN_FILE", str(tmp_path / "token"))
    assert secret("HA_TOKEN") == "from-file"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("home_assistant: {token_env: eyJhbGciOi.secret}", "不能填密钥本身"),
        ("home_assistant: {url: 'http://user:eyJhbGciOi.secret@ha:8123'}", "不能带用户名和密码"),
        (
            "devices: {door: {name: 门锁, aliases: [门锁], entity_id: lock.door, actions: {turn_on: }}}",
            "allowed_domains",
        ),
        (
            "devices: {a: {name: 灯, aliases: [灯], entity_id: light.a, actions: {turn_on: {service: switch.on}}}}",
            "只能调用 light",
        ),
        (
            "devices: {a: {name: 甲, aliases: [厨房灯], entity_id: light.a, actions: {turn_on: }},"
            " b: {name: 乙, aliases: [厨房 灯], entity_id: light.b, actions: {turn_on: }}}",
            "同时属于",
        ),
        ("tts: {order: [没有这个]}", "没定义的名字"),
        ("asr: {ordr: doubao}", "ordr"),
    ],
)
def test_unsafe_or_mistyped_config_is_refused(tmp_path, change, problem):
    path = tmp_path / "bad.yaml"
    path.write_text(change, encoding="utf-8")
    with pytest.raises(ConfigError, match=problem) as error:
        load_config(path)
    assert "eyJhbGciOi" not in str(error.value)


def test_committed_env_files():
    env_example = REPO_ROOT / ".env.example"
    for line in env_example.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or not line:
            continue
        key, _, value = line.partition("=")
        assert "#" not in value, f".env.example 的 {key}：Docker Compose 会把空值后面的注释当成值"
        assert not ((key.endswith("_TOKEN") or key.endswith("_KEY")) and value), f".env.example 的 {key} 不该预设密钥"
        if key in ("JEV_URL", "ASSISTANT_BASE_URL", "FISH_URL", "TTS_URL", "HA_URL"):
            assert value == "", f".env.example 的 {key} 应留空由用户自填"
