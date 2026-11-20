"""盘中巡检的判定规则（纯函数，零依赖：不碰数据库、不碰网络、不碰框架）。

这里只回答「这条数据算不算异动、异动的 key 是什么」——**数字归工具**；至于要不要动手是 agent 的
事，所以规则要窄、要可解释、要幂等（同一标的同一天同一类异动只算一次）。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

#: 持仓浮亏触发的止损**提醒**线（提醒不是自动砍仓）
STOP_LOSS_PCT = Decimal("-0.07")
#: 持仓浮盈触发的止盈**提醒**线
TAKE_PROFIT_PCT = Decimal("0.10")
#: 板块涨幅达到该值算异动
SECTOR_SURGE_PCT = Decimal("0.03")
#: 一轮最多投几个板块，避免一次刷屏
MAX_SECTOR_EVENTS = 3


def dec(value: Any) -> Decimal:
    """宽容转 Decimal（上游有的字段是 str、有的是 float、有的缺）。"""
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


@dataclass(frozen=True, slots=True)
class Signal:
    """一条待发布事件：类型 + 主体 + 载荷 + 去重键。"""

    type: str
    subject_type: str
    subject_id: str
    payload: dict[str, Any]
    dedupe_key: str
    severity: int | None = None


def position_signals(
    positions: Iterable[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    day: date,
) -> tuple[list[Signal], list[str]]:
    """持仓 × 实时价 → 止损/止盈信号；返回 `(信号, 缺失列表)`。

    只认「有成本、有现价、成本 > 0」的持仓；拿不到价记 gap，**不当 0**。
    """
    signals: list[Signal] = []
    gaps: list[str] = []
    for pos in positions:
        code = str(pos.get("code") or "")
        if not code:
            continue
        quote = quotes.get(code)
        price = dec(quote.get("price")) if quote else Decimal(0)
        if price <= 0:
            gaps.append(f"{code}:quote.missing")
            continue
        cost = dec(pos.get("cost_price"))
        if cost <= 0:
            continue
        ret = (price - cost) / cost
        if ret <= STOP_LOSS_PCT:
            event_type, severity = "risk.stop_loss", 0
        elif ret >= TAKE_PROFIT_PCT:
            event_type, severity = "risk.take_profit", 1
        else:
            continue
        signals.append(
            Signal(
                type=event_type,
                subject_type="position",
                subject_id=code,
                payload={
                    "account_id": pos.get("account_id"),
                    "principal_id": pos.get("principal_id"),
                    "code": code,
                    "cost_price": str(cost),
                    "price": str(price),
                    "return_pct": str(ret.quantize(Decimal("0.000001"))),
                    "qty_total": pos.get("qty_total"),
                },
                dedupe_key=f"pulse:{event_type}:{day.isoformat()}:{code}",
                severity=severity,
            )
        )
    return signals, gaps


def pool_signals(
    stocks: Iterable[dict[str, Any]],
    day: date,
    *,
    kind: str,
) -> list[Signal]:
    """涨停池 / 炸板池 → 每只票一条信号（`kind` 决定事件类型与载荷字段）。"""
    if kind == "zt":
        event_type, severity, extra = "market.limit_up", None, ("board_count", "first_seal_time")
    elif kind == "zb":
        event_type, severity, extra = "market.break_board", 1, ("break_count",)
    else:
        raise ValueError(f"未知池类型：{kind}")
    signals: list[Signal] = []
    for stock in stocks:
        code = str(stock.get("code") or "")
        if not code:
            continue
        payload: dict[str, Any] = {
            "code": code,
            "name": stock.get("name"),
            "price": stock.get("price"),
            "change_pct": stock.get("change_pct"),
            "trade_date": day.isoformat(),
        }
        payload.update({key: stock.get(key) for key in extra})
        signals.append(
            Signal(
                type=event_type,
                subject_type="stock",
                subject_id=code,
                payload=payload,
                dedupe_key=f"pulse:{event_type}:{day.isoformat()}:{code}",
                severity=severity,
            )
        )
    return signals


def sector_signals(
    sectors: Iterable[dict[str, Any]],
    day: date,
    *,
    limit: int = MAX_SECTOR_EVENTS,
) -> list[Signal]:
    """板块资金流 → 涨幅达标的板块信号（按主力净流入降序取前 `limit` 个）。"""
    rows = [
        row
        for row in sectors
        if dec(row.get("change_pct")) >= SECTOR_SURGE_PCT and row.get("sector_code")
    ]
    rows.sort(key=lambda row: dec(row.get("net_inflow")), reverse=True)
    return [
        Signal(
            type="market.sector_surge",
            subject_type="sector",
            subject_id=str(row["sector_code"]),
            payload={
                "sector_code": row.get("sector_code"),
                "sector_name": row.get("sector_name"),
                "change_pct": row.get("change_pct"),
                "net_inflow": row.get("net_inflow"),
                "trade_date": day.isoformat(),
            },
            dedupe_key=f"pulse:market.sector_surge:{day.isoformat()}:{row['sector_code']}",
        )
        for row in rows[: max(0, limit)]
    ]
