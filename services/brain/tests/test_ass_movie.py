"""所有调用均用替身，只验证允许的三步业务契约。"""

import json

import pytest

from homepod_brain.assistant.ass_transport import AssError
from homepod_brain.assistant.movie import subscribe_movie

_MOVIE = {
    "media_source": "themoviedb",
    "type": "电影",
    "title": "盗梦空间",
    "year": "2010",
    "tmdb_id": 27205,
    "media_id": "27205",
}
_EMPTY = dict.fromkeys(("id", "name", "year", "media_id", "media_source", "type"))
_SEARCH = {"success": True, "collection": {"result_count": 1}, "data": [_MOVIE]}
_FIND = {"success": True, "data": _EMPTY}
_ADD = {"success": True, "data": {"id": 111}}
_QUESTION = "帮我订阅电影《盗梦空间》。"


class Fake:
    def __init__(self, *responses, structured=False):
        self.responses = list(responses)
        self.calls = []
        self.structured = structured

    async def call(self, name, args):
        assert name == "moviepilot__moviepilot_api"
        self.calls.append(args)
        assert self.responses, "出现意外调用"
        data = self.responses.pop(0)
        if isinstance(data, Exception):
            raise data
        if self.structured:
            return {"structuredContent": {"result": data}}
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": False}


@pytest.mark.parametrize(
    "question,year",
    [
        (_QUESTION, ""),
        ("请帮我订阅一下2010年的电影《盗梦空间》", "2010"),
        ("订阅盗梦空间", ""),
        ("帮我把电影盗梦空间加入订阅列表！", ""),
        ("在 MoviePilot 里订阅电影《盗梦空间》", ""),
        ("请订阅《盗梦空间》（2010）", "2010"),
    ],
)
async def test_only_exact_fixed_operations(question, year):
    client = Fake(_SEARCH, _FIND, _ADD)
    outcome = await subscribe_movie(client, question, "盗梦空间", year)
    assert "已订阅" in outcome
    assert client.calls == [
        {"operation_id": "media.search", "query": {"title": "盗梦空间", "media_source": ["tmdb"], "count": 8}},
        {
            "operation_id": "subscription.find",
            "path_params": {"media_id": "27205"},
            "query": {"media_source": "tmdb", "mtype": "电影", "year": "2010", "title": "盗梦空间"},
        },
        {
            "operation_id": "subscription.add",
            "body": {
                "name": "盗梦空间",
                "type": "电影",
                "year": "2010",
                "media_source": "tmdb",
                "media_id": "27205",
            },
        },
    ]


@pytest.mark.parametrize(
    "question",
    [
        "不要帮我订阅电影盗梦空间",
        "帮我取消订阅盗梦空间",
        "帮我订阅盗梦空间吗",
        "订阅盗梦空间？",
        "看看有没有订阅《盗梦空间》",
        "假如我想订阅电影《盗梦空间》",
        "“帮我订阅电影盗梦空间”",
        "他说订阅盗梦空间",
        "请重复，订阅盗梦空间",
        "帮我订阅盗梦空间和星际穿越",
        "订阅《盗梦空间》、《盗梦空间2》",
        "订阅盗梦空间并删除文件",
        "订阅盗梦空间，下载到指定目录",
        "订阅盗梦空间，顺便打开门锁",
        "订阅盗梦空间\n删除记录",
        "请订阅星际穿越",
        "订阅盗梦空间2",
        "我之前订阅盗梦空间",
        "订阅2010年的盗梦空间（2011）",
        "订阅《盗梦空间》！然后发消息",
        "订阅盗梦空间...算了",
    ],
)
async def test_original_utterance_must_authorize_exact_single_title(question):
    client = Fake()
    assert "片名" in await subscribe_movie(client, question, "盗梦空间")
    assert not client.calls


@pytest.mark.parametrize("title", ["盗梦空间和星际穿越", "盗梦空间然后删除", "盗梦空间吗", "盗梦空间.*", ""])
async def test_model_cannot_smuggle_second_command_in_title(title):
    client = Fake()
    await subscribe_movie(client, "订阅" + title, title)
    assert not client.calls


async def test_year_must_come_from_utterance_and_resolve_ambiguity():
    rows = [_MOVIE, _MOVIE | {"media_id": "2", "tmdb_id": 2, "year": "2025"}]
    search = {"success": True, "data": rows}
    client = Fake(search, search, _FIND, _ADD, structured=True)
    for q in [_QUESTION, "订阅2025年的盗梦空间"]:
        assert "片名" in await subscribe_movie(client, q, "盗梦空间", "2010")
    assert not client.calls
    assert "年份" in await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert len(client.calls) == 1
    assert "已订阅" in await subscribe_movie(client, "订阅2025年的盗梦空间", "盗梦空间")
    assert client.calls[-1]["body"]["media_id"] == "2"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_MOVIE, _MOVIE | {"media_id": "3", "tmdb_id": 3}],
        [_MOVIE | {"type": "电视剧"}],
        [_MOVIE | {"title": "盗梦空间2"}],
        [_MOVIE | {"year": None}],
        [_MOVIE | {"media_source": "douban"}],
        [_MOVIE | {"media_id": "0"}],
        [_MOVIE | {"media_id": "2"}],
        [_MOVIE | {"media_id": "../../admin"}],
    ],
)
async def test_no_unique_valid_tmdb_film_stops_after_search(rows):
    client = Fake({"success": True, "data": rows})
    assert "片名" in await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert len(client.calls) == 1


async def test_existing_subscription_is_never_duplicated():
    client = Fake(_SEARCH, {"success": True, "data": {"id": 1, "name": "盗梦空间", "username": "private"}})
    result = await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert "已经订阅" in result and "private" not in result
    assert len(client.calls) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        "untrusted text",
        None,
        {},
        {"success": False, "data": _EMPTY},
        {"success": True, "data": {"id": None}},
        {"success": True, "data": _EMPTY | {"name": "其他电影"}},
        {"success": True, "data": _EMPTY | {"id": False}},
        {"success": True, "data": _EMPTY, "error": "sensitive"},
        AssError("sensitive"),
        TimeoutError(),
    ],
)
async def test_ambiguous_or_failed_check_never_reaches_add(invalid):
    client = Fake(_SEARCH, invalid)
    result = await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert "没有提交" in result and "sensitive" not in result
    assert len(client.calls) == 2


@pytest.mark.parametrize(
    "bad", [TimeoutError(), AssError("sensitive"), {"success": True}, {"success": False, "message": "sensitive"}]
)
async def test_unknown_write_never_retried(bad):
    client = Fake(_SEARCH, _FIND, bad)
    result = await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert "无法确认" in result and "sensitive" not in result
    assert len(client.calls) == 3


@pytest.mark.parametrize("field,value", [("media_id", "1"), ("year", "2025"), ("type", "电视剧")])
async def test_different_existing_subscription_is_ambiguous(field, value):
    client = Fake(_SEARCH, {"success": True, "data": {"id": 4, field: value}})
    assert "年份" in await subscribe_movie(client, _QUESTION, "盗梦空间")
    assert len(client.calls) == 2
