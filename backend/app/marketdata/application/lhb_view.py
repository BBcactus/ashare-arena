"""龙虎榜展示口径：把「一条记录 + 前五席位」算成页面要的列。

口径（写进 UI 提示，别让读者以为是全市场口径）：
- 机构净额 = 官方统计 `buy_inst - sell_inst`（按上榜记录，不跨记录相加）；
- 北向净额 = 前五席位里 `seat_type="north"` 的净额合计，**只是前五席位口径**；
- 活跃席位（游资）净额 = 前五席位里属于活跃席位（`lhb_seat_stats` 评级 S/A/B）的净额合计；
- 普通 = 记录净额 − 机构 − 北向 − 活跃；残差可能包含未进前五的席位；
- 净占比 = 净额 / 当日成交额，成交额缺失或 ≤0 时留空（不当 0）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

ZERO = Decimal(0)


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else ZERO
    except Exception:  # noqa: BLE001 - 脏数据按 0 处理，但不改写原字段
        return ZERO


def _seat_sum(seats: list[dict], *, seat_type: str | None = None, active: set[str] | None = None) -> Decimal:
    total = ZERO
    for seat in seats:
        if seat_type is not None and seat.get("seat_type") != seat_type:
            continue
        if active is not None and seat.get("seat_code") not in active:
            continue
        total += _dec(seat.get("net"))
    return total


def _top_seat(seats: list[dict], *, field: str, aliases: dict[str, str]) -> dict | None:
    if not seats:
        return None
    best = max(seats, key=lambda seat: _dec(seat.get(field)))
    code = best.get("seat_code") or ""
    return {
        "name": best.get("name") or "",
        "seat_code": code or None,
        "seat_type": best.get("seat_type") or "normal",
        "alias": aliases.get(code) or None,
        "amount": str(_dec(best.get(field))),
    }


def enrich_lhb_rows(
    rows: list[dict],
    *,
    aliases: dict[str, str] | None = None,
    active: set[str] | None = None,
) -> list[dict]:
    """给 `/market/lhb/detail` 的每条记录补页面列；`rows` 是 `LhbDetail.to_payload()` 输出。"""
    aliases = aliases or {}
    active = active or set()
    result: list[dict] = []
    for row in rows:
        buy_seats = list(row.get("seats_buy") or [])
        sell_seats = list(row.get("seats_sell") or [])
        net = _dec(row.get("net_buy"))
        inst = _dec(row.get("buy_inst")) - _dec(row.get("sell_inst"))
        north = _seat_sum(buy_seats, seat_type="north") + _seat_sum(sell_seats, seat_type="north")
        active_net = _seat_sum(buy_seats, active=active) + _seat_sum(sell_seats, active=active)
        normal = net - inst - north - active_net
        accum = _dec(row.get("accum_amount"))
        ratio = (net / accum).quantize(Decimal("0.0001")) if accum > 0 else None
        seats_buy = [
            {**seat, "alias": aliases.get(seat.get("seat_code") or "")}
            for seat in buy_seats
        ]
        seats_sell = [
            {**seat, "alias": aliases.get(seat.get("seat_code") or "")}
            for seat in sell_seats
        ]
        result.append(
            {
                **row,
                "seats_buy": seats_buy,
                "seats_sell": seats_sell,
                "inst_net": str(inst),
                "north_net": str(north),
                "active_net": str(active_net),
                "normal_net": str(normal),
                "net_ratio": str(ratio) if ratio is not None else None,
                "top_buy": _top_seat(buy_seats, field="buy", aliases=aliases),
                "top_sell": _top_seat(sell_seats, field="sell", aliases=aliases),
            }
        )
    return result
