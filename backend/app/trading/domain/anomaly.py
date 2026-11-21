"""异常熔断（`anomaly_pause`）：异常下单行为的闸门，只防自激，不做日预算硬停。

口径以 `docs/risk-control.md` §五 异常熔断行为准（迁移自旧 signals.py「只防自激」）：

- **三条触发规则**：单次下单金额超限 / 一小时内下单笔数超限 / 当日下单笔数超限；
- **只拦买入**：与 `daily_loss` 同一原则——平仓是风险释放方向，止损通道不能堵；
- **账户 × 交易日置位**（复用 `risk_breaker` 表的 `kind=anomaly_pause`，不新增表），
  当日有效，只能人工解除；
- 命中时本单也被拒（异常态已经发生，不允许它落地），事件 `risk.anomaly_pause`（P0，
  dedupe `anomaly:{agent}:{rule}:{day}`——一天一规则只吵一次）。

金额与笔数是「行为信号」，不是资金口径：不参与冻结、不参与结算，只决定要不要停手。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

#: 命中异常熔断再下买单的拒单码（`risk.breaker.*` 前缀 → `platform` 层）
CODE_ANOMALY_PAUSE = "risk.breaker.anomaly_pause"


class AnomalyRule(StrEnum):
    """异常规则。字符串值进事件 payload 与熔断备注，改值等于改事故记录的语义。"""

    ORDER_NOTIONAL = "order_notional"
    ORDER_RATE = "order_rate"
    DAILY_ORDERS = "daily_orders"


@dataclass(frozen=True, slots=True)
class AnomalyThresholds:
    """三条规则的阈值。默认值来自 `docs/risk-control.md` §五 表格。

    改阈值 = 改事故口径，所以不做成可按 agent 配置的 mandate 项；后台只读展示。
    """

    order_notional: Decimal = Decimal(200000)
    orders_per_hour: int = 20
    orders_per_day: int = 100

    def to_payload(self) -> dict[str, object]:
        return {
            "order_notional": str(self.order_notional),
            "orders_per_hour": self.orders_per_hour,
            "orders_per_day": self.orders_per_day,
        }


DEFAULT_THRESHOLDS = AnomalyThresholds()


@dataclass(frozen=True, slots=True)
class AnomalyTrip:
    """一次命中的证据：哪条规则、实际值多少、阈值多少。"""

    rule: AnomalyRule
    count: Decimal | int
    threshold: Decimal | int

    def to_payload(self) -> dict[str, object]:
        return {
            "rule": str(self.rule),
            "count": str(self.count),
            "threshold": str(self.threshold),
        }

    @property
    def note(self) -> str:
        """存进 `risk_breaker.note`：没有独立列，规则细节靠这行留痕。"""
        return f"rule={self.rule} count={self.count} threshold={self.threshold}"


def detect_anomaly(
    *,
    notional: Decimal,
    orders_last_hour: int,
    orders_today: int,
    thresholds: AnomalyThresholds = DEFAULT_THRESHOLDS,
) -> AnomalyTrip | None:
    """按固定优先级判一次下单是否异常；笔数用「本单之前」的存量。

    `orders_today >= 上限` 表示本单是第 101 笔（超限），不再 +1 重复计。
    """
    if notional > thresholds.order_notional:
        return AnomalyTrip(AnomalyRule.ORDER_NOTIONAL, notional, thresholds.order_notional)
    if orders_last_hour >= thresholds.orders_per_hour:
        return AnomalyTrip(AnomalyRule.ORDER_RATE, orders_last_hour + 1, thresholds.orders_per_hour)
    if orders_today >= thresholds.orders_per_day:
        return AnomalyTrip(AnomalyRule.DAILY_ORDERS, orders_today + 1, thresholds.orders_per_day)
    return None
