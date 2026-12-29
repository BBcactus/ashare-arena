"""熔断（事故态）：置位后当日禁新仓，只许平仓，需人工解除。

口径以 `docs/risk-control.md` §三（`max_daily_loss_pct` 触及即熔断）与 §五（事故态）为准：

- **只拦买入**，卖出放行——平仓是熔断下唯一该放行的动作，止损通道不能堵。
- 熔断按「账户 × 交易日 × 种类」置位，**当日有效**：跨日自然失效（新交易日重新记基准）。
- 解除只能人工（`cleared`），不做自动恢复——事故态要有人签字（§五「需人工解除」）。
- 拒单码 `risk.breaker.daily_loss`（`platform` 层），事件 `risk.daily_loss_limit`（P0，
  `docs/event-catalog.md` risk 段，dedupe `dailyloss:{account_id}:{day}`——按账户而不是 agent，
  否则同一 agent 的第二个账户置位时事件会被吞）——两者一个是拒单理由、一个是通知事实，不要混用。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso


class BreakerKind(StrEnum):
    """熔断种类。`kill_switch` 不在这里：它是平台级事故开关，存 `config` 表。

    - `daily_loss`：单日亏损触及 mandate 上限（§三），只拦买入；
    - `anomaly_pause`：异常下单行为（§五），同样按账户 × 交易日置位，只拦买入。
    """

    DAILY_LOSS = "daily_loss"
    ANOMALY_PAUSE = "anomaly_pause"


class BreakerStatus(StrEnum):
    ACTIVE = "active"
    CLEARED = "cleared"


#: 熔断中再下买单的拒单码（`risk.breaker.*` 前缀 → `platform` 层，见 `domain/rejections.py`）
CODE_DAILY_LOSS_BREAKER = "risk.breaker.daily_loss"


@dataclass(frozen=True, slots=True)
class Breaker:
    """一条熔断记录（账户 × 交易日 × 种类唯一）。"""

    kind: BreakerKind
    account_id: UUID
    day: date
    principal_id: UUID | None = None
    agent_id: UUID | None = None
    status: BreakerStatus = BreakerStatus.ACTIVE
    loss_pct: Decimal = Decimal(0)
    limit_pct: Decimal = Decimal(0)
    equity: Decimal = Decimal(0)
    day_start_equity: Decimal = Decimal(0)
    triggered_at: datetime | None = None
    cleared_at: datetime | None = None
    cleared_by: str | None = None
    note: str = ""
    # 细分原因（anomaly 的 order_amount/hourly/daily、protection_failed 的 stop_leg_failed…）；
    # 现有 unique(account_id, kind, day) 不变，rule 只补充说明，不参与定位。
    rule: str | None = None
    id: int | None = None

    def is_active(self, today: date) -> bool:
        """当日有效：跨日自动失效，不需要写库。"""
        return self.status is BreakerStatus.ACTIVE and self.day == today

    @property
    def agent_key(self) -> str:
        """事件 dedupe 的 agent 段：优先 agent_id，拿不到（盘后巡检扫账户）退回 principal。"""
        if self.agent_id is not None:
            return str(self.agent_id)
        return f"p{self.principal_id}" if self.principal_id is not None else f"a{self.account_id}"

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": str(self.kind),
            "status": str(self.status),
            "day": self.day.isoformat(),
            "account_id": self.account_id,
            "principal_id": self.principal_id,
            "agent_id": self.agent_id,
            "loss_pct": str(self.loss_pct),
            "limit_pct": str(self.limit_pct),
            "equity": str(self.equity),
            "day_start_equity": str(self.day_start_equity),
            "triggered_at": to_beijing_iso(self.triggered_at) if self.triggered_at else None,
            "cleared_at": to_beijing_iso(self.cleared_at) if self.cleared_at else None,
            "cleared_by": self.cleared_by,
            "note": self.note,
        }


def loss_ratio(day_start_equity: Decimal, equity: Decimal) -> Decimal:
    """当日亏损比例（正数表示亏）。向上取到 6 位：触线值不会显示成「正好没超」。"""
    return ((day_start_equity - equity) / day_start_equity).quantize(
        Decimal("0.000001"), rounding=ROUND_CEILING
    )
