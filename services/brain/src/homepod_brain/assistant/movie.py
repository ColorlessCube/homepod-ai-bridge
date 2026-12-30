"""只接受明确的单片订阅口令。模型不能指定操作、地址、媒体 ID 或订阅选项。"""

import json
import re
import unicodedata

from .ass_transport import AssClient, AssError

_TOOL = "moviepilot__moviepilot_api"
_CLARIFY = "请明确说出要订阅的一部电影的片名和上映年份。"
_YEAR = r"(?:18[89]|19[0-9]|20[0-9])[0-9]"
_PREFIX = r"(?:请|麻烦)?(?:帮我|帮忙|给我|替我|为我|我要|我想要|我想)?(?:用 *moviepilot *|在 *moviepilot *[里中]? *)?"
_UNSAFE = re.compile(
    r"订阅|取消|不要|别给|别帮|假如|如果|是否|查询|查一下|为什么|怎么|能否|删除|移除|清空|下载|"
    r"修改|覆盖|洗版|转发|发送|密码|密钥|令牌|执行|脚本|然后|同时|顺便|并且|还有|以及|或者|"
    r"和|与|全部|所有|系列|多部|两部|吗$|呢$|\b(?:token|secret|password|bearer)\b"
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _intent(question: str, title: str, year: str) -> tuple[str, str] | None:
    if not all(isinstance(v, str) and v.isprintable() for v in (question, title, year)):
        return None
    if len(question) > 180 or not 1 <= len(title) <= 80:
        return None
    phrase, name, year = _norm(question), _norm(title), _norm(year)
    if not re.fullmatch(r"[^\W_](?:[^\W_]|[ ·:'\-])*", name) or _UNSAFE.search(name):
        return None
    # 把片名作为字面量匹配整句话，拒绝引语、否定、条件、附加操作及模型擅自补的年份。
    literal = re.escape(name)
    film = (
        rf"(?:电影 *)?(?:(?P<before>{_YEAR}) *(?:年版|年的?|版) *(?:电影 *)?)?"
        rf"(?:《 *{literal} *》|{literal})"
        rf"(?: *,? *(?:\( *(?P<paren>{_YEAR})年? *\)|(?P<after>{_YEAR})(?:年版|年|版)))?"
    )
    for command in (
        rf"订阅(?:一下)? *{film}",
        rf"把 *{film} *(?:加入(?:我的)?订阅(?:列表)?|订阅(?:一下)?)",
    ):
        match = re.fullmatch(_PREFIX + command + r"(?:吧)?[。.!]?", phrase)
        if match:
            years = [v for v in match.groups() if v]
            if len(years) > 1 or (year and years != [year]):
                return None
            return title.strip(), years[0] if years else ""
    return None


def _identifier(value: object) -> bool:
    return type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,17}", str(value)) is not None


async def _call(client: AssClient, operation: str, **params) -> dict:
    reply = await client.call(_TOOL, {"operation_id": operation, **params})
    if not isinstance(reply, dict) or reply.get("isError", False) is not False:
        raise AssError()
    meta = reply.get("_meta") or {}
    if not isinstance(meta, dict) or meta.get("ass.gateway/invocation", {}).get("status", "succeeded") != "succeeded":
        raise AssError()
    value = reply.get("structuredContent")
    if value is None:
        blocks = reply.get("content")
        if not isinstance(blocks, list) or len(blocks) != 1 or blocks[0].get("type") != "text":
            raise AssError()
        value = json.loads(blocks[0]["text"])
    if isinstance(value, dict) and set(value) == {"result"}:
        value = value["result"]
    if not isinstance(value, dict) or value.get("success") is not True or value.get("error"):
        raise AssError()
    return value


def _match(response: dict, title: str, year: str) -> dict | None:
    rows = response.get("data")
    if not isinstance(rows, list) or len(rows) > 8:
        raise AssError()
    if response.get("collection", {}).get("result_count", len(rows)) != len(rows):
        raise AssError()
    matches = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            raise AssError()
        if row.get("type") != "电影" or _norm(row["title"]) != _norm(title):
            continue
        if (
            not row["title"].isprintable()
            or len(row["title"]) > 80
            or row.get("media_source") not in ("tmdb", "themoviedb")
            or not _identifier(row.get("media_id"))
            or str(row.get("tmdb_id", row["media_id"])) != str(row["media_id"])
            or not re.fullmatch(_YEAR, str(row.get("year")))
        ):
            return None
        if not year or year == str(row["year"]):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


async def subscribe_movie(client: AssClient, question: str, title: str, year: str = "") -> str:
    """按原话和唯一 TMDB 电影核对订阅。写入只尝试一次，结果不明时不推断成功。"""
    intent = _intent(question, title, year)
    if not intent:
        return _CLARIFY
    title, year = intent
    writing = False
    try:
        result = await _call(client, "media.search", query={"title": title, "media_source": ["tmdb"], "count": 8})
        movie = _match(result, title, year)
        if not movie:
            return _CLARIFY
        name, year, media_id = movie["title"], str(movie["year"]), str(movie["media_id"])
        found = await _call(
            client,
            "subscription.find",
            path_params={"media_id": media_id},
            query={"media_source": "tmdb", "mtype": "电影", "year": year, "title": name},
        )
        current = found["data"]
        if _identifier(current["id"]):
            # 上游可能退回同名搜索，不能把另一年份或另一媒体的记录当成本片。
            if (
                current.get("type", "电影") != "电影"
                or str(current.get("year", year)) != year
                or str(current.get("media_id", media_id)) != media_id
            ):
                return _CLARIFY
            return "这部电影已经订阅了。"
        # 未订阅时 MoviePilot 返回一个空的订阅对象，不能把错误、缺字段或半条记录当成未订阅。
        if any(current[key] is not None for key in ("id", "name", "media_id", "type", "year", "media_source")):
            raise AssError()
        writing = True
        added = await _call(
            client,
            "subscription.add",
            body={"name": name, "type": "电影", "year": year, "media_source": "tmdb", "media_id": media_id},
        )
        if not _identifier(added["data"]["id"]):
            raise AssError()
        return f"已订阅{year}年的电影《{name}》。"
    except (AssError, TimeoutError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        if writing:
            return "暂时无法确认订阅结果，请先在 MoviePilot 里核对，避免重复提交。"
        return "暂时无法核实影片或订阅状态，没有提交订阅。"
