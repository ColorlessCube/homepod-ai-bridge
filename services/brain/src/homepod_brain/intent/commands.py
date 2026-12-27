"""从一句话里解析设备命令。整个分句都听懂了才执行；多出来的字越多，置信度越低。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from ..config import Classifier, Device, DeviceAction
from ..models import DeviceCommand, Highlight
from ..text import clauses, is_question, normalize, origins, sayings, token_count

_DEFAULT_SERVICE = {"button": "press", "input_button": "press"}


@dataclass(frozen=True)
class CommandMatch:
    """commands 为空时，reason 说明为什么提到了设备却不执行。"""

    commands: tuple[DeviceCommand, ...]
    confidence: float
    reason: str
    leftover: str = ""
    highlights: tuple[Highlight, ...] = ()  # 解析单个分句时，位置按规整后的分句算

    @property
    def problem(self) -> str:
        """不执行时告诉用户的原因。"""
        return f"提到了设备，但没听懂“{self.leftover}”" if self.commands else self.reason


class CommandParser:
    def __init__(self, devices: dict[str, Device], rules: Classifier) -> None:
        self._devices = devices
        self._base = rules.command_confidence
        self._penalty = rules.residual_penalty
        self._polite = [re.compile(pattern) for pattern in rules.polite]
        self._blockers = {name: _any_of(patterns) for name, patterns in rules.blockers.items()}
        self._fillers = _longest_first([normalize(word) for word in rules.fillers])
        self._owner = {normalize(a): key for key, device in devices.items() for a in device.aliases}
        self._aliases = _longest_first(list(self._owner))
        self._phrases = {
            (device_id, name): sayings(action.phrases or rules.verbs.get(name, []))
            for device_id, device in devices.items()
            for name, action in device.actions.items()
        }
        self._sentences = {
            (device_id, name): sayings(action.sentences)
            for device_id, device in devices.items()
            for name, action in device.actions.items()
            if action.sentences
        }

    def all_commands(self) -> list[DeviceCommand]:
        return [
            _command(device_id, device, name, action)
            for device_id, device in self._devices.items()
            for name, action in device.actions.items()
        ]

    def parse(self, text: str) -> CommandMatch | None:
        """一句话里没提到任何设备时返回 None。"""
        whole = clauses(text)
        parts, places, is_request = [], [], False
        for clause, place in zip(whole, origins(text, whole), strict=True):
            polite = next((match for pattern in self._polite if (match := pattern.match(clause))), None)
            parts.append(polite["core"] if polite else clause)
            places.append(place[polite.start("core") :] if polite else place)
            is_request = is_request or polite is not None
        matches = [
            replace(match, highlights=in_original(match.highlights, place))
            for part, place in zip(parts, places, strict=True)
            if (match := self._parse_clause(part))
        ]
        if not matches:
            return None
        mentioned = tuple(highlight for match in matches for highlight in match.highlights)
        # 理由可能在另一个分句里：“如果下雨，就关掉书房灯”
        for name, pattern in self._blockers.items():
            reasons = [
                highlight
                for part, place in zip(parts, places, strict=True)
                for highlight in in_original(marks(pattern, part, "blocker", name, name), place)
            ]
            if any(pattern.search(part) for part in parts):
                return CommandMatch((), 0, f"提到了设备，但句子是{name}", highlights=(*mentioned, *reasons))
        if is_question(text) and not is_request:
            return CommandMatch((), 0, "提到了设备，但句子是提问", highlights=mentioned)

        understood = [match for match in matches if match.commands]
        if not understood:
            return matches[0]
        # 两个名字可能指向同一个实体，同样的操作只做一次
        commands = {(c.entity_id, c.service, repr(c.data)): c for match in understood for c in match.commands}
        if len({c.entity_id for c in commands.values()}) != len(commands):
            return CommandMatch((), 0, "对同一个设备说了互相矛盾的操作", highlights=mentioned)
        names = "、".join(f"{c.device_name}/{c.action}" for c in commands.values())
        least = min(understood, key=lambda match: match.confidence)
        used = tuple(highlight for match in understood for highlight in match.highlights)
        return CommandMatch(tuple(commands.values()), least.confidence, f"设备命令：{names}", least.leftover, used)

    def _parse_clause(self, clause: str) -> CommandMatch | None:
        forms = self._trims(clause)
        whole, heard = [], []
        for (device_id, name), pattern in self._sentences.items():
            if form := next((form for form in forms if pattern.fullmatch(form)), None):
                whole.append((device_id, name))
                start = clause.find(form)
                heard.append(self._mention(device_id, start, start + len(form)))
        if len(whole) > 1:  # 两台喂食器的说法重叠时，选哪一台都可能喂错猫
            names = "、".join(dict.fromkeys(self._devices[device_id].name for device_id, _ in whole))
            problem = f"同时符合{names}的几个整句说法，分不清要做哪一个"
            return CommandMatch((), 0, problem, highlights=tuple(heard))
        if whole:
            return self._match(whole, "", heard)

        aliases = list(self._aliases.finditer(clause))
        heard = [self._mention(self._owner[alias.group()], *alias.span()) for alias in aliases]
        found = list(dict.fromkeys(highlight.id for highlight in heard))
        rest = self._aliases.sub(" ", clause)
        if not found:
            # 整句说法多了或少了字，例如“给猫喂药”：算提到了设备，但不执行
            heard = [
                self._mention(device_id, *match.span())
                for (device_id, _), pattern in self._sentences.items()
                if (match := pattern.search(clause))
            ]
            return CommandMatch((), 0, "提到了设备，但没有完全听懂", highlights=tuple(heard)) if heard else None
        chosen, residual = [], rest
        for device_id in found:
            device = self._devices[device_id]
            actions = [name for name in device.actions if self._phrases[device_id, name].search(rest)]
            if len(actions) != 1:
                problem = "同时有多个动作" if actions else "没有可执行的动作"
                return CommandMatch((), 0, f"提到了{device.name}，但{problem}", highlights=tuple(heard))
            chosen.append((device_id, actions[0]))
            phrases = self._phrases[device_id, actions[0]]
            residual = phrases.sub(" ", residual)
            heard += [
                replace(mark, start=_before_cut(mark.start, aliases), end=_before_cut(mark.end - 1, aliases) + 1)
                for mark in marks(phrases, rest, "action", actions[0], actions[0])
            ]
        return self._match(chosen, " ".join(self._fillers.sub(" ", residual).split()), heard)

    def _mention(self, device_id: str, start: int, end: int) -> Highlight:
        return Highlight(start, end, "device", device_id, self._devices[device_id].name)

    def _match(self, chosen: list[tuple[str, str]], leftover: str, heard: list[Highlight]) -> CommandMatch:
        commands = tuple(
            _command(device_id, self._devices[device_id], name, self._devices[device_id].actions[name])
            for device_id, name in chosen
        )
        confidence = max(0.0, round(self._base - self._penalty * token_count(leftover), 2))
        return CommandMatch(commands, confidence, "", leftover, tuple(heard))

    def _trims(self, clause: str) -> list[str]:
        """从两头逐个去掉虚词，每一步的结果都留着：“请给猫喂饭”要去掉“请”，留住“给”。"""
        starts = [clause]
        while match := self._fillers.match(starts[-1]):
            starts.append(starts[-1][match.end() :].strip())
        forms = []
        for form in starts:
            forms.append(form)
            while match := next((m for m in self._fillers.finditer(form) if m.end() == len(form)), None):
                if match.group() == "了":  # “喂猫了”可能是说已经喂过
                    break
                form = form[: match.start()].strip()
                forms.append(form)
        return forms


def marks(pattern: re.Pattern[str], text: str, kind: str, key: str, name: str) -> Iterator[Highlight]:
    """命中的字。写法里有命名分组时只算这些分组：“都要出现”的写法本身不占字数，不看分组就标不出来。"""
    for match in pattern.finditer(text):
        named = [match.span(group) for group, found in match.groupdict().items() if found]
        for start, end in named or [match.span()]:
            if start < end:
                yield Highlight(start, end, kind, key, name)


def in_original(highlights: Iterable[Highlight], place: list[int | None]) -> tuple[Highlight, ...]:
    """把规整后的位置换成原话里的位置。"""
    found = []
    for highlight in highlights:
        used = [at for at in place[highlight.start : highlight.end] if at is not None]
        if used:
            found.append(replace(highlight, start=used[0], end=used[-1] + 1))
    return tuple(found)


def _before_cut(at: int, cuts: list[re.Match[str]]) -> int:
    """每个设备名都换成一个空格之后的位置，换回之前的位置。"""
    for cut in cuts:
        if at > cut.start():
            at += cut.end() - cut.start() - 1
    return at


def _command(device_id: str, device: Device, name: str, action: DeviceAction) -> DeviceCommand:
    if action.service:
        service = action.service
    elif name in ("turn_on", "turn_off"):
        service = f"{device.domain}.{name}"
    else:
        service = f"{device.domain}.{_DEFAULT_SERVICE.get(device.domain, 'turn_on')}"
    return DeviceCommand(
        device_id, device.name, name, device.entity_id, service, dict(action.data), action.say, device.homekit_name
    )


def _any_of(patterns: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(patterns) or r"(?!)")


def _longest_first(words: list[str]) -> re.Pattern[str]:
    """长的先匹配；英文词要求整词，免得 the 命中 there。"""
    parts = [
        rf"\b{re.escape(word)}\b" if word.isascii() else re.escape(word)
        for word in sorted(set(words), key=len, reverse=True)
    ]
    return re.compile("|".join(parts) or r"(?!)", re.ASCII)
