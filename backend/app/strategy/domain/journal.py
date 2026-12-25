"""交易日志（决策记录）领域模型：**决策当时视角**的事实与校验。

口径（`docs/trade-journal.md`）：
- 一条日志 = 一次决策（买入 / 卖出 / 持有 / 观望）的**当时理由**、打法版本、市场特征
  快照、假设、失效条件、计划仓位与风险点；
- 市场特征快照缺失时存显式 `{"status": "unknown"}`，**不编造、不当 0**；
- 成交价/数量/费用/盈亏不在这里填，统一从订单/成交/持仓事实读取（`actual`），
  事后复盘与反事实另存 `trade_journal_review`，两者不混。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import InvalidArgument

#: 决策类型：买入 / 卖出 / 持有 / 观望。
DECISIONS: tuple[str, ...] = ("buy", "sell", "hold", "watch")
#: 事后复盘结论。
VERDICTS: tuple[str, ...] = ("right", "wrong", "mixed", "unknown")
#: 错误类型（可空；与 `VERDICTS` 分开，`right` 也可无错误类型）。
ERROR_TYPES: tuple[str, ...] = (
    "entry_timing",
    "exit_timing",
    "position_size",
    "risk_control",
    "thesis_error",
    "missed_opportunity",
    "execution",
    "other",
)
#: 市场特征快照缺失时的显式值。
UNKNOWN_SNAPSHOT: dict[str, Any] = {"status": "unknown"}

_CODE_DIGITS = frozenset("0123456789")


def validate_decision(value: Any, *, code: str = "strategy.journal.invalid_decision") -> str:
    if not isinstance(value, str) or value not in DECISIONS:
        raise InvalidArgument(
            f"decision 必须是 {'/'.join(DECISIONS)} 之一",
            code=code,
            detail={"allowed": list(DECISIONS)},
        )
    return value


def validate_verdict(value: Any, *, code: str = "strategy.journal.invalid_verdict") -> str:
    if not isinstance(value, str) or value not in VERDICTS:
        raise InvalidArgument(
            f"verdict 必须是 {'/'.join(VERDICTS)} 之一",
            code=code,
            detail={"allowed": list(VERDICTS)},
        )
    return value


def validate_error_type(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in ERROR_TYPES:
        raise InvalidArgument(
            "error_type 不在允许清单内",
            code="strategy.journal.invalid_error_type",
            detail={"allowed": list(ERROR_TYPES)},
        )
    return value


def validate_code(value: Any, *, required: bool = False) -> str | None:
    """A 股 6 位数字代码（`600519` / `000001` / `920001`）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise InvalidArgument(
                "该决策必须提供 6 位股票代码", code="strategy.journal.code_required"
            )
        return None
    if not isinstance(value, str):
        raise InvalidArgument("code 必须是字符串", code="strategy.journal.invalid_code")
    cleaned = value.strip()
    if len(cleaned) != 6 or not set(cleaned) <= _CODE_DIGITS:
        raise InvalidArgument(
            "code 必须是 6 位数字股票代码（如 600519）",
            code="strategy.journal.invalid_code",
        )
    return cleaned


