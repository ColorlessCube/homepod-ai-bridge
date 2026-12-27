#!/usr/bin/env python3
"""All-in-one container supervisor for HomePod AI Bridge.

Starts voicekey (Doubao Cloud + WeChat Offline ASR), HomePod-Brain (unified Web UI +
voice pipeline), and HomePod-Proxy (HTTP proxy + SNI direct TLS + ACE bridge) inside
a single container sharing one /data volume.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DATA_ROOT = Path(os.environ.get("HOMEPOD_DATA_ROOT", "/data"))
DEFAULTS_DIR = Path("/app/defaults")


def _ensure_file(dst: Path, default_src: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists() and default_src.is_file():
        shutil.copy2(default_src, dst)


def _resolve_admin_token(brain_dir: Path) -> str:
    given = (os.environ.get("ADMIN_TOKEN") or os.environ.get("BRAIN_ADMIN_TOKEN") or "").strip()
    if given:
        return given
    token_file = brain_dir / ".admin_token"
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    generated = secrets.token_urlsafe(18)
    brain_dir.mkdir(parents=True, exist_ok=True)
    token_file.write_text(generated + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    print(
        f"[homepod-ai] 未设置 ADMIN_TOKEN，已自动生成一次性控制台令牌（保存在 {token_file}）：{generated}",
        flush=True,
    )
    return generated


def _wait_http(url: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5):
                return
        except Exception:
            time.sleep(0.25)


def main() -> int:
    cfg_dir = DATA_ROOT / "config"
    proxy_dir = DATA_ROOT / "proxy"
    brain_dir = DATA_ROOT / "brain"
    voicekey_dir = DATA_ROOT / "voicekey"
    for directory in (cfg_dir, proxy_dir / "mitmproxy", proxy_dir / "captures", brain_dir, voicekey_dir):
        directory.mkdir(parents=True, exist_ok=True)

    policy_file = Path(os.environ.get("POLICY_FILE") or str(cfg_dir / "policy.json"))
    brain_config = Path(os.environ.get("BRAIN_CONFIG") or str(cfg_dir / "brain.yaml"))
    _ensure_file(policy_file, DEFAULTS_DIR / "policy.json")
    _ensure_file(brain_config, DEFAULTS_DIR / "brain.yaml")

    admin_token = _resolve_admin_token(brain_dir)
    internal_bridge_token = os.environ.get("INTERNAL_BRIDGE_TOKEN", "").strip() or secrets.token_hex(24)
    proxy_mgmt_token = os.environ.get("PROXY_MGMT_TOKEN", "").strip() or secrets.token_hex(24)

    base_env = dict(os.environ)
    # BRAIN_PORT is for host port mapping in docker-compose.yml; inside container always use BRAIN_LISTEN_PORT (default 8790).
    brain_port = base_env.get("BRAIN_LISTEN_PORT") or "8790"
    proxy_mgmt_port = base_env.get("MGMT_PORT") or "8089"
    proxy_http_port = base_env.get("PROXY_PORT") or "8080"
    proxy_tls_port = base_env.get("DIRECT_TLS_PORT") or "8443"

    # 1. ASR Voicekey (Doubao Cloud + WeChat Offline)
    voicekey_env = {
        **base_env,
        "VOICEKEY_DATA_DIR": str(voicekey_dir),
        "VOICEKEY_BIND": "127.0.0.1:8000",
    }

    # 2. HomePod-Brain (unified Web UI + API)
    brain_env = {
        **base_env,
        "PATH": f"/opt/brain-venv/bin:{base_env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
        "PYTHONUNBUFFERED": "1",
        "BRAIN_CONFIG": str(brain_config),
        "BRAIN_DATA_DIR": str(brain_dir),
        "BRAIN_LISTEN_PORT": brain_port,
        "BRAIN_API_TOKEN": internal_bridge_token,
        "BRAIN_ADMIN_TOKEN": admin_token,
        "PROXY_MGMT_URL": f"http://127.0.0.1:{proxy_mgmt_port}",
        "PROXY_MGMT_TOKEN": proxy_mgmt_token,
        "VOICEKEY_URL": "http://127.0.0.1:8000/v1/audio/transcriptions",
    }

    # 3. HomePod-Proxy (HTTP proxy + SNI direct TLS + ACE bridge)
    proxy_env = {
        **base_env,
        "PATH": f"/opt/proxy-venv/bin:{base_env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": "/app/proxy/src",
        "WEB_DIR": "/app/proxy/web",
        "POLICY_FILE": str(policy_file),
        "MITM_CONFDIR": str(proxy_dir / "mitmproxy"),
        "CAPTURE_DIR": str(proxy_dir / "captures"),
        "BRIDGE_STATE_FILE": str(proxy_dir / "bridge.json"),
        "HOMEKIT_TEMPLATES_FILE": str(proxy_dir / "homekit_templates.json"),
        "PROXY_PORT": proxy_http_port,
        "DIRECT_TLS_PORT": proxy_tls_port,
        "MGMT_PORT": proxy_mgmt_port,
        "LISTEN_HOST": base_env.get("LISTEN_HOST") or "0.0.0.0",
        "MGMT_HOST": base_env.get("MGMT_HOST") or "0.0.0.0",
        "MGMT_TOKEN": proxy_mgmt_token,
        "BRAIN_MODE": base_env.get("BRAIN_MODE") or "on",
        "BRAIN_TRANSPORT": base_env.get("BRAIN_TRANSPORT") or "stream",
        "BRAIN_ALLOW_ALL": base_env.get("BRAIN_ALLOW_ALL") or "true",
        "BRAIN_URL": f"http://127.0.0.1:{brain_port}",
        "BRAIN_TOKEN": internal_bridge_token,
    }

    procs: list[tuple[str, subprocess.Popen[bytes]]] = []
    stopping = False

    def shutdown(*_args: object) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        print("[homepod-ai] stopping services...", flush=True)
        for _name, proc in reversed(procs):
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 8.0
        for _name, proc in reversed(procs):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    print("[homepod-ai] starting asr-voicekey (127.0.0.1:8000)...", flush=True)
    procs.append(("voicekey", subprocess.Popen(["/usr/local/bin/asr-voicekey"], env=voicekey_env)))
    _wait_http("http://127.0.0.1:8000/healthz", timeout_s=8.0)

    print(f"[homepod-ai] starting homepod-brain (0.0.0.0:{brain_port})...", flush=True)
    procs.append(("brain", subprocess.Popen(["/opt/brain-venv/bin/homepod-brain", "serve"], env=brain_env)))
    _wait_http(f"http://127.0.0.1:{brain_port}/healthz", timeout_s=15.0)

    print(
        f"[homepod-ai] starting homepod-proxy (http:{proxy_http_port}, direct-tls:{proxy_tls_port}, mgmt:{proxy_mgmt_port})...",
        flush=True,
    )
    procs.append(("proxy", subprocess.Popen(["/opt/proxy-venv/bin/python", "-m", "homepod_proxy"], env=proxy_env)))

    try:
        while not stopping:
            for name, proc in procs:
                code = proc.poll()
                if code is not None:
                    print(f"[homepod-ai] service '{name}' exited with code {code}", flush=True)
                    shutdown()
                    return code if code != 0 else 1
            time.sleep(0.5)
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
