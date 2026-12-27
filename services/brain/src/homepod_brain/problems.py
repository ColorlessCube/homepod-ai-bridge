"""把校验错误说成中文：界面和上游会原样看到这些话，Pydantic 自带的只有英文。"""

from __future__ import annotations

from pydantic import ValidationError
from pydantic_core import ErrorDetails

_KINDS = {
    "string": "一段文字",
    "int": "整数",
    "float": "数字",
    "bool": "true 或 false",
    "list": "一组内容",
    "tuple": "一组内容",
    "dict": "键值对",
    "model": "键值对",
}


def problems(error: ValidationError) -> list[tuple[tuple[int | str, ...], str]]:
    """每处错误的位置和原因；不带填的内容，免得密钥写错地方时被显示出来。"""
    return [(item["loc"], _explain(item)) for item in error.errors()]


def _explain(item: ErrorDetails) -> str:
    kind, limits = item["type"], item.get("ctx", {})
    match kind:
        case "value_error":
            return str(limits["error"])
        case "missing":
            return "没有填"
        case "extra_forbidden":
            return "没有这一项"
        case "greater_than_equal":
            return f"不能小于 {limits['ge']}"
        case "less_than_equal":
            return f"不能大于 {limits['le']}"
        case "too_short":
            return f"至少要有 {limits['min_length']} 个"
        case "literal_error" | "enum":
            return f"只能是 {limits['expected'].replace(' or ', '、').replace(', ', '、').replace(chr(39), '')}"
        case "union_tag_invalid":
            return f"type 只能是 {limits['expected_tags'].replace(', ', '、').replace(chr(39), '')}"
        case "union_tag_not_found":
            return "没有填 type"
        case "int_from_float":
            return "要是整数"
        case "finite_number":
            return "要是普通的数字"
    expected = _KINDS.get(kind.removesuffix("_type").removesuffix("_parsing"))
    return f"要是{expected}" if expected else "格式不对"
