"""规则策略的意图计算纯函数（item 640 S2，设计 §4.4）。

与 `strategy/domain/rule_replay.py`（回放）和 S3 runner（实盘）共用：价格、手数、
卖出数量与保护参数只在这里算一次，保证回放与实盘同源、不读未来。

纯领域模块：只依赖 shared.kernel 交易规则与 `trading.domain.protection_pricing`。
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from app.shared.kernel.trading_rules import (
    Side,
    calc_fee,
    lot_rule,
)
from app.trading.domain.models import money
from app.trading.domain.protection_pricing import ratio_price

__all__ = [
    "align_lot",
    "plan_buy_qty",
    "plan_sell_qty",
    "ratio_price",
    "resolve_limit_price",
    "to_protect",
]


def align_lot(code: str, raw_qty: int) -> int:
    """按板块申报单位向下取整（不做小数股；与 636 `_align_lot` 同口径）。"""
    if raw_qty <= 0:
        return 0
    rule = lot_rule(code)
    if raw_qty < rule.min_lot:
        return 0
    return rule.min_lot + ((raw_qty - rule.min_lot) // rule.step) * rule.step


def resolve_limit_price(
    side: Side,
    ref_price: Decimal,
    offset_bps: Decimal | float,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
) -> Decimal:
    """按参考价与偏移 bps 算限价，并夹在涨跌停 `[limit_down, limit_up]` 内。

    买：`ref × (1 + bps/10000)`；卖：`ref × (1 - bps/10000)`；四舍五入到分。
    """
    offset = Decimal(str(offset_bps)) / Decimal(10000)
    if side is Side.BUY:
        raw = ref_price * (Decimal(1) + offset)
    else:
        raw = ref_price * (Decimal(1) - offset)
    price = money(raw)
    if limit_up is not None and price > limit_up:
        price = money(limit_up)
    if limit_down is not None and price < limit_down:
        price = money(limit_down)
    return price


def plan_buy_qty(
    equity: Decimal | None,
    price: Decimal,
    sizing_pct: Decimal | float,
    code: str,
    available_cash: Decimal,
) -> int:
    """按权益比例定仓并按可用资金（限价 + 预估费）逐手递减；与 636 `_submit` 同口径。"""
    if equity is None or equity <= 0 or price <= 0:
        return 0
    budget = money(equity * Decimal(str(sizing_pct)) / Decimal(100))
    raw_qty = int(budget / price)
    qty = align_lot(code, raw_qty)
    if qty <= 0:
        return 0
    lot = lot_rule(code)
    while qty > 0:
        amount = money(price * qty)
        if amount + calc_fee(Side.BUY, amount).total <= available_cash:
            break
        step = lot.step if qty > lot.min_lot else qty
        qty -= step
    return max(qty, 0)


def plan_sell_qty(attributed_qty: int, sellable_qty: int) -> int:
    """按归属数量与可卖数量（T+1）取小。"""
    return max(0, min(int(attributed_qty), int(sellable_qty)))


def _plain(value: Any) -> str:
    number = Decimal(str(value))
    if number == number.to_integral_value():
        return str(int(number))
    return format(number.normalize(), "f")


def to_protect(protect: Mapping[str, Any] | None, qty: int) -> dict[str, Any] | None:
    """把 spec.protect（正数百分比）转成买单 `protect` 参数；符号转换只在此一处。"""
    if not protect or qty <= 0:
        return None
    out: dict[str, Any] = {}
    stop = protect.get("stop_loss_pct")
    take = protect.get("take_profit_pct")
    if stop is not None:
        out["stop_loss_pct"] = f"-{_plain(abs(Decimal(str(stop))))}"
    if take is not None:
        out["take_profit_pct"] = _plain(abs(Decimal(str(take))))
    if not out:
        return None
    out["qty"] = int(qty)
    return out
