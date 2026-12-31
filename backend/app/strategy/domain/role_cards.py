"""角色卡（ROLE.md）解析与评估状态判定（自主成长 Phase 2）。

角色卡字段（见 ``docs/design/autonomous-agent-growth.md`` §5.2）：

- 模式：``apprentice`` / ``self_created`` / ``hybrid``
- 声明风格
- 关注域
- 验证方式
- 当前主要假设

评估状态：

- ``incubating``：未声明风格、没有可用评估契约，或风格仍是模板占位；
- ``evaluable``：已声明风格且评估契约含模式与主指标。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

EVALUATION_STATUS_INCUBATING = "incubating"
EVALUATION_STATUS_EVALUABLE = "evaluable"
EVALUATION_STATUSES = frozenset(
    {EVALUATION_STATUS_INCUBATING, EVALUATION_STATUS_EVALUABLE}
)

CARD_FIELD_LABELS: dict[str, str] = {
    "mode": "模式",
    "declared_style": "声明风格",
    "focus": "关注域",
    "verification": "验证方式",
    "main_hypothesis": "当前主要假设",
}
CARD_FIELDS: tuple[str, ...] = tuple(CARD_FIELD_LABELS)

_LABEL_TO_FIELD: dict[str, str] = {label: key for key, label in CARD_FIELD_LABELS.items()}
_LABEL_TO_FIELD.update(
    {
        "风格": "declared_style",
        "风格声明": "declared_style",
        "关注领域": "focus",
        "验证": "verification",
        "假设": "main_hypothesis",
        "主要假设": "main_hypothesis",
    }
)
_ALIAS_TO_FIELD: dict[str, str] = {
    "mode": "mode",
    "declared_style": "declared_style",
    "style": "declared_style",
    "focus": "focus",
    "verification": "verification",
    "main_hypothesis": "main_hypothesis",
    "hypothesis": "main_hypothesis",
    "验证方式": "verification",
    "当前主要假设": "main_hypothesis",
}

_PLACEHOLDER_PREFIXES = ("（待填写", "(待填写", "待填写", "（待补充", "(待补充")


def is_declared_text(value: Any) -> bool:
    """是否是一段「已声明」的文本：非空，且不是模板占位。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    return not text.startswith(_PLACEHOLDER_PREFIXES)


def _normalize_mode(value: str) -> str:
    """从 ``apprentice（学徒）`` 这类写法里取出 ASCII 模式 key。"""
    head = value.strip().split("（", 1)[0].split("(", 1)[0].strip()
    return head.split()[0] if head else ""


def parse_role_card(content: str | None) -> dict[str, str | None]:
    """解析 ROLE.md 正文里的角色卡五字段；缺项为 None。"""
    card: dict[str, str | None] = {key: None for key in CARD_FIELDS}
    if not content:
        return card
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line[0] in "-*":
            line = line[1:].strip()
        elif line[0].isdigit():
            stripped = line.lstrip("0123456789").lstrip(".").lstrip("、").strip()
            if stripped == line:
                continue
            line = stripped
        else:
            continue
        for sep in ("：", ":"):
            if sep in line:
                label, value = line.split(sep, 1)
                break
        else:
            continue
        label = label.strip()
        field = _LABEL_TO_FIELD.get(label) or _ALIAS_TO_FIELD.get(label)
        if field is None:
            continue
        value = value.strip()
        if field == "mode":
            value = _normalize_mode(value)
        card[field] = value or None
    return card


def render_role_card(card: Mapping[str, Any]) -> str:
    """按标准格式渲染 ROLE.md 角色卡。"""
    lines = ["# 角色卡", ""]
    for key in CARD_FIELDS:
        raw = card.get(key)
        value = str(raw).strip() if raw is not None else ""
        if not value or not is_declared_text(value):
            value = "（待填写）"
        lines.append(f"- {CARD_FIELD_LABELS[key]}：{value}")
    lines.append("")
    return "\n".join(lines)


def merge_role_card(
    content: str | None, updates: Mapping[str, Any] | None
) -> dict[str, str | None]:
    """把更新（英文 key 或中文标签）合并进角色卡，返回合并后的字段表。"""
    card = parse_role_card(content)
    if not updates:
        return card
    for raw_key, raw_value in updates.items():
        if raw_value is None:
            continue
        field = _ALIAS_TO_FIELD.get(str(raw_key).strip()) or _LABEL_TO_FIELD.get(
            str(raw_key).strip()
        )
        if field is None:
            continue
        text = str(raw_value).strip()
        if not text:
            continue
        if field == "mode":
            text = _normalize_mode(text)
        card[field] = text or None
    return card


def evaluation_contract_of(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def evaluation_status(
    evaluation_contract: Mapping[str, Any] | None,
    declared_style: Any,
) -> str:
    """判断角色当前评估状态：incubating / evaluable。

    自创或任何模式，只要风格未声明（或缺契约）就处于孵化/未评分。
    """
    contract = evaluation_contract_of(evaluation_contract)
    if not contract:
        return EVALUATION_STATUS_INCUBATING
    if not is_declared_text(declared_style):
        return EVALUATION_STATUS_INCUBATING
    mode = contract.get("mode")
    metric = contract.get("primary_metric")
    if not isinstance(mode, str) or not mode.strip():
        return EVALUATION_STATUS_INCUBATING
    if not isinstance(metric, str) or not metric.strip():
        return EVALUATION_STATUS_INCUBATING
    return EVALUATION_STATUS_EVALUABLE


def role_evaluation_status(
    evaluation_contract: Mapping[str, Any] | None,
    seed_files: Mapping[str, Any] | None,
    style: str | None = None,
) -> str:
    """从角色的 seed_files（ROLE.md）/ style 取声明风格后判定评估状态。"""
    files = seed_files if isinstance(seed_files, Mapping) else {}
    role_md = files.get("ROLE.md")
    card = parse_role_card(role_md if isinstance(role_md, str) else None)
    declared = card.get("declared_style")
    if not is_declared_text(declared):
        declared = style
    return evaluation_status(evaluation_contract, declared)


__all__ = [
    "CARD_FIELDS",
    "CARD_FIELD_LABELS",
    "EVALUATION_STATUSES",
    "EVALUATION_STATUS_EVALUABLE",
    "EVALUATION_STATUS_INCUBATING",
    "evaluation_contract_of",
    "evaluation_status",
    "is_declared_text",
    "merge_role_card",
    "parse_role_card",
    "render_role_card",
    "role_evaluation_status",
]
