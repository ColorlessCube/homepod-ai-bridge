"""合成服务认证只读取服务器配置，控制台只看到是否可用。"""

from __future__ import annotations

import os
from pathlib import Path

from ..config import Assistant, GoogleTts, OpenAiTts, secret


class VoiceProblem(ValueError):
    """只包含预先定义的安全提示，不携带上游响应或原始异常。"""


def openai_key(assistant: Assistant | None, overrides: dict | None = None) -> str | None:
    if key := secret("OPENAI_API_KEY"):
        return key
    # 兼容网关与 ChatGPT OAuth 的令牌不能转发给官方语音接口。
    if not assistant or assistant.use_oauth or assistant.base_url.rstrip("/") != "https://api.openai.com/v1":
        return None
    if overrides and assistant.token_env in overrides:
        value = overrides[assistant.token_env]
        return value.strip() if isinstance(value, str) else None
    return assistant.api_key


def google_path() -> str | None:
    path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
    try:
        if path and Path(path).is_absolute() and Path(path).is_file() and os.access(path, os.R_OK):
            return path
    except (ValueError, OSError):
        pass
    return None


def problem(options: object, assistant: Assistant, overrides: dict | None = None) -> str | None:
    if isinstance(options, OpenAiTts) and not openai_key(assistant, overrides):
        return "需要配置 OPENAI_API_KEY 或使用直连 OpenAI 的问答密钥"
    if isinstance(options, GoogleTts) and not google_path():
        return "未挂载 Google Cloud 服务账号文件，请在服务器设置 GOOGLE_APPLICATION_CREDENTIALS"
    return None
