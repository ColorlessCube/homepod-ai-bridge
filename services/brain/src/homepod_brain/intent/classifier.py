"""规则分类器：设备命令和各条规则各自给出置信度，取最高的；不到门槛就用默认类别。"""

from __future__ import annotations

from dataclasses import replace

from ..config import Classifier, Device, Rule
from ..models import Category, DecidedBy, Decision, DeviceCommand
from ..text import normalize, origins, sayings
from .commands import CommandParser, in_original, marks

# 置信度相同时，越不需要接管的越优先
_PRIORITY = [Category.PASS_TO_SIRI, Category.LOCAL_HOME_CONTROL, Category.FAST_QA, Category.COMPLEX_QUESTION]


class RuleClassifier:
    def __init__(self, config: Classifier, devices: dict[str, Device], rules: dict[str, Rule], has_jev: bool) -> None:
        self._default = config.default_category
        self._thresholds = config.thresholds
        self._parser = CommandParser({key: device for key, device in devices.items() if device.enabled}, config)
        self._rules = [
            (rule_id, rule, sayings(rule.patterns))
            for rule_id, rule in rules.items()
            if rule.enabled and not (has_jev and rule.only_without_jev)
        ]

    def all_commands(self) -> list[DeviceCommand]:
        return self._parser.all_commands()

    def classify(self, text: str) -> Decision:
        clean = normalize(text)
        place = origins(text, [clean])[0]
        candidates = [
            Decision(
                text,
                rule.category,
                rule.confidence,
                f"规则：{rule.name}",
                matched=(rule_id,),
                highlights=in_original(marks(pattern, clean, "rule", rule_id, rule.name), place),
            )
            for rule_id, rule, pattern in self._rules
            if pattern.search(clean)
        ]
        note, mentioned = None, ()
        if match := self._parser.parse(text):
            enough = match.confidence >= self._thresholds.get(Category.LOCAL_HOME_CONTROL, 0)
            if match.commands and enough:
                home = Decision(text, Category.LOCAL_HOME_CONTROL, match.confidence, match.reason, match.commands)
                devices = tuple(dict.fromkeys(c.device_id for c in match.commands))
                candidates.append(replace(home, matched=devices, highlights=match.highlights))
            else:
                note, mentioned = match.problem, match.highlights
        candidates = [c for c in candidates if c.confidence >= self._thresholds.get(c.category, 0)]
        best = max(
            candidates,
            key=lambda c: (c.confidence, -_PRIORITY.index(c.category)),
            default=Decision(text, self._default, 0.0, "没有命中说法", by=DecidedBy.DEFAULT),
        )
        used = sorted({*best.highlights, *mentioned}, key=lambda mark: (mark.start, mark.end, mark.kind, mark.id))
        return replace(best, device_note=note, highlights=tuple(used))
