"""异常熔断用例：命中规则 → 置位 + P0 事件；查询 / 人工解除。

设计取舍（为什么落到 trading 域而不是 events 中枢）：

- 规则数据全在下单链路手里（本单金额、本账户近一小时/当日笔数），不需要新表也不必
  跨域查；置位复用 `risk_breaker`（`kind=anomaly_pause`），解除复用 `clear_breaker`，
  后台一次点击走同一条人工签字路径。
- `docs/risk-control.md` §五 还给 anomaly_pause 记了「暂停事件唤醒」。唤醒由 events 中枢
  的订阅匹配决定，那里不认识 trading；要做需要给 events 加一个「agent 是否被风控冻结」
  的查询端口，属于另一个切片。当前落地的是「暂停自动下单」这一半，缺口记在
  `docs/roadmap.md` 与 `docs/risk-control.md` §六。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import combine_cn
from app.trading.domain.anomaly import (
    DEFAULT_THRESHOLDS,
    AnomalyThresholds,
    AnomalyTrip,
    detect_anomaly,
)
from app.trading.domain.breaker import Breaker, BreakerKind
from app.trading.domain.models import Account
from app.trading.domain.ports import TradingRepository

#: 事件类型（`docs/event-catalog.md` risk 段，P0）
EVENT_ANOMALY_PAUSE = "risk.anomaly_pause"


def anomaly_event(
    breaker: Breaker, trip: AnomalyTrip, *, as_of: datetime
) -> NewEvent:
    return NewEvent(
        type=EVENT_ANOMALY_PAUSE,
        subject_type="agent",
        subject_id=str(breaker.agent_id or breaker.principal_id),
        payload={
            "agent_id": breaker.agent_id,
            "principal_id": breaker.principal_id,
            "account_id": breaker.account_id,
            "day": breaker.day.isoformat(),
            "rule": str(trip.rule),
            "count": str(trip.count),
            "threshold": str(trip.threshold),
            "hint": "异常下单已暂停：当日买入被拒，需人工解除；卖出与撤单照常",
        },
        dedupe_key=(
            f"anomaly:{breaker.agent_key}:{trip.rule}:{breaker.day.isoformat()}"
        ),
        origin="rule",
        as_of=as_of,
    )


async def active_anomaly(
    repo: TradingRepository, account_id: int, today: date
) -> Breaker | None:
    """当日仍生效的异常暂停（跨日自动失效，解除后不再返回）。"""
    breaker = await repo.get_breaker(account_id, today, BreakerKind.ANOMALY_PAUSE)
    if breaker is None or not breaker.is_active(today):
        return None
    return breaker


async def trip_anomaly(
    repo: TradingRepository,
    *,
    account: Account,
    trip: AnomalyTrip,
    today: date,
    now: datetime,
    agent_id: int | None = None,
) -> Breaker:
    """置位并投 P0 事件；已置位返回既有记录（不重复投事件）。"""
    existing = await active_anomaly(repo, account.id or 0, today)
    if existing is not None:
        return existing
    breaker = Breaker(
        kind=BreakerKind.ANOMALY_PAUSE,
        account_id=account.id or 0,
        principal_id=account.principal_id,
        agent_id=agent_id,
        day=today,
        triggered_at=now,
        note=trip.note,
    )
    saved = await repo.add_breaker(breaker)
    await repo.emit(anomaly_event(saved, trip, as_of=now))
    return saved


async def detect_order_anomaly(
    repo: TradingRepository,
    *,
    account: Account,
    notional: Decimal,
    today: date,
    now: datetime,
    thresholds: AnomalyThresholds = DEFAULT_THRESHOLDS,
) -> AnomalyTrip | None:
    """按三条规则判本单；已暂停时不再重复判定（不重复投事件）。"""
    if await active_anomaly(repo, account.id or 0, today) is not None:
        return None
    orders_last_hour = await repo.count_orders_since(
        account.id or 0, now - timedelta(hours=1)
    )
    orders_today = await repo.count_orders_since(
        account.id or 0, combine_cn(today, time.min)
    )
    return detect_anomaly(
        notional=notional,
        orders_last_hour=orders_last_hour,
        orders_today=orders_today,
        thresholds=thresholds,
    )
