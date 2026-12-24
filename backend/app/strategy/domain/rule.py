"""策略规则领域实体（item 637 S1，纯领域）：`strategy_rule` / 版本 / 账户开关。

- `StrategyRule` 是稳定身份（`rule_key`、名称、绑定账户/agent/归属用户），
  `current_version` 指向数值最大的版本；`status` 是当前版本状态的镜像。
- `StrategyRuleVersion` 承载不可变 spec 与生命周期状态（`draft` 可改 spec，
  `validated` 起 spec 不可再改；改配置必须新建版本）。
- `StrategyAccountSwitch` 是账户级止血开关（不改版本状态）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.strategy.domain.rule_state import INITIAL_STATUS

RULE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,39}$")
MAX_RULE_NAME_LENGTH = 80
MAX_RULE_KEY_LENGTH = 40
#: 单规则版本上限（设计 §8.6 `strategy_max_versions` 默认值；S3 才接配置）。
MAX_RULE_VERSIONS = 20
CREATED_BY_TYPES: tuple[str, ...] = ("owner", "agent")


def is_valid_rule_key(key: Any) -> bool:
    return isinstance(key, str) and len(key) <= MAX_RULE_KEY_LENGTH and bool(RULE_KEY_RE.match(key))


def created_by_type_label(value: str) -> str:
    return value


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True, slots=True)
class StrategyRule:
    id: int
    rule_key: str
    name: str
    account_id: UUID
    agent_id: UUID
    user_id: UUID | None
    created_by_type: str
    created_by_actor_id: str
    current_version: int
    status: str
    retired_at: datetime | None
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_key": self.rule_key,
            "name": self.name,
            "account_id": self.account_id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "created_by_type": self.created_by_type,
            "created_by_actor_id": self.created_by_actor_id,
            "current_version": self.current_version,
            "status": self.status,
            "retired_at": _iso(self.retired_at),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }


@dataclass(frozen=True, slots=True)
class StrategyRuleVersion:
    id: int
    rule_id: int
    version: int
    status: str
    spec: dict[str, Any] | None
    spec_hash: str | None
    validate_report: dict[str, Any] | None
    replay_gate_id: int | None
    trial_budget_id: int | None
    playbook_key: str | None
    playbook_version: int | None
    auto_stop_reason: str | None
    auto_stop_detail: dict[str, Any] | None
    validated_at: datetime | None
    activated_at: datetime | None
    paused_at: datetime | None
    auto_stopped_at: datetime | None
    retired_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def initial_status(self) -> str:
        return INITIAL_STATUS

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "version": self.version,
            "status": self.status,
            "spec": self.spec,
            "spec_hash": self.spec_hash,
            "validate_report": self.validate_report,
            "replay_gate_id": self.replay_gate_id,
            "binding": {
                "trial_budget_id": self.trial_budget_id,
                "playbook_key": self.playbook_key,
                "playbook_version": self.playbook_version,
            },
            "auto_stop_reason": self.auto_stop_reason,
            "auto_stop_detail": self.auto_stop_detail,
            "validated_at": _iso(self.validated_at),
            "activated_at": _iso(self.activated_at),
            "paused_at": _iso(self.paused_at),
            "auto_stopped_at": _iso(self.auto_stopped_at),
            "retired_at": _iso(self.retired_at),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }

    def summary_payload(self) -> dict[str, Any]:
        payload = self.to_payload()
        payload.pop("spec", None)
        return payload


@dataclass(frozen=True, slots=True)
class StrategyAccountSwitch:
    account_id: UUID
    enabled: bool
    reason: str | None
    by_type: str
    by_actor_id: str
    updated_at: datetime

    def to_payload(self, *, account_name: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "account_id": self.account_id,
            "enabled": self.enabled,
            "reason": self.reason,
            "by_type": self.by_type,
            "by_actor_id": self.by_actor_id,
            "updated_at": _iso(self.updated_at),
        }
        if account_name is not None:
            payload["account_name"] = account_name
        return payload


__all__ = [
    "CREATED_BY_TYPES",
    "MAX_RULE_KEY_LENGTH",
    "MAX_RULE_NAME_LENGTH",
    "MAX_RULE_VERSIONS",
    "RULE_KEY_RE",
    "StrategyAccountSwitch",
    "StrategyRule",
    "StrategyRuleVersion",
    "is_valid_rule_key",
]
