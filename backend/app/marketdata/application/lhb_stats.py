"""龙虎榜派生统计：个股资金画像、营业部（机构）统计、全市场资金面。

口径（与龙头战法 `app/lhb.py` 一致，且遵守 `schema/018` 的硬规则）：
- **一条 TRADE_ID 一条记录，金额不可跨记录相加**：个股统计只看该股的主记录
  （`is_primary`），多日/多榜原因并存时其余记录只保留原样；
- 机构、北向、普通席位分桶净额各自求和，不互相抵消；
- 拿不到的分桶留 None，不写 0。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.marketdata.domain.models import (
    LhbDetail,
    LhbMarketStatRow,
    LhbOrgRow,
    LhbStockStatRow,
)

_RATIO = Decimal("0.0001")


def _sum(values) -> Decimal | None:
    total = Decimal(0)
    seen = False
    for value in values:
        if value is None:
            continue
        total += value
        seen = True
    return total if seen else None


def _ratio(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return (numerator / denominator).quantize(_RATIO, rounding=ROUND_HALF_UP)


def stock_stats(details: list[LhbDetail]) -> list[LhbStockStatRow]:
    """每只上榜股票一行（取主记录）。"""
    rows: list[LhbStockStatRow] = []
    for detail in details:
        if not detail.is_primary:
            continue
        seats = list(detail.seats_buy) + list(detail.seats_sell)
        inst_net = _sum(seat.net for seat in seats if seat.seat_type == "inst")
        north_net = _sum(seat.net for seat in seats if seat.seat_type == "north")
        normal_net = _sum(seat.net for seat in seats if seat.seat_type == "normal")
        buys = sorted(
            (seat for seat in detail.seats_buy if seat.buy is not None),
            key=lambda seat: seat.buy or Decimal(0),
            reverse=True,
        )
        total_buy = _sum(seat.buy for seat in detail.seats_buy)
        top5_buy = _sum(seat.buy for seat in buys[:5])
        seat_inst = _sum(seat.buy for seat in detail.seats_buy if seat.seat_type == "inst")
        gap = None
        if detail.buy_inst is not None and seat_inst is not None:
            gap = (detail.buy_inst - seat_inst).copy_abs()
        rows.append(
            LhbStockStatRow(
                code=detail.code,
                primary_trade_id=detail.trade_id,
                inst_net_amt=inst_net,
                inst_gap=gap,
                seat_inst_net_amt=inst_net,
                north_net_amt=north_net,
                active_net_amt=None,
                normal_net_amt=normal_net,
                top_buy_seat=buys[0].name if buys else None,
                concentration=_ratio(top5_buy, total_buy),
                seat_check="ok" if gap in (None, Decimal(0)) else "mismatch",
            )
        )
    return rows


def market_stat(details: list[LhbDetail], trade_date: date) -> LhbMarketStatRow | None:
    """全市场龙虎榜资金面（上榜家数、净买入、机构净额、资金状态）。"""
    primaries = [detail for detail in details if detail.is_primary]
    if not primaries:
        return None
    net_total = _sum(detail.net_buy for detail in primaries)
    inst_total = _sum(
        seat.net
        for detail in primaries
        for seat in list(detail.seats_buy) + list(detail.seats_sell)
        if seat.seat_type == "inst"
    )
    score = _ratio(inst_total, net_total)
    state = None
    if score is not None:
        if score >= Decimal("0.1"):
            state = "机构主导"
        elif score <= Decimal("-0.1"):
            state = "机构出货"
        else:
            state = "分歧"
    top = sorted(
        (detail for detail in primaries if detail.net_buy is not None),
        key=lambda detail: detail.net_buy or Decimal(0),
        reverse=True,
    )[:10]
    return LhbMarketStatRow(
        trade_date=trade_date,
        lhb_count=len({detail.code for detail in primaries}),
        record_count=len(details),
        net_amt=net_total,
        inst_net_amt=inst_total,
        active_net_amt=None,
        capital_score=score,
        capital_state=state,
        top_net=tuple(
            {
                "code": detail.code,
                "name": detail.name,
                "net_buy": str(detail.net_buy) if detail.net_buy is not None else None,
                "reason": detail.reason,
            }
            for detail in top
        ),
        metrics={
            "primary": len(primaries),
            "records": len(details),
            "seats": sum(len(detail.seats_buy) + len(detail.seats_sell) for detail in details),
        },
    )


def org_stats(details: list[LhbDetail]) -> list[LhbOrgRow]:
    """机构/北向营业部按席位名聚合（买卖次数、净额、占该股成交比留空）。"""
    buckets: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"buy": Decimal(0), "sell": Decimal(0), "buy_times": 0, "sell_times": 0}
    )
    for detail in details:
        if not detail.is_primary:
            continue
        for side, seats in (("buy", detail.seats_buy), ("sell", detail.seats_sell)):
            for seat in seats:
                if seat.seat_type not in ("inst", "north"):
                    continue
                key = (detail.code, seat.name)
                bucket = buckets[key]
                bucket[side] += seat.buy if seat.buy is not None else Decimal(0)
                bucket[f"{side}_times"] += 1
    rows: list[LhbOrgRow] = []
    for (code, seat_name), bucket in buckets.items():
        net = bucket["buy"] - bucket["sell"]
        rows.append(
            LhbOrgRow(
                code=code,
                explanation=seat_name,
                buy_amt=bucket["buy"],
                sell_amt=bucket["sell"],
                net_amt=net,
                ratio=None,
                buy_times=bucket["buy_times"],
                sell_times=bucket["sell_times"],
            )
        )
    return rows


def derive_lhb(
    details: list[LhbDetail], trade_date: date
) -> tuple[list[LhbStockStatRow], LhbMarketStatRow | None, list[LhbOrgRow]]:
    return stock_stats(details), market_stat(details, trade_date), org_stats(details)
