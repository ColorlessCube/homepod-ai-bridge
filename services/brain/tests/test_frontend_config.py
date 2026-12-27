"""测试前端全项配置（API URL/Key/Model）、密钥持久化与脱敏、代理管理转发及内置网页抓取防护。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from aiohttp import web

from homepod_brain.assistant.tools import fetch, html_to_text
from homepod_brain.config import load_config, secret


async def test_frontend_configures_all_api_urls_models_and_secrets_with_persistence(console, tmp_path):
    client = await console()
    patch = {
        "jev": {"url": "https://jev.example.com/v1/systemone", "model": "jev-custom-1"},
        "assistant": {
            "base_url": "https://llm.example.com/v1",
            "model": "gpt-4o-mini",
            "thinking": "low",
            "prompt": "简洁口语回答。",
        },
        "tts": {
            "backends": {
                "fish": {"url": "https://fish.example.com/v1/tts", "headers": {"model": "s3-pro"}},
                "service": {"url": "https://tts.example.com/v1/audio/speech", "body": {"model": "tts-1", "input": "{text}", "voice": "{voice}", "response_format": "mp3"}},
            }
        },
        "home_assistant": {"url": "http://ha.local:8123"},
        "secrets": {
            "JEV_TOKEN": "jev-secret-123456",
            "ASSISTANT_TOKEN": "sk-assistant-987654",
            "FISH_API_KEY": "fish-key-abcdef",
            "TTS_TOKEN": "tts-key-ghijkl",
            "HA_TOKEN": "ha-long-lived-token",
        },
    }
    resp = await client.patch("/admin/settings", json=patch)
    assert resp.status == 200, await resp.text()
    raw_text = await resp.text()
    # 严禁向浏览器回传明文密钥
    for raw_secret in ("jev-secret-123456", "sk-assistant-987654", "fish-key-abcdef", "tts-key-ghijkl", "ha-long-lived-token"):
        assert raw_secret not in raw_text

    data = await resp.json()
    assert data["config"]["jev"]["url"] == "https://jev.example.com/v1/systemone"
    assert data["config"]["jev"]["model"] == "jev-custom-1"
    assert data["config"]["assistant"]["base_url"] == "https://llm.example.com/v1"
    assert data["config"]["assistant"]["model"] == "gpt-4o-mini"
    assert data["config"]["tts"]["backends"]["fish"]["url"] == "https://fish.example.com/v1/tts"
    assert data["config"]["tts"]["backends"]["service"]["url"] == "https://tts.example.com/v1/audio/speech"
    assert data["secrets"]["JEV_TOKEN"]["configured"] is True
    assert data["secrets"]["JEV_TOKEN"]["source"] == "ui"
    assert data["secrets"]["ASSISTANT_TOKEN"]["hint"].startswith("sk-")

    # 密钥文件权限应为 0600，重启后仍可读取
    secrets_file = Path(os.environ["BRAIN_DATA_DIR"]) / "secrets.json"
    assert secrets_file.is_file()
    assert (secrets_file.stat().st_mode & 0o777) == 0o600

    reloaded = await console()
    again = await (await reloaded.get("/admin/settings")).json()
    assert again["config"]["assistant"]["model"] == "gpt-4o-mini"
    assert again["secrets"]["JEV_TOKEN"]["configured"] is True
    assert secret("JEV_TOKEN") == "jev-secret-123456"

    # 清除前端保存的密钥
    cleared = await reloaded.patch("/admin/secrets", json={"JEV_TOKEN": ""})
    assert cleared.status == 200
    assert (await cleared.json())["secrets"]["JEV_TOKEN"]["configured"] is False


async def test_proxy_admin_forwarding(console, stub, monkeypatch):
    seen: list[tuple[str, str, object]] = []

    async def fake_proxy(request: web.Request) -> web.Response:
        if request.path != "/healthz":
            assert request.headers.get("Authorization") == "Bearer proxy-secret"
        body = await request.json() if request.method in ("PUT", "POST") and request.can_read_body else None
        seen.append((request.method, request.path, body))
        if request.path == "/healthz":
            return web.json_response({"status": "ok", "proxy_port": 8080, "direct_tls_port": 8443})
        if request.path == "/v1/bridge":
            return web.json_response({"mode": "on", "effective_mode": "on", "allow_all": True, "devices": [], "hold_ms": 8000, "test_hold_ms": 2000, "brain_configured": True, "transport": "stream"})
        if request.path == "/v1/devices":
            return web.json_response({"allow_all": True, "devices": [{"id": "DEV-1", "masked": "DEV-…1234", "label": "客厅", "bridged": True}]})
        if request.path == "/v1/policy":
            return web.json_response({"version": 1, "default": {"action": "passthrough"}, "rules": []})
        if request.path == "/v1/sessions":
            return web.json_response({"sessions": []})
        if request.path == "/v1/homekit/templates":
            return web.json_response({"templates": []})
        return web.json_response({"ok": True})

    monkeypatch.setenv("PROXY_MGMT_URL", await stub(fake_proxy))
    monkeypatch.setenv("PROXY_MGMT_TOKEN", "proxy-secret")

    client = await console()
    ov = await (await client.get("/admin/proxy/overview")).json()
    assert ov["configured"] is True and ov["online"] is True
    assert ov["health"]["direct_tls_port"] == 8443
    assert ov["devices"]["devices"][0]["label"] == "客厅"

    put_resp = await client.put("/admin/proxy/bridge", json={"mode": "hold"})
    assert put_resp.status == 200
    assert ("PUT", "/v1/bridge", {"mode": "hold"}) in seen


async def test_direct_web_fetch_blocks_private_ips_and_parses_html(monkeypatch):
    title, text = html_to_text("<html><head><title>测试页</title><style>body{color:red}</style></head><body><h1>标题</h1><p>正文内容[注 1]</p><script>evil()</script></body></html>")
    assert title == "测试页"
    assert "正文内容" in text and "evil" not in text and "注 1" not in text

    monkeypatch.setenv("WEB_FETCH_PROVIDER", "direct")
    monkeypatch.setenv("WEB_FETCH_ENABLED", "true")
    cfg = load_config().assistant
    with pytest.raises(ValueError, match="公开互联网"):
        await fetch(cfg, None, "http://127.0.0.1:8790/healthz")
