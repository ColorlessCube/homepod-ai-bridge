from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WEB_DIR = str(Path(__file__).resolve().parents[2] / "web")


def _env_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(value: str) -> tuple[str, ...]:
    return tuple(item.strip().upper() for item in value.split(",") if item.strip())


def _env_int(name: str, default: int, env: dict[str, str]) -> int:
    raw = env.get(name, "")
    if raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    proxy_port: int = 8080
    direct_tls_port: int = 8443
    mgmt_port: int = 8089
    listen_host: str = "0.0.0.0"
    mgmt_host: str = "0.0.0.0"
    policy_file: str = "/config/policy.json"
    web_dir: str = DEFAULT_WEB_DIR
    confdir: str = "/data/mitmproxy"
    capture_dir: str = "/data/captures"
    bridge_state_file: str = ""
    homekit_templates_file: str = ""
    capture_raw: bool = False
    mgmt_token: str = ""
    proxy_user: str = ""
    proxy_pass: str = ""
    flow_file: str = ""
    max_sessions: int = 50
    max_events_per_session: int = 4000
    max_event_bytes_per_session: int = 4 * 1024 * 1024
    brain_mode: str = "off"
    brain_url: str = ""
    brain_token: str = ""
    brain_devices: tuple[str, ...] = ()
    brain_allow_all: bool = False
    brain_hold_ms: int = 8000
    brain_test_hold_ms: int = 2000
    brain_transport: str = "stream"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        user = env.get("PROXY_USER", "")
        password = env.get("PROXY_PASS", "")
        if bool(user) != bool(password):
            raise ValueError("PROXY_USER and PROXY_PASS must be set together")
        return cls(
            proxy_port=_env_int("PROXY_PORT", 8080, env),
            direct_tls_port=_env_int("DIRECT_TLS_PORT", 8443, env),
            mgmt_port=_env_int("MGMT_PORT", 8089, env),
            listen_host=env.get("LISTEN_HOST", "0.0.0.0") or "0.0.0.0",
            mgmt_host=env.get("MGMT_HOST", "0.0.0.0") or "0.0.0.0",
            policy_file=env.get("POLICY_FILE", "/config/policy.json") or "/config/policy.json",
            web_dir=env.get("WEB_DIR", DEFAULT_WEB_DIR) or DEFAULT_WEB_DIR,
            confdir=env.get("MITM_CONFDIR", "/data/mitmproxy") or "/data/mitmproxy",
            capture_dir=env.get("CAPTURE_DIR", "/data/captures") or "/data/captures",
            bridge_state_file=env.get("BRIDGE_STATE_FILE", "").strip(),
            homekit_templates_file=env.get("HOMEKIT_TEMPLATES_FILE", "").strip(),
            capture_raw=_env_bool(env.get("CAPTURE_RAW"), False),
            mgmt_token=env.get("MGMT_TOKEN", ""),
            proxy_user=user,
            proxy_pass=password,
            flow_file=env.get("FLOW_FILE", ""),
            max_sessions=_env_int("MAX_SESSIONS", 50, env),
            max_events_per_session=_env_int("MAX_EVENTS_PER_SESSION", 4000, env),
            max_event_bytes_per_session=_env_int(
                "MAX_EVENT_BYTES_PER_SESSION", 4 * 1024 * 1024, env
            ),
            brain_mode=(env.get("BRAIN_MODE", "") or "off").strip().lower(),
            brain_url=env.get("BRAIN_URL", "").strip(),
            brain_token=env.get("BRAIN_TOKEN", "").strip(),
            brain_devices=_env_list(env.get("BRAIN_DEVICES", "")),
            brain_allow_all=_env_bool(env.get("BRAIN_ALLOW_ALL"), False),
            brain_hold_ms=_env_int("BRAIN_HOLD_MS", 8000, env),
            brain_test_hold_ms=_env_int("BRAIN_TEST_HOLD_MS", 2000, env),
            brain_transport=(env.get("BRAIN_TRANSPORT", "") or "stream").strip().lower(),
        )
