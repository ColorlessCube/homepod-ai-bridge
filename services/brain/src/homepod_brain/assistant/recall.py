"""只在用户明确查询自己的记录时选取检索词。无把握时仍由 Pi 选择工具。"""

from __future__ import annotations

import re
import unicodedata

_LOOKUP = re.compile(r"共享记忆|点点的?(?:记忆|笔记|记录)")
_SKIP = re.compile(
    r"不要|别查|不用|无需|不查|取消|删除|清空|写入|保存|记住|记一下|记到|记下来|添加|新增|修改|编辑|覆盖|更新|发给|转发|发送|"
    r"开门|打开|关闭|订阅|执行|下单购买|设置提醒|播放|隐私|账号|账户|密码|令牌|密钥|验证码|授权码|[=:：@/\\]|如何|怎么用|什么是|什么意思"
)
_DATE = re.compile(r"(?<!\d)(?:\d{4}-)?\d{2}-\d{2}(?!\d)")
_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9._+-]{1,35}")
_SUBJECT = re.compile(
    r"(?:关于|我的|我们的|我上次|我之前|我)?(?:已经|刚刚|刚|曾经)?"
    r"(?:预订|买|订|购买|下单|选|订购|锁单|养|定|预定|收藏|申请)(?:好|过|了|的)*"
    r"(?P<name>[\u3400-\u9fff]{2,14}?)(?=是|哪|什么|的|交了|多少|何时|[，。！？, !?]|$)"
    r"|(?:关于|我的|我们的)(?P<subject>[\u3400-\u9fff]{2,14}?)(?=是|哪|如何|什么|的|有没|有没有|[，。！？, !?]|$)"
)
_GENERIC = {"汽车", "车子", "笔记", "记录", "共享记忆", "记忆", "信息", "事情", "东西", "日期", "时间", "型号"}


def subject(text: str) -> str | None:
    """输入已规整日期和中英文边界。只提取单一专名，不把整段原话送给记忆库。"""
    if not _LOOKUP.search(text) or len(text) > 180 or _SKIP.search(text):
        return None
    text = re.sub(r"(?i)\bhome\s+pod\b", "HomePod", text)
    names = [n for n in _NAME.findall(text) if n.casefold() not in {"siri", "hey", "hi", "ok", "app"}]
    if names:
        return max(names, key=lambda n: (any(c.isdigit() for c in n), len(n)))
    if match := _SUBJECT.search(text):
        name = match["name"] or match["subject"]
        shorter = re.sub(r"(?:汽车|轿车|手机|电脑|耳机|订单)$", "", name)
        if len(shorter) >= 2:
            name = shorter
        if name not in _GENERIC and "记忆" not in name:
            return name
    return None


def canonical(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())


def focused(text: str, query: str) -> str:
    """优先给出命中行，避免附带无关的日记段落。"""
    key = canonical(query)
    lines = [line.strip() for line in text.splitlines() if key in canonical(line)]
    return "\n".join(lines[:4])


def rank(rows: list[dict], question: str, query: str) -> list[dict]:
    """优先显示用户说的日期与关键词同时匹配的笔记，不把更新时间当事件日期。"""
    date = _DATE.search(question)
    key = canonical(query)

    def score(row: dict) -> tuple[bool, bool]:
        title = str(row.get("title") or "")
        body = canonical(str(row.get("content") or "") + " " + str(row.get("matched_chunk") or ""))
        return (bool(date and date[0] in title), key in body or key in canonical(title))

    return sorted(rows, key=score, reverse=True)
