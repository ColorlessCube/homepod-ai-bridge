"""运行时密钥存储：支持从环境变量读取，也支持在网页前端配置并持久化到 data/secrets.json（0600 权限）。

只允许修改白名单内的外部服务密钥，不允许通过网页修改本服务自身的管理令牌。
接口永远只返回脱敏后的提示，不向浏览器回传明文密钥。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

UI_SECRET_KEYS: tuple[str, ...] = (
    "ASSISTANT_TOKEN",
    "JEV_TOKEN",
    "FISH_API_KEY",
    "TTS_TOKEN",
    "HA_TOKEN",
    "WEB_SEARCH_TOKEN",
    "WEB_FETCH_TOKEN",
    "ASR_CUSTOM_TOKEN",
)
_ALLOWED = frozenset(UI_SECRET_KEYS)

_LOCK = threading.RLock()
_FILE: Path | None = None
_VALUES: dict[str, str] = {}


def configure(data_dir: str | Path | None) -> None:
    """绑定数据目录并加载已保存的密钥文件。"""
    global _FILE, _VALUES
    with _LOCK:
        _FILE = Path(data_dir) / "secrets.json" if data_dir else None
        _VALUES = {}
        if _FILE is not None and _FILE.is_file():
            try:
                raw = json.loads(_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            if isinstance(raw, dict):
                _VALUES = {
                    str(k): str(v)
                    for k, v in raw.items()
                    if str(k) in _ALLOWED and isinstance(v, str) and v.strip()
                }


def reset() -> None:
    """清空内存状态（测试用）。"""
    global _FILE, _VALUES
    with _LOCK:
        _FILE = None
        _VALUES = {}


def _from_env(name: str) -> str | None:
    if value := os.environ.get(name):
        return value
    if path := os.environ.get(f"{name}_FILE"):
        try:
            return Path(path).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
    return None


def get(name: str | None) -> str | None:
    """按名字取密钥：优先网页保存的值，其次环境变量和 *_FILE 挂载文件。"""
    if not name:
        return None
    with _LOCK:
        if name in _ALLOWED and name in _VALUES:
            return _VALUES[name]
    return _from_env(name)


def update(changes: dict[str, Any]) -> None:
    """更新白名单内的外部服务密钥。空字符串或 null 表示清除网页保存的值。"""
    global _VALUES
    if not isinstance(changes, dict):
        raise ValueError("secrets 要是键值对")
    unknown = set(changes) - _ALLOWED
    if unknown:
        raise ValueError(f"不能通过界面修改这些密钥：{', '.join(sorted(unknown))}")
    with _LOCK:
        next_values = dict(_VALUES)
        for key, value in changes.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                next_values.pop(key, None)
            elif isinstance(value, str):
                next_values[key] = value.strip()
            else:
                raise ValueError(f"密钥 {key} 必须是字符串")
        if _FILE is not None:
            _FILE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=_FILE.parent, prefix=".secrets.", suffix=".tmp")
            try:
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(next_values, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, _FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        _VALUES = next_values


def mask(value: str | None) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "•" * len(value)
    return f"{value[:3]}…{value[-4:]}"


def status() -> dict[str, dict[str, Any]]:
    """返回所有前端可配置密钥的脱敏状态，不泄露明文。"""
    result: dict[str, dict[str, Any]] = {}
    with _LOCK:
        saved = dict(_VALUES)
    for key in UI_SECRET_KEYS:
        if key in saved:
            val = saved[key]
            result[key] = {"configured": True, "source": "ui", "hint": mask(val)}
        elif (env_val := _from_env(key)):
            result[key] = {"configured": True, "source": "env", "hint": mask(env_val)}
        else:
            result[key] = {"configured": False, "source": None, "hint": ""}
    return result
