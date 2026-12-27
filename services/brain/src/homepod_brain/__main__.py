"""命令行：serve 启动服务，simulate 演练一次请求，healthcheck 供容器检查健康。"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.request

from . import logs, simulate
from .config import ConfigError
from .settings import Settings


def main() -> int:
    parser = argparse.ArgumentParser(prog="homepod-brain", description="HomePod 语音业务服务")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="启动服务")
    serve.add_argument("--config", default=os.environ.get("BRAIN_CONFIG"), help="配置文件")
    simulate.add_arguments(commands.add_parser("simulate", help="演练一次请求"))
    healthcheck = commands.add_parser("healthcheck", help="检查服务是否健康")
    healthcheck.add_argument("--url", default="http://127.0.0.1:8790/healthz")
    args = parser.parse_args()
    if args.command == "simulate":
        return simulate.run(args)
    if args.command == "healthcheck":
        with urllib.request.urlopen(args.url, timeout=3) as response:
            return 0 if response.status == 200 else 1
    return _serve(args.config)


def _serve(path: str | None) -> int:
    from aiohttp import web

    from .server import create_app

    try:
        settings = Settings(path)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    config = settings.config
    logs.setup(config.logging.level)
    web.run_app(create_app(settings), host=config.server.host, port=config.server.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
