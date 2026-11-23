"""全局紧急停止（`kill_switch`）：事故态开关，人工置位、人工解除。

口径见 `docs/risk-control.md` §五：置位后「立即停止一切自动下单」，需人工解除。
与 `daily_loss`（按账户、按日、自动置位）不同，这个是**平台级**的、只有人能动，
且不区分买卖——事故中一律不许新开委托，撤单照常（撤单只会降低风险）。

存哪：`config` 表（`key=risk.kill_switch`、`scope=global`），一行一条，便于后台热改与留痕；
每次翻转都落审计 + 投 `system.kill_switch`（P0）通知全体 agent。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.shared.kernel.time import to_beijing_iso

KEY_KILL_SWITCH = "risk.kill_switch"
SCOPE_GLOBAL = "global"
CODE_KILL_SWITCH = "risk.breaker.kill_switch"


@dataclass(frozen=True, slots=True)
class KillSwitch:
    """开关当前值。`enabled=True` 时一切新委托被拒。"""

    enabled: bool = False
    by: str = ""
    reason: str = ""
    since: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "by": self.by,
            "reason": self.reason,
            "since": to_beijing_iso(self.since) if self.since else None,
        }

    @property
    def code(self) -> str:
        return CODE_KILL_SWITCH


def from_value(value: dict[str, Any] | None) -> KillSwitch:
    """从 `config.value` 还原；空值 / 脏值一律视为「未置位」（宁可放行也不误冻）。"""
    if not isinstance(value, dict):
        return KillSwitch()
    since = value.get("since")
    return KillSwitch(
        enabled=bool(value.get("enabled")),
        by=str(value.get("by") or ""),
        reason=str(value.get("reason") or ""),
        since=datetime.fromisoformat(since) if isinstance(since, str) else None,
    )


def to_value(switch: KillSwitch) -> dict[str, Any]:
    return switch.to_payload()
