from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ACTIONS = ("intercept", "passthrough", "block")
TLS_MODES = ("mitmproxy", "boringfail")
PROTOCOLS = ("http", "ace")
DEFAULT_ACTIONS = ("passthrough", "block")


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Decision:
    action: str
    tls: str | None
    protocol: str | None
    rule: str


def normalize_host(host: str | None) -> str:
    if not host:
        return ""
    return str(host).strip().lower().rstrip(".")


def validate_policy(data: Any) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    """Validate policy JSON; return (normalized raw policy, compiled rules, default)."""
    if not isinstance(data, dict):
        raise PolicyError("policy must be a JSON object")
    if data.get("version") != 1:
        raise PolicyError("policy.version must be 1")
    unknown_top = set(data) - {"version", "default", "rules"}
    if unknown_top:
        raise PolicyError(f"unknown top-level keys: {sorted(unknown_top)}")

    default = data.get("default")
    if not isinstance(default, dict):
        raise PolicyError("policy.default must be an object")
    unknown_default = set(default) - {"action"}
    if unknown_default:
        raise PolicyError(f"unknown default keys: {sorted(unknown_default)}")
    default_action = default.get("action")
    if default_action not in DEFAULT_ACTIONS:
        raise PolicyError(f"default.action must be one of {DEFAULT_ACTIONS}")

    raw_rules = data.get("rules", [])
    if not isinstance(raw_rules, list):
        raise PolicyError("policy.rules must be a list")

    normalized_rules: list[dict[str, Any]] = []
    compiled_rules: list[dict[str, Any]] = []
    allowed_rule_keys = {"name", "description", "host", "action", "tls", "protocol"}
    for index, rule in enumerate(raw_rules):
        where = f"rules[{index}]"
        if not isinstance(rule, dict):
            raise PolicyError(f"{where} must be an object")
        unknown = set(rule) - allowed_rule_keys
        if unknown:
            raise PolicyError(f"{where} has unknown keys: {sorted(unknown)}")
        host_pattern = rule.get("host")
        if not isinstance(host_pattern, str) or not host_pattern.strip():
            raise PolicyError(f"{where}.host must be a non-empty regex string")
        action = rule.get("action")
        if action not in ACTIONS:
            raise PolicyError(f"{where}.action must be one of {ACTIONS}")
        name = rule.get("name", f"rule-{index + 1}")
        if not isinstance(name, str) or not name.strip():
            raise PolicyError(f"{where}.name must be a non-empty string")
        description = rule.get("description")
        if description is not None and not isinstance(description, str):
            raise PolicyError(f"{where}.description must be a string")
        try:
            regex = re.compile(host_pattern, re.IGNORECASE)
        except re.error as exc:
            raise PolicyError(f"{where}.host is not a valid regex: {exc}") from exc

        normalized: dict[str, Any] = {
            "name": name,
            "host": host_pattern,
            "action": action,
        }
        if description:
            normalized["description"] = description
        if action == "intercept":
            tls_mode = rule.get("tls", "mitmproxy")
            protocol = rule.get("protocol", "http")
            if tls_mode not in TLS_MODES:
                raise PolicyError(f"{where}.tls must be one of {TLS_MODES}")
            if protocol not in PROTOCOLS:
                raise PolicyError(f"{where}.protocol must be one of {PROTOCOLS}")
            normalized["tls"] = tls_mode
            normalized["protocol"] = protocol
        else:
            if "tls" in rule or "protocol" in rule:
                raise PolicyError(f"{where}: tls/protocol only apply to action=intercept")

        normalized_rules.append(normalized)
        compiled_rules.append(
            {
                "name": name,
                "regex": regex,
                "action": action,
                "tls": normalized.get("tls"),
                "protocol": normalized.get("protocol"),
            }
        )

    normalized_policy = {
        "version": 1,
        "default": {"action": default_action},
        "rules": normalized_rules,
    }
    return normalized_policy, compiled_rules, {"action": default_action}


class PolicyStore:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._raw: dict[str, Any] = {"version": 1, "default": {"action": "passthrough"}, "rules": []}
        self._compiled: list[dict[str, Any]] = []
        self._default = {"action": "passthrough"}
        self._loaded = False

    def load(self) -> dict[str, Any]:
        data = self._read_file()
        normalized, compiled, default = validate_policy(data)
        with self._lock:
            self._raw = normalized
            self._compiled = compiled
            self._default = default
            self._loaded = True
        return copy.deepcopy(normalized)

    def _read_file(self) -> Any:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PolicyError(f"cannot read policy file {self.path}: {exc}") from exc
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise PolicyError(f"invalid JSON in {self.path}: {exc}") from exc

    def reload(self) -> dict[str, Any]:
        return self.load()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._raw)

    def replace(self, data: Any) -> dict[str, Any]:
        normalized, compiled, default = validate_policy(data)
        self._write_file(normalized)
        with self._lock:
            self._raw = normalized
            self._compiled = compiled
            self._default = default
            self._loaded = True
        return copy.deepcopy(normalized)

    def _write_file(self, normalized: dict[str, Any]) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_name = tmp.name
                tmp.write(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, self.path)
        except OSError:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    def match(self, host: str | None) -> Decision:
        normalized_host = normalize_host(host)
        with self._lock:
            rules = self._compiled
            default = self._default
            for rule in rules:
                if rule["regex"].search(normalized_host):
                    return Decision(
                        action=rule["action"],
                        tls=rule["tls"],
                        protocol=rule["protocol"],
                        rule=rule["name"],
                    )
            return Decision(
                action=default["action"],
                tls=None,
                protocol=None,
                rule="<default>",
            )