def clean_text(value: Any, *, field_name: str, max_len: int, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise InvalidArgument(f"{field_name} 不能为空", code="strategy.journal.invalid_text")
        return None
    if not isinstance(value, str):
        raise InvalidArgument(f"{field_name} 必须是字符串", code="strategy.journal.invalid_text")
    cleaned = value.strip()
    if required and not cleaned:
        raise InvalidArgument(f"{field_name} 不能为空", code="strategy.journal.invalid_text")
    if len(cleaned) > max_len:
        raise InvalidArgument(
            f"{field_name} 最长 {max_len} 字符",
            code="strategy.journal.invalid_text",
        )
    return cleaned or None


def validate_plan_position_pct(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidArgument(
            "plan_position_pct 必须是 0-100 的数字（百分比）",
            code="strategy.journal.invalid_plan_position",
        )
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > 100:
        raise InvalidArgument(
            "plan_position_pct 必须在 0-100 之间（百分比）",
            code="strategy.journal.invalid_plan_position",
        )
    return round(number, 4)


def validate_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidArgument("tags 必须是字符串列表", code="strategy.journal.invalid_tags")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise InvalidArgument("tags 必须是字符串列表", code="strategy.journal.invalid_tags")
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > 32:
            raise InvalidArgument("单个标签最长 32 字符", code="strategy.journal.invalid_tags")
        if tag not in seen:
            seen.append(tag)
    if len(seen) > 20:
        raise InvalidArgument("标签最多 20 个", code="strategy.journal.invalid_tags")
    return seen


def _check_json(value: Any, *, depth: int, path: str) -> Any:
    if depth > 3:
        raise InvalidArgument(
            f"market_snapshot{path} 嵌套过深（最多 3 层）",
            code="strategy.journal.invalid_snapshot",
        )
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgument(
                f"market_snapshot{path} 不能是 NaN/Inf",
                code="strategy.journal.invalid_snapshot",
            )
        return value
    if isinstance(value, list):
        if len(value) > 50:
            raise InvalidArgument(
                f"market_snapshot{path} 列表最多 50 项",
                code="strategy.journal.invalid_snapshot",
            )
        return [_check_json(v, depth=depth + 1, path=f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        if len(value) > 50:
            raise InvalidArgument(
                f"market_snapshot{path} 字段最多 50 个",
                code="strategy.journal.invalid_snapshot",
            )
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 64:
                raise InvalidArgument(
                    "market_snapshot 的键必须是 1-64 字符字符串",
                    code="strategy.journal.invalid_snapshot",
                )
            out[key.strip()] = _check_json(item, depth=depth + 1, path=f"{path}.{key}")
        return out
    raise InvalidArgument(
        "market_snapshot 只能是 JSON 标量/列表/字典",
        code="strategy.journal.invalid_snapshot",
    )


def normalize_market_snapshot(value: Any) -> dict[str, Any]:
    """市场特征快照（决策当时所知）：缺失显式 `{"status": "unknown"}`，不编造。

    传入字典 → `{"status": "provided", "data": {...}}`；空字典等同缺失。
    字段值允许 `null`（表示该项未知），不把 null 替换成 0。
    """
    if value is None:
        return dict(UNKNOWN_SNAPSHOT)
    if not isinstance(value, dict):
        raise InvalidArgument(
            "market_snapshot 必须是对象（键=特征名，值=当时的观测；未知填 null 或省略）",
            code="strategy.journal.invalid_snapshot",
        )
    if not value:
        return dict(UNKNOWN_SNAPSHOT)
    checked = _check_json(value, depth=0, path="")
    return {"status": "provided", "data": checked}


def snapshot_field(snapshot: dict[str, Any] | None, key: str) -> Any:
    """从归一化快照里取一个特征；缺失/未知返回 None（不当 0）。"""
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("status") != "provided":
        return None
    data = snapshot.get("data")
    if not isinstance(data, dict):
        return None
    return data.get(key)


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """一条交易日志（决策当时视角）。"""

    id: int
    agent_id: UUID
    user_id: UUID | None
    account_id: UUID | None
    decision: str
    code: str | None
    name: str | None
    sector: str | None
    playbook_key: str | None
    playbook_version: int | None
    setup: str | None
    reason: str
    hypothesis: str | None
    invalidation: str | None
    plan_position_pct: float | None
    risk_points: str | None
    market_snapshot: dict[str, Any]
    decision_at: datetime
    order_id: int | None
    created_at: datetime | None
    updated_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "account_id": self.account_id,
            "decision": self.decision,
            "code": self.code,
            "name": self.name,
            "sector": self.sector,
            "playbook_key": self.playbook_key,
            "playbook_version": self.playbook_version,
            "setup": self.setup,
            "reason": self.reason,
            "hypothesis": self.hypothesis,
            "invalidation": self.invalidation,
            "plan_position_pct": self.plan_position_pct,
            "risk_points": self.risk_points,
            "market_snapshot": self.market_snapshot,
            "decision_at": self.decision_at,
            "order_id": self.order_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class JournalReview:
    """事后复盘（事后视角）：结论 + 错误类型/教训 + 服务端计算的反事实快照。"""

    id: int | None
    journal_id: int
    agent_id: UUID
    verdict: str
    error_type: str | None = None
    lessons: str | None = None
    tags: list[str] = field(default_factory=list)
    notes: str | None = None
    horizon_days: int = 5
    counterfactual: dict[str, Any] = field(default_factory=dict)
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "journal_id": self.journal_id,
            "agent_id": self.agent_id,
            "verdict": self.verdict,
            "error_type": self.error_type,
            "lessons": self.lessons,
            "tags": list(self.tags),
            "notes": self.notes,
            "horizon_days": self.horizon_days,
            "counterfactual": self.counterfactual,
            "reviewed_by": self.reviewed_by,
            "reviewed_at": self.reviewed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


__all__ = [
    "DECISIONS",
    "ERROR_TYPES",
    "UNKNOWN_SNAPSHOT",
    "VERDICTS",
    "JournalEntry",
    "JournalReview",
    "clean_text",
    "normalize_market_snapshot",
    "snapshot_field",
    "validate_code",
    "validate_decision",
    "validate_error_type",
    "validate_plan_position_pct",
    "validate_tags",
    "validate_verdict",
]
