"""条件 DSL 的三值（Kleene）求值（item 637 S1，纯领域）。

节点两种形态（校验在 `rule_spec.py` 做白名单约束）：
- 组合：`{"all": [node, ...]}` 或 `{"any": [node, ...]}`；
- 叶子：`{"feature": name, "op": op, "value": number | [lo, hi]}`。

特征缺失（键不存在）或值为 `None` → `Unknown`：入场/退出判定里 `Unknown` 等同
「不触发」，评估统计里记 `feature_unknown`，**不把缺失当 0**。
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

#: True / False / None(=Unknown)
TriState = bool | None

ALLOWED_OPS: frozenset[str] = frozenset({"gt", "gte", "lt", "lte", "between", "eq"})


def _number(value: Any) -> Decimal | None:
    """把特征值/阈值转成 Decimal；非数值或 None 视为 Unknown。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        try:
            parsed = Decimal(str(value))
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _compare(actual: Decimal, op: str, expected: Any) -> bool:
    if op == "between":
        lo_hi = expected if isinstance(expected, (list, tuple)) else None
        if lo_hi is None or len(lo_hi) != 2:
            raise ValueError(f"between 需要 [lo, hi]，得到 {expected!r}")
        lo, hi = _number(lo_hi[0]), _number(lo_hi[1])
        if lo is None or hi is None:
            raise ValueError(f"between 边界必须是数值：{expected!r}")
        return lo <= actual <= hi
    target = _number(expected)
    if target is None:
        raise ValueError(f"阈值必须是数值：{expected!r}")
    if op == "gt":
        return actual > target
    if op == "gte":
        return actual >= target
    if op == "lt":
        return actual < target
    if op == "lte":
        return actual <= target
    if op == "eq":
        return actual == target
    raise ValueError(f"未知算子：{op!r}")


def evaluate_condition(node: Any, features: Mapping[str, Any]) -> TriState:
    """按 Kleene 三值逻辑求值：返回 True / False / None(Unknown)。"""
    if not isinstance(node, Mapping):
        raise TypeError(f"条件节点必须是对象，得到 {type(node).__name__}")
    if "all" in node:
        results = [evaluate_condition(child, features) for child in node["all"]]
        if any(result is False for result in results):
            return False
        if any(result is None for result in results):
            return None
        return True
    if "any" in node:
        results = [evaluate_condition(child, features) for child in node["any"]]
        if any(result is True for result in results):
            return True
        if any(result is None for result in results):
            return None
        return False
    feature = node.get("feature")
    op = node.get("op")
    if not isinstance(feature, str) or not isinstance(op, str):
        raise TypeError(f"叶子条件缺 feature/op：{node!r}")
    actual = _number(features.get(feature))
    if actual is None:
        return None
    return _compare(actual, op, node.get("value"))


def referenced_features(node: Any) -> list[str]:
    """条件树引用的特征名（按出现顺序去重；用于 warning / 元信息）。"""
    seen: list[str] = []

    def _walk(current: Any) -> None:
        if not isinstance(current, Mapping):
            return
        if "all" in current or "any" in current:
            children = current.get("all", current.get("any", []))
            if isinstance(children, (list, tuple)):
                for child in children:
                    _walk(child)
            return
        name = current.get("feature")
        if isinstance(name, str) and name not in seen:
            seen.append(name)

    _walk(node)
    return seen


def condition_outcome(node: Any, features: Mapping[str, Any]) -> str:
    """把三值结果转成可观测标签：`true` / `false` / `unknown`。"""
    result = evaluate_condition(node, features)
    if result is True:
        return "true"
    if result is False:
        return "false"
    return "unknown"


__all__ = [
    "ALLOWED_OPS",
    "TriState",
    "condition_outcome",
    "evaluate_condition",
    "referenced_features",
]
