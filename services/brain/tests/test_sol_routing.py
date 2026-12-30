"""验证模型目录、非官方网关隔离和 Pi 发往 Responses 的实际请求。"""

import asyncio
import json
from pathlib import Path

import pytest

from homepod_brain.admin import SERVICE
from homepod_brain.assistant import Assistant
from homepod_brain.config import Assistant as AssistantConfig

ROOT = "https://api.openai.com/v1"
MOCK = Path(__file__).resolve().with_name("mock_responses.mjs").as_uri()
MODELS = (
    "gpt-4.1 gpt-4.1-mini gpt-4o gpt-4o-mini gpt-5.1 gpt-5.2 gpt-5.2-pro gpt-5.3-codex "
    "gpt-5.4 gpt-5.4-mini gpt-5.4-nano gpt-5.4-pro gpt-5.5 gpt-5.5-pro gpt-5.6-sol gpt-5.6-luna "
    "gpt-5.6-terra gpt-6-astra gpt-6-sol gpt-6-luna gpt-6.1-sol gpt-6.1-terra gpt-6.2-sol gpt-6.2-astra "
    "gpt-6.3-astra chat-latest"
).split()


def provider(url, model):
    config = AssistantConfig.model_construct(base_url=url, model=model, thinking="high", context_window=128000)
    return Assistant._models(config)["providers"]["homepod"]


@pytest.mark.parametrize("model", MODELS + ["gpt-4o-2024-08-06", "gpt-5.5-2026-04-23"])
def test_openai_catalog(model):
    p = provider(ROOT + "/", model)
    assert p["api"] == "openai-responses" and p["apiKey"] == "$HOMEPOD_ASSISTANT_TOKEN"
    target = p["models"][0]
    assert target["id"] == model and target["reasoning"] == (not model.startswith("gpt-4"))
    if target["reasoning"]:
        levels = target["thinkingLevelMap"]
        assert levels["medium"] == "medium"
        assert levels["high"] == (None if model == "chat-latest" else "high")


@pytest.mark.parametrize(
    "url, model",
    [
        ("https://api.openai.com.example.invalid/v1", "gpt-6.2-sol"),
        ("https://example.invalid/v1", "gpt-5.5"),
        (ROOT + "/custom", "gpt-6.2-sol"),
        (ROOT, "gpt-6.2-sol-healthcare"),
        (ROOT, "gpt-4o-mini-transcribe"),
        (ROOT, "gpt-5-search-api"),
        (ROOT, "gpt-5.5-test-2026-01-01"),
        ("https://api.deepseek.com/v1", "deepseek-chat"),
    ],
)
def test_compatible_endpoints_are_unchanged(url, model):
    p = provider(url, model)
    assert p["api"] == "openai-completions" and p["baseUrl"] == url
    if model.startswith("deepseek"):
        assert p["models"][0]["compat"]["thinkingFormat"] == "deepseek"


@pytest.mark.parametrize(
    "model,level,expected",
    [
        ("gpt-6.2-sol", "high", "high"),
        ("gpt-6.3-astra", "off", "low"),
        ("gpt-6-luna", "off", "none"),
        ("gpt-6-luna", "medium", "medium"),
        ("gpt-6.1-terra", "max", "max"),
        ("gpt-5.5-pro", "low", "medium"),
        ("gpt-5.4-mini", "max", "xhigh"),
        ("gpt-5.1", "max", "high"),
        ("gpt-4o-mini", "high", None),
        ("chat-latest", "high", "medium"),
    ],
)
async def test_actual_pi_payload(console, monkeypatch, tmp_path, model, level, expected):
    real = asyncio.create_subprocess_exec

    async def offline(*args, **kwargs):
        env = kwargs.get("env", {})
        if "PI_CODING_AGENT_DIR" in env:
            env["NODE_OPTIONS"] = "--import=" + MOCK
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", offline)
    monkeypatch.setenv("ASSISTANT_BASE_URL", ROOT)
    monkeypatch.setenv("ASSISTANT_MODEL", model)
    monkeypatch.setenv("ASSISTANT_THINKING", level)
    monkeypatch.setenv("ASSISTANT_TOKEN", "test-openai")
    client = await console()
    assistant = client.app[SERVICE].assistant
    reply = await asyncio.wait_for(assistant.ask("test", "你好", {}), timeout=25)
    body = json.loads((tmp_path / "data/assistant/pi/sent.json").read_text())
    assert body["url"] == ROOT + "/responses" and body["model"] == model
    assert body["effort"] == expected, body
    assert body["streaming"] and body["tools"] and body["authorized"]
    assert reply.text == "测试成功。", reply.problem
