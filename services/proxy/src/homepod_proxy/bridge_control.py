"""Runtime switch for the voice-service bridge: mode, transport, device allow-list,
auto-discovered HomePod devices, and wait limits.

Starts from environment settings and optionally overlays persisted UI changes from
BRIDGE_STATE_FILE so restarts retain frontend configuration.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .config import Settings

logger = logging.getLogger(__name__)

MODES = ("off", "hold", "on")
# stream: GET /v1/stream WebSocket, speech sent as it arrives; utterance: one POST /v1/process.
TRANSPORTS = ("stream", "utterance")
TIMING_FIELDS = ("hold_ms", "test_hold_ms")
MAX_HOLD_MS = 30000
MAX_DISCOVERED = 64


def mask_id(value: str) -> str:
    """Log-safe device label: first four characters plus a short hash."""
    if not value:
        return "-"
    digest = hashlib.sha256(value.upper().encode("utf-8")).hexdigest()[:6]
    return f"{value[:4]}…{digest}"


@dataclass(frozen=True)
class BridgeConfig:
    mode: str = "off"
    devices: frozenset[str] = frozenset()
    allow_all: bool = False
    hold_ms: int = 8000
    test_hold_ms: int = 2000
    brain_configured: bool = False
    transport: str = "stream"

    def device_matches(self, speech_id: Any, assistant_id: Any) -> bool:
        candidates = [
            value.strip().upper()
            for value in (speech_id, assistant_id)
            if isinstance(value, str) and value.strip()
        ]
        if not candidates:
            return False
        if self.allow_all:
            return True
        allowed = {item.upper() for item in self.devices}
        return any(item in allowed for item in candidates)

    @property
    def effective_mode(self) -> str:
        if self.mode == "on" and not self.brain_configured:
            return "off"
        return self.mode


class BridgeControl:
    def __init__(self, config: BridgeConfig, state_file: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._config = config
        self._state_file = Path(state_file) if state_file else None
        self._listeners: list[Callable[[BridgeConfig], None]] = []
        self._discovered: dict[str, dict[str, Any]] = {}
        self._labels: dict[str, str] = {}
        self._load_state()

    @classmethod
    def from_settings(cls, settings: Settings) -> "BridgeControl":
        mode = settings.brain_mode if settings.brain_mode in MODES else "off"
        transport = settings.brain_transport if settings.brain_transport in TRANSPORTS else "stream"
        return cls(
            BridgeConfig(
                mode=mode,
                devices=frozenset(settings.brain_devices),
                allow_all=settings.brain_allow_all,
                hold_ms=_clamp_ms(settings.brain_hold_ms),
                test_hold_ms=_clamp_ms(settings.brain_test_hold_ms),
                brain_configured=bool(settings.brain_url and settings.brain_token),
                transport=transport,
            ),
            state_file=settings.bridge_state_file or None,
        )

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("failed to read bridge state file %s: %s", self._state_file, exc)
            return
        if not isinstance(raw, dict):
            return
        cfg = self._config
        if raw.get("mode") in MODES:
            cfg = replace(cfg, mode=raw["mode"])
        if raw.get("transport") in TRANSPORTS:
            cfg = replace(cfg, transport=raw["transport"])
        if isinstance(raw.get("allow_all"), bool):
            cfg = replace(cfg, allow_all=raw["allow_all"])
        if isinstance(raw.get("devices"), list):
            items = [item.strip().upper() for item in raw["devices"] if isinstance(item, str) and item.strip()]
            cfg = replace(cfg, devices=frozenset(items))
        for key in TIMING_FIELDS:
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= MAX_HOLD_MS:
                cfg = replace(cfg, **{key: val})
        if isinstance(raw.get("labels"), dict):
            self._labels = {
                str(k).strip().upper(): str(v).strip()[:64]
                for k, v in raw["labels"].items()
                if str(k).strip() and str(v).strip()
            }
        if isinstance(raw.get("discovered"), dict):
            for k, entry in raw["discovered"].items():
                if isinstance(k, str) and isinstance(entry, dict):
                    self._discovered[k.upper()] = dict(entry)
        self._config = cfg

    def _save_state_locked(self) -> None:
        if self._state_file is None:
            return
        payload = {
            "mode": self._config.mode,
            "transport": self._config.transport,
            "allow_all": self._config.allow_all,
            "devices": sorted(self._config.devices),
            "hold_ms": self._config.hold_ms,
            "test_hold_ms": self._config.test_hold_ms,
            "labels": self._labels,
            "discovered": self._discovered,
        }
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._state_file.parent, prefix=".bridge.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self._state_file)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            logger.warning("failed to save bridge state file %s: %s", self._state_file, exc)

    def config(self) -> BridgeConfig:
        with self._lock:
            return self._config

    def add_listener(self, listener: Callable[[BridgeConfig], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def record_device(
        self,
        speech_id: Any,
        assistant_id: Any,
        *,
        client: str = "",
        host: str = "",
        language: str = "",
    ) -> None:
        primary = ""
        for val in (speech_id, assistant_id):
            if isinstance(val, str) and val.strip():
                primary = val.strip().upper()
                break
        if not primary:
            return
        now = round(time.time(), 3)
        with self._lock:
            existing = self._discovered.get(primary, {})
            self._discovered[primary] = {
                "id": primary,
                "speech_id": speech_id.strip().upper() if isinstance(speech_id, str) and speech_id.strip() else existing.get("speech_id", ""),
                "assistant_id": assistant_id.strip().upper() if isinstance(assistant_id, str) and assistant_id.strip() else existing.get("assistant_id", ""),
                "client": client or existing.get("client", ""),
                "host": host or existing.get("host", ""),
                "language": language or existing.get("language", ""),
                "last_seen": now,
            }
            if len(self._discovered) > MAX_DISCOVERED:
                oldest = min(self._discovered, key=lambda k: self._discovered[k].get("last_seen", 0))
                self._discovered.pop(oldest, None)
            self._save_state_locked()

    def set_device_label(self, device_id: str, label: str) -> None:
        key = device_id.strip().upper()
        if not key:
            raise ValueError("device_id must not be empty")
        clean = label.strip()[:64]
        with self._lock:
            if clean:
                self._labels[key] = clean
            else:
                self._labels.pop(key, None)
            self._save_state_locked()

    def update(self, changes: Any) -> BridgeConfig:
        if not isinstance(changes, dict):
            raise ValueError("body must be a JSON object")
        allowed_keys = {
            "mode",
            "transport",
            "devices",
            "allow_all",
            "add_device",
            "remove_device",
            *TIMING_FIELDS,
        }
        unknown = set(changes) - allowed_keys
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
        with self._lock:
            config = self._config
            if "mode" in changes:
                if changes["mode"] not in MODES:
                    raise ValueError(f"mode must be one of {', '.join(MODES)}")
                config = replace(config, mode=changes["mode"])
            if "transport" in changes:
                if changes["transport"] not in TRANSPORTS:
                    raise ValueError(f"transport must be one of {', '.join(TRANSPORTS)}")
                config = replace(config, transport=changes["transport"])
            if "allow_all" in changes:
                if not isinstance(changes["allow_all"], bool):
                    raise ValueError("allow_all must be a boolean")
                config = replace(config, allow_all=changes["allow_all"])
            if "devices" in changes:
                devices = changes["devices"]
                if not isinstance(devices, list) or not all(
                    isinstance(item, str) and item.strip() for item in devices
                ):
                    raise ValueError("devices must be a list of non-empty strings")
                config = replace(
                    config, devices=frozenset(item.strip().upper() for item in devices)
                )
            if "add_device" in changes:
                item = changes["add_device"]
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("add_device must be a non-empty string")
                config = replace(config, devices=config.devices | {item.strip().upper()})
            if "remove_device" in changes:
                item = changes["remove_device"]
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("remove_device must be a non-empty string")
                config = replace(config, devices=config.devices - {item.strip().upper()})
            for key in TIMING_FIELDS:
                if key in changes:
                    value = changes[key]
                    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_HOLD_MS:
                        raise ValueError(f"{key} must be an integer between 0 and {MAX_HOLD_MS}")
                    config = replace(config, **{key: value})
            self._config = config
            self._save_state_locked()
            listeners = list(self._listeners)
        for listener in listeners:
            listener(config)
        return config

    def devices_view(self) -> dict[str, Any]:
        with self._lock:
            config = self._config
            all_ids = set(self._discovered) | set(config.devices)
            items = []
            for dev_id in sorted(all_ids, key=lambda k: -(self._discovered.get(k, {}).get("last_seen", 0))):
                info = self._discovered.get(dev_id, {})
                items.append(
                    {
                        "id": dev_id,
                        "masked": mask_id(dev_id),
                        "label": self._labels.get(dev_id, ""),
                        "client": info.get("client", ""),
                        "host": info.get("host", ""),
                        "language": info.get("language", ""),
                        "last_seen": info.get("last_seen"),
                        "in_allowlist": dev_id in config.devices,
                        "bridged": config.allow_all or dev_id in config.devices,
                    }
                )
            return {
                "allow_all": config.allow_all,
                "mode": config.mode,
                "effective_mode": config.effective_mode,
                "devices": items,
            }

    def public(self) -> dict[str, Any]:
        with self._lock:
            config = self._config
            discovered_count = len(self._discovered)
        return {
            "mode": config.mode,
            "effective_mode": config.effective_mode,
            "devices": sorted(mask_id(item) for item in config.devices),
            "allow_all": config.allow_all,
            "hold_ms": config.hold_ms,
            "test_hold_ms": config.test_hold_ms,
            "brain_configured": config.brain_configured,
            "transport": config.transport,
            "discovered_count": discovered_count,
        }


def _clamp_ms(value: int) -> int:
    return max(0, min(int(value), MAX_HOLD_MS))
