"""界面上改的设置：只记改过的部分，叠在配置文件上，重启后仍然有效。

外部服务的地址、模型、提示词、参数和分流规则均可在前端配置；密钥单独存放在 data/secrets.json（0600），
不写入 settings.json，也不允许通过前端修改本服务的 server 段或 *_token_env 映射名。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import secrets as secret_store
from .config import Config, ConfigError, merge, read_config, validate
from .logs import event
from .web import BadRequest

log = logging.getLogger(__name__)

# 前端可配置路径白名单（* 代表任意键名）；server 段与密钥映射名保持只读以做好权限隔离。
_EDITABLE = [
    ("apple", "send"),
    ("asr", "min_confidence"),
    ("asr", "on_failure"),
    ("asr", "order"),
    ("asr", "silence_dbfs"),
    ("asr", "backends", "*", "model"),
    ("asr", "backends", "*", "timeout_s"),
    ("asr", "backends", "*", "url"),
    ("assistant", "auth_mode"),
    ("assistant", "base_url"),
    ("assistant", "compact_at_tokens"),
    ("assistant", "context_window"),
    ("assistant", "enabled"),
    ("assistant", "fetch", "body"),
    ("assistant", "fetch", "enabled"),
    ("assistant", "fetch", "provider"),
    ("assistant", "fetch", "timeout_s"),
    ("assistant", "fetch", "url"),
    ("assistant", "fetch_limit"),
    ("assistant", "idle_reset_s"),
    ("assistant", "keep_recent_tokens"),
    ("assistant", "model"),
    ("assistant", "name"),
    ("assistant", "oauth_model"),
    ("assistant", "notes_max_chars"),
    ("assistant", "page_chars"),
    ("assistant", "prompt"),
    ("assistant", "search", "body"),
    ("assistant", "search", "provider"),
    ("assistant", "search", "url"),
    ("assistant", "search_limit"),
    ("assistant", "stop_phrases"),
    ("assistant", "thinking"),
    ("assistant", "timeout_s"),
    ("classifier", "residual_penalty"),
    ("classifier", "rules"),
    ("devices",),
    ("home_assistant", "allowed_domains"),
    ("home_assistant", "backend"),
    ("home_assistant", "timeout_s"),
    ("home_assistant", "url"),
    ("jev", "instructions"),
    ("jev", "min_probability"),
    ("jev", "model"),
    ("jev", "options"),
    ("jev", "timeout_s"),
    ("jev", "unsure"),
    ("jev", "url"),
    ("records", "audio"),
    ("records", "keep"),
    ("reply", "max_chars"),
    ("reply", "messages"),
    ("reply", "modes"),
    ("reply", "silence_after_s"),
    ("reply", "siri_tts_supported"),
    ("tts", "backends", "openai", "voices"),
    ("tts", "backends", "openai", "timeout_s"),
    ("tts", "backends", "google", "voices"),
    ("tts", "backends", "google", "timeout_s"),
    ("tts", "backends", "edge", "rate"),
    ("tts", "backends", "edge", "timeout_s"),
    ("tts", "backends", "edge", "voices"),
    ("tts", "backends", "fish", "choices"),
    ("tts", "backends", "fish", "headers"),
    ("tts", "backends", "fish", "timeout_s"),
    ("tts", "backends", "fish", "url"),
    ("tts", "backends", "fish", "voice_url"),
    ("tts", "backends", "fish", "voices"),
    ("tts", "backends", "service", "body"),
    ("tts", "backends", "service", "timeout_s"),
    ("tts", "backends", "service", "url"),
    ("tts", "backends", "service", "voices"),
    ("tts", "order"),
    ("tts", "peak_dbfs"),
]

_NAMES = {
    "[key]": "编号",
    "aliases": "名字",
    "actions": "动作",
    "allowed_domains": "允许控制的设备类型",
    "apple": "Apple",
    "asr": "识别",
    "assistant": "助手",
    "auth_mode": "授权方式",
    "oauth_model": "Codex 模型",
    "backends": "来源",
    "base_url": "接口地址",
    "category": "交给谁",
    "choices": "收藏的声音",
    "classifier": "分流",
    "confidence": "把握",
    "devices": "设备",
    "entity_id": "Home Assistant 里的编号",
    "enabled": "是否启用",
    "examples": "例句",
    "fetch": "读网页",
    "home_assistant": "Home Assistant",
    "homekit_name": "Apple 家庭里的名字",
    "instructions": "分类说明",
    "jev": "Jev",
    "min_probability": "门槛",
    "model": "模型",
    "modes": "方式",
    "name": "名称",
    "on_failure": "识别失败时",
    "options": "选项",
    "order": "先后",
    "patterns": "说法",
    "phrases": "说法",
    "prompt": "提示词",
    "provider": "服务商",
    "rate": "语速",
    "records": "记录",
    "reply": "回复",
    "rules": "规则",
    "say": "回答",
    "search": "联网搜索",
    "send": "发送方式",
    "sentences": "整句说法",
    "service": "服务",
    "thinking": "思考强度",
    "then": "交给谁",
    "timeout_s": "超时时间",
    "listen_after": "说完接着听",
    "tts": "合成",
    "unsure": "把握不足时",
    "url": "接口地址",
    "voices": "声音",
}


class Settings:
    def __init__(self, path: str | Path | None = None) -> None:
        self._base = read_config(path)
        self.config = self.defaults = validate(self._base)
        self.data_dir = Path(self.config.data_dir)
        secret_store.configure(self.data_dir)
        self._file = self.data_dir / "settings.json"
        self.changes: dict[str, Any] = {}
        try:
            self.changes = _still_editable(json.loads(self._file.read_text(encoding="utf-8")), ())
            self.config = self._validated(self.changes)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, ConfigError) as exc:
            raise ConfigError(f"{self._file} 里存的设置用不了，改正或删掉它再启动。\n{exc}") from exc

    def with_patch(self, patch: dict[str, Any]) -> tuple[dict[str, Any], Config]:
        """返回改过之后的全部改动和配置，还没有生效。值写 null 是取消那处改动，用回配置文件里的。"""
        _check_editable(patch, ())
        changes = _apply(self.changes, patch)
        try:
            return changes, self._validated(changes)
        except ConfigError as exc:
            lines = [f"{_readable(place)}：{reason}" if place else reason for place, reason in exc.problems]
            raise BadRequest("；".join(lines)) from None

    def _validated(self, changes: dict[str, Any]) -> Config:
        return validate(merge(self._base, changes))

    def save(self, changes: dict[str, Any], config: Config) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        unfinished = self._file.with_suffix(".tmp")
        unfinished.write_text(json.dumps(changes, ensure_ascii=False, indent=2), encoding="utf-8")
        unfinished.replace(self._file)
        self.changes, self.config = changes, config


def _readable(path: tuple[int | str, ...]) -> str:
    return " › ".join(f"第 {part + 1} 项" if isinstance(part, int) else _NAMES.get(part, part) for part in path)


def _check_editable(patch: Any, path: tuple[str, ...]) -> None:
    if any(_fits(allowed, path) and (len(path) >= len(allowed) or (path and patch is None)) for allowed in _EDITABLE):
        return
    if not isinstance(patch, dict) or not any(_fits(allowed, path) for allowed in _EDITABLE):
        raise BadRequest(f"不能在这里改：{_readable(path)}")
    for key, value in patch.items():
        _check_editable(value, (*path, key))


def _still_editable(changes: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any]:
    kept = {}
    for key, value in changes.items():
        place = (*path, key)
        if any(len(place) >= len(allowed) and _fits(allowed, place) for allowed in _EDITABLE):
            kept[key] = value
        elif isinstance(value, dict) and any(_fits(allowed, place) for allowed in _EDITABLE):
            kept[key] = _still_editable(value, place)
        else:
            event(log, logging.WARNING, "setting_dropped", place=".".join(place))
    return kept


def _fits(allowed: tuple[str, ...], path: tuple[str, ...]) -> bool:
    return all(want in ("*", have) for want, have in zip(allowed, path, strict=False))


def _apply(changes: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = dict(changes)
    for key, value in patch.items():
        if isinstance(value, dict):
            before = result.get(key)
            merged = _apply(before if isinstance(before, dict) else {}, value)
            value = merged if merged or not value else None
        if value is None:
            result.pop(key, None)
        else:
            result[key] = value
    return result
