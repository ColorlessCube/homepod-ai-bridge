"""共用的 HTTP 小工具：前半部分给调用外部服务的模块用，后半部分给本服务的接口用。"""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from .config import secret


def fill(template: Any, values: dict[str, str]) -> Any:
    """把模板里的 {名字} 换成对应的值；不认识的花括号原样保留。"""
    if isinstance(template, dict):
        return {key: fill(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [fill(item, values) for item in template]
    if isinstance(template, str):
        # 只扫描一遍，用户的话里带花括号时不会被再次替换
        parts, rest = [], template
        while "{" in rest:
            before, _, after = rest.partition("{")
            name, closed, tail = after.partition("}")
            if closed and name in values:
                parts += [before, values[name]]
                rest = tail
            else:
                parts.append(before + "{")
                rest = after
        return "".join([*parts, rest])
    return template


def dig(data: Any, path: str) -> Any:
    """按 choices.0.message.content 这样的路径取值，取不到返回 None。"""
    for key in path.split(".") if path else []:
        if isinstance(data, list) and key.isdigit() and int(key) < len(data):
            data = data[int(key)]
        elif isinstance(data, dict):
            data = data.get(key)
        else:
            return None
    return data


def auth_headers(token_env: str | None, header: str = "Authorization", scheme: str = "Bearer") -> dict[str, str]:
    token = secret(token_env)
    return {header: f"{scheme} {token}".strip()} if token else {}


class BadRequest(Exception):
    """请求不符合约定。"""


async def read_json(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BadRequest("请求内容不是合法的 JSON") from exc
    if not isinstance(body, dict):
        raise BadRequest("请求内容的最外层要是键值对")
    return body


def dump_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def json_reply(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=dump_json)


def json_error(status: int, code: str, message: str) -> web.Response:
    return json_reply({"error": {"code": code, "message": message}}, status)
