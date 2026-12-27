"""文字处理：供匹配用的规整和分句，供朗读用的清理。"""

from __future__ import annotations

import re
import unicodedata

_CLAUSE_END = re.compile(r"[,.;!?。\n]+(?!\d)")
_PUNCTUATION = re.compile(r"[^\w\s:%]|_")
_LETTER = re.compile(r"[^\W_]|[:%]")  # 规整后会留下的字
_LOOSE_SPACE = re.compile(r"(?<![a-z0-9])\s+|\s+(?![a-z0-9])")
_TOKEN = re.compile(r"[a-z0-9]+|\S")
_REGEX_SYMBOL = re.compile(r"[\\^$*+?.()\[\]{}|]")

# HomePod 的录音总是从唤醒词开始。豆包写成“Siri，”，微信离线写成“siri”“sir瑞”“sir”（2026-12-23 书房录音）
# “次日”“新日”“新瑞”“昔瑞”“system”“的”来自 2026-12-24 凌晨微信离线识别的日常记录。
_WAKE_WORD = re.compile(
    r"^\W*(?:(?:嘿|嗨|hey|hi)\W*)?(?:(?:sir(?:i|瑞)?|system)(?![a-z])|次日|新日|新瑞|昔瑞|的)\W*(?=\w)",
    re.IGNORECASE,
)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_LIST_MARK = re.compile(r"^\s*(?:[-*+>]|#{1,6}|\d+\.)\s+", re.M)
_SENTENCE_END = re.compile(r"[。！？!?；;\n]|\.(?=\s|$)")
_SPOKEN_END = re.compile(r"[。！？!?；;…\n]+|\.(?=\s)")  # 句点后面要有空格才算，“3.5”还没说完
_SOFT_BREAK = re.compile(r"[，、：]|[,:](?=\D)")  # “98,000”“10:30”里的不算；后面还没来字时先不切
_LONG_SENTENCE = 40  # 超过这么多字还没到句末，就在逗号处先念
_FIRST_CLAUSE = 4  # 第一句到了逗号、够这么多字就先念，第一个字能早出来零点几秒


def normalize(text: str) -> str:
    """统一全半角和大小写，去掉标点，只在英文单词之间保留空格。"""
    text = unicodedata.normalize("NFKC", text).lower().replace("'", "").replace("’", "")
    text = re.sub(r"\s+", " ", _PUNCTUATION.sub(" ", text)).strip()
    return _LOOSE_SPACE.sub("", text)


def without_wake_word(text: str) -> str:
    return _WAKE_WORD.sub("", text)


def clauses(text: str) -> list[str]:
    """按标点分句并规整。顿号连接的是并列的东西，不分开。"""
    parts = _CLAUSE_END.split(unicodedata.normalize("NFKC", text))
    return [clause for part in parts if (clause := normalize(part))]


def origins(text: str, pieces: list[str]) -> list[list[int | None]]:
    """规整后的几段文字里，每个字是原话的第几个字；空格和找不到出处的是 None。pieces 要按原话的顺序。"""
    kept = [at for at, char in enumerate(text) for _ in _LETTER.findall(unicodedata.normalize("NFKC", char).lower())]
    if len(kept) != sum(char != " " for piece in pieces for char in piece):
        return [[None] * len(piece) for piece in pieces]
    positions = iter(kept)
    return [[None if char == " " else next(positions) for char in piece] for piece in pieces]


def sayings(patterns: list[str]) -> re.Pattern[str]:
    """几种说法合成一个正则。没有正则符号的当作普通文字，先规整成识别文字的样子，免得标点和空格让它对不上。

    只在末尾有句点或问号的也是普通文字：当成正则的话，“喂猫.”会符合“喂猫药”。
    """
    parts = [
        text if _REGEX_SYMBOL.search(text.rstrip(" .?!。？！")) else re.escape(normalize(text)) for text in patterns
    ]
    # 几种说法可以用同样的分组名，合在一起时要改成不同的
    parts = [re.sub(r"\(\?P([<=])(\w+)", rf"(?P\1\2_{number}", part) for number, part in enumerate(parts)]
    return re.compile("|".join(f"(?:{part})" for part in parts) if parts else r"(?!)", re.IGNORECASE)


def is_question(text: str) -> bool:
    return unicodedata.normalize("NFKC", text).rstrip().endswith("?")


def token_count(text: str) -> int:
    """中文按字、英文按词计数。"""
    return len(_TOKEN.findall(text))


def has_latin_word(text: str) -> bool:
    return re.search(r"[A-Za-z]{2,}", text) is not None


def has_cjk(text: str) -> bool:
    return re.search(r"[\u3400-\u9fff]", text) is not None


def speakable(text: str, max_chars: int) -> str:
    """去掉 Markdown 记号和网址，太长时在句子结尾处截断；没有可以念的内容时返回空字符串。"""
    text = _CODE_BLOCK.sub(" ", text)
    text = _URL.sub("", _LINK.sub(r"\1", text))
    text = _LIST_MARK.sub("", text)
    text = re.sub(r"\*\*|__|[*`#|]", "", text)
    if not re.search(r"\w", text):
        return ""
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    text = " ".join(line if re.search(r"\W$", line) else line + _full_stop(line) for line in lines if line)
    if len(text) <= max_chars:
        return text
    ends = [match.end() for match in _SENTENCE_END.finditer(text, 0, max_chars)]
    return text[: ends[-1] if ends else max_chars].strip()


def _full_stop(line: str) -> str:
    return "。" if has_cjk(line) else "."


class Sentences:
    """把一段一段来的文字切成一句一句，切出来的已经清理过，可以直接念。"""

    def __init__(self) -> None:
        self._buffer = ""
        self._started = False

    def feed(self, delta: str) -> list[str]:
        self._buffer += delta
        ready = []
        while True:
            if end := _SPOKEN_END.search(self._buffer):
                cut = end.end()
            elif len(self._buffer) > _LONG_SENTENCE and (breaks := list(_SOFT_BREAK.finditer(self._buffer))):
                cut = breaks[-1].end()
            elif not self._started and (soft := _SOFT_BREAK.search(self._buffer, _FIRST_CLAUSE)):
                cut = soft.end()
            else:
                return ready
            piece, self._buffer = self._buffer[:cut], self._buffer[cut:]
            if clean := speakable(piece, len(piece) + 1):
                ready.append(clean)
                self._started = True

    def flush(self) -> list[str]:
        piece, self._buffer = self._buffer, ""
        clean = speakable(piece, len(piece) + 1)
        return [clean] if clean else []
