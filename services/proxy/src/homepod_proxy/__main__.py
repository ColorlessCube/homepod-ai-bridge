from __future__ import annotations

import os
import sys
from pathlib import Path

from .config import Settings
from .policy import PolicyStore


def main() -> None:
    settings = Settings.from_env()
    policy = PolicyStore(settings.policy_file)
    policy.load()
    os.makedirs(settings.confdir, exist_ok=True)
    if settings.capture_raw:
        os.makedirs(settings.capture_dir, exist_ok=True)

    addon_path = Path(__file__).with_name("mitm_addon.py")
    executable = Path(sys.executable).with_name("mitmdump")
    mitmdump = str(executable) if executable.exists() else "mitmdump"

    modes_args: list[str] = []
    if settings.proxy_port > 0:
        modes_args += ["--mode", f"regular@{settings.proxy_port}"]
    if settings.direct_tls_port > 0:
        # SNI-aware direct TLS listener for LAN router MAC-based traffic routing.
        # SelectiveBoringfail dynamically routes each connection by ClientHello SNI.
        modes_args += ["--mode", f"reverse:https://guzzoni.apple.com:443@{settings.direct_tls_port}"]
    if not modes_args:
        raise SystemExit("At least one of PROXY_PORT or DIRECT_TLS_PORT must be > 0")

    args = [
        mitmdump,
        *modes_args,
        "--listen-host",
        settings.listen_host,
        # Lazy server connection lets tls_clienthello inspect SNI and route/block before connecting.
        # Intercepted boringfail hosts still fetch upstream cert chains via establish_server_tls_first.
        "--set",
        "connection_strategy=lazy",
        "--set",
        f"confdir={settings.confdir}",
        "--set",
        "flow_detail=1",
        "--set",
        "stream_large_bodies=1m",
        "--set",
        "termlog_verbosity=info",
        "-s",
        str(addon_path),
    ]
    if settings.proxy_user:
        args += ["--set", f"proxyauth={settings.proxy_user}:{settings.proxy_pass}"]
    if settings.flow_file:
        args += ["-w", settings.flow_file]

    os.execvp(mitmdump, args)


if __name__ == "__main__":
    main()
