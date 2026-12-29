"""事后反事实 / 归因计算（纯函数，不连库、不引依赖）。

**明确标注为事后视角（post_hoc）**：用的是决策日之后的行情，决策当时不可知；
与日志里的「当时理由/市场特征快照」分开放（`trade_journal` vs `trade_journal_review`）。

口径（`docs/trade-journal.md` §三）：
- 输入日线按 `trade_date` 升序；可选前复权 `adj_*`，但有关联成交价（真实成交价=原价）时
  一律用不复权原价，避免两种价格口径混算；
- 参考价：有关联成交 → 实际成交均价（`actual_fill`）；否则决策日之后的第一个交易日
  开盘价（`next_open`，假定只能次日开盘行动）；再没有 → `unknown`；
- 窗口：自参考日起最多 `horizon_days` 根日线（含参考日）；不足时 `status=partial`，
  一根都没有 → `status=unknown`；
- 百分比字段一律为百分点（5.0 = +5%，与 `journal_stats` / REST 口径一致）；缺失字段为
  `None` 并进 `unknown` 列表，**不当 0**；
- 交易决策的 MFE/MAE 是「参考价起算」的窗口内最大浮盈/最大浮亏，不预测未来。
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

#: 中国 A 股交易日时区（UTC+8，无夏令时；不依赖系统 tzdata）。
CN_TZ = timezone(timedelta(hours=8))

PERSPECTIVE_NOTE = "事后视角（post-hoc）：使用决策日之后的行情复盘，决策当时不可知"


def _num(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _round(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(value, digits)


def _ratio(new: float, base: float) -> float | None:
    if base == 0:
        return None
    return new / base - 1.0


def _to_cn_date(dt: datetime) -> date:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(CN_TZ).date()


def _bar_price(bar: dict[str, Any], field: str, *, adj: bool) -> float | None:
    if adj:
        value = _num(bar.get(f"adj_{field}"))
        if value is not None:
            return value
    return _num(bar.get(field))


def _has_complete_adj(bar: dict[str, Any]) -> bool:
    return all(_num(bar.get(f"adj_{f}")) is not None for f in ("open", "high", "low", "close"))


def compute_counterfactual(
    *,
    decision: str,
    decision_at: datetime,
    code: str | None,
    bars: list[dict[str, Any]] | None,
    actual_fill_price: float | None = None,
    actual_fill_date: date | None = None,
    horizon_days: int = 5,
    now: datetime | None = None,
) -> dict[str, Any]:
    """计算一条决策的事后反事实。

    `bars`：`{trade_date: date, open, high, low, close, adj_open?, adj_high?, adj_low?, adj_close?}`
    按 `trade_date` 升序（乱序会先排序）。返回字段见 `docs/trade-journal.md`。
    """
    computed_at = now or datetime.now(UTC)
    unknown: list[str] = []
    base: dict[str, Any] = {
        "perspective": "post_hoc",
        "note": PERSPECTIVE_NOTE,
        "decision": decision,
        "code": code,
        "decision_date": _to_cn_date(decision_at).isoformat(),
        "horizon_days": horizon_days,
        "price_basis": None,
        "reference_price": None,
        "reference_basis": None,
        "reference_date": None,
        "decision_day_close": None,
        "fill_vs_decision_close_pct": None,
        "window": {"start_date": None, "end_date": None, "bars": 0, "requested_bars": horizon_days},
        "max_favorable_excursion_pct": None,
        "max_adverse_excursion_pct": None,
        "end_close": None,
        "return_pct": None,
        "slippage_pct": None,
        "computed_at": computed_at.isoformat(),
    }
    if not code:
        base["status"] = "unknown"
        base["unknown"] = ["code_missing: 未提供股票代码，无法计算行情反事实"]
        return base

    clean_bars: list[dict[str, Any]] = []
    for bar in bars or []:
        td = bar.get("trade_date")
        if isinstance(td, datetime):
            td = td.date()
        if not isinstance(td, date):
            continue
        clean_bars.append({**bar, "trade_date": td})
    clean_bars.sort(key=lambda item: item["trade_date"])

    if not clean_bars:
        base["status"] = "unknown"
        base["unknown"] = ["bars_missing: 该股票没有可用日线行情，无法计算反事实"]
        return base

    decision_date = _to_cn_date(decision_at)
    same_day = next((b for b in clean_bars if b["trade_date"] == decision_date), None)
    raw_same_day_close = _num(same_day.get("close")) if same_day is not None else None
    base["decision_day_close"] = _round(raw_same_day_close)

    # 参考价与窗口：有真实成交价 → 以成交价为参考（不复权原价口径），否则次日开盘价。
    fill = _num(actual_fill_price)
    if fill is not None and fill > 0:
        use_adj = False
        ref_price: float | None = fill
        ref_basis = "actual_fill"
        ref_date = actual_fill_date if isinstance(actual_fill_date, date) else None
        if ref_date is None:
            after = [b for b in clean_bars if b["trade_date"] >= decision_date]
            ref_date = after[0]["trade_date"] if after else decision_date
        if raw_same_day_close:
            base["slippage_pct"] = _round((fill / raw_same_day_close - 1.0) * 100.0, 4)
            base["fill_vs_decision_close_pct"] = base["slippage_pct"]
    else:
        after = [b for b in clean_bars if b["trade_date"] > decision_date]
        if not after:
            base["status"] = "partial" if same_day is not None else "unknown"
            base["unknown"] = [
                "next_open_missing: 决策日之后还没有日线（未关联真实成交），无法计算反事实"
            ]
            return base
        first = after[0]
        use_adj = _has_complete_adj(first)
        ref_price = _bar_price(first, "open", adj=use_adj)
        ref_basis = "next_open"
        ref_date = first["trade_date"]
        if ref_price is None or ref_price <= 0:
            base["status"] = "unknown"
            base["unknown"] = ["reference_price_missing: 参考日开盘价缺失或非正"]
            return base

    price_basis = "adj" if use_adj else "raw"
    base["price_basis"] = price_basis
    base["reference_price"] = _round(ref_price)
    base["reference_basis"] = ref_basis
    base["reference_date"] = ref_date.isoformat()

    window_all = [b for b in clean_bars if b["trade_date"] >= ref_date]
    window = window_all[:horizon_days]
    if not window:
        base["status"] = "unknown"
        base["unknown"] = ["window_empty: 参考日之后没有行情"]
        return base

    # 窗口内某根 bar 复权列缺失则整体退回原价口径（不混口径）。
    if use_adj and not all(_has_complete_adj(b) for b in window):
        use_adj = False
        price_basis = "raw"
        base["price_basis"] = price_basis
        if ref_basis == "next_open" and window[0]["trade_date"] == ref_date:
            ref_price = _bar_price(window[0], "open", adj=False)
            base["reference_price"] = _round(ref_price)

    highs = [_bar_price(b, "high", adj=use_adj) for b in window]
    lows = [_bar_price(b, "low", adj=use_adj) for b in window]
    closes = [_bar_price(b, "close", adj=use_adj) for b in window]
    if ref_price is None or any(v is None for v in (*highs, *lows, *closes)):
        base["status"] = "unknown"
        base["unknown"] = ["window_price_missing: 窗口内日线价格字段缺失"]
        return base

    assert all(v is not None for v in (*highs, *lows, *closes))
    hi = max(v for v in highs if v is not None)
    lo = min(v for v in lows if v is not None)
    end_close = float(closes[-1])  # type: ignore[arg-type]

    mfe = _ratio(hi, ref_price)
    mae = _ratio(lo, ref_price)
    end_return = _ratio(end_close, ref_price)

    partial = len(window) < horizon_days
    base["window"] = {
        "start_date": window[0]["trade_date"].isoformat(),
        "end_date": window[-1]["trade_date"].isoformat(),
        "bars": len(window),
        "requested_bars": horizon_days,
    }
    base["max_favorable_excursion_pct"] = _round(_scale_pct(mfe))
    base["max_adverse_excursion_pct"] = _round(_scale_pct(mae))
    base["end_close"] = _round(end_close)
    base["return_pct"] = _round(_scale_pct(end_return))
    if partial:
        unknown.append(
            f"window_incomplete: 仅 {len(window)}/{horizon_days} 根日线，结果按现有行情计算"
        )
    base["status"] = "partial" if partial else "ok"
    base["unknown"] = unknown

    ratio = _scale_pct(end_return)
    if decision == "sell":
        # 卖出视角：若继续持有到窗口末的收益；avoided = 卖出躲掉的跌幅（正=卖对了）。
        base["continue_hold_return_pct"] = _round(ratio)
        base["avoided_pct"] = _round(-ratio) if ratio is not None else None
    elif decision == "watch":
        base["opportunity_return_pct"] = _round(ratio)
        base["would_have_gained"] = bool(ratio is not None and ratio > 0)
    else:  # buy / hold
        base["continue_hold_return_pct"] = _round(ratio)
    return base


def _scale_pct(ratio: float | None) -> float | None:
    """比例 → 百分数（0.05 → 5.0；前端/文档口径为「百分点」）。"""
    return None if ratio is None else ratio * 100.0


# ------------------------------------------------------------------ 真实成交派生


def position_from_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """按时间顺序用 FIFO 从成交流水推已实现盈亏 / 未平仓成本（纯函数）。

    `trades`：`{side: buy|sell, qty, price, fee, traded_at?}`。买入金额按 `price*qty+fee`
    计入成本，卖出净额 `price*qty-fee` 冲减；卖出数量超过可考持仓时，**超出部分不臆造
    成本**，记 `insufficient_history=True`，已实现盈亏仍只按可配对部分计。
    """
    ordered = sorted(
        trades,
        key=lambda t: (
            t.get("traded_at") is None,
            t.get("traded_at") or datetime.min.replace(tzinfo=UTC),
        ),
    )
    lots: list[list[float]] = []  # [qty, cost_per_share]
    realized = 0.0
    fees_total = 0.0
    buy_qty = 0
    sell_qty = 0
    insufficient = False
    for trade in ordered:
        side = trade.get("side")
        qty = int(trade.get("qty") or 0)
        price = float(trade.get("price") or 0.0)
        fee = float(trade.get("fee") or 0.0)
        if qty <= 0:
            continue
        fees_total += fee
        if side == "buy":
            buy_qty += qty
            per_share = (price * qty + fee) / qty
            lots.append([float(qty), per_share])
        elif side == "sell":
            sell_qty += qty
            remaining = qty
            cost_basis = 0.0
            matched = 0
            while remaining > 0 and lots:
                lot = lots[0]
                take = min(remaining, int(lot[0]))
                cost_basis += take * lot[1]
                lot[0] -= take
                remaining -= take
                matched += take
                if lot[0] <= 0:
                    lots.pop(0)
            if remaining > 0:
                insufficient = True
            sell_fee_alloc = fee * (matched / qty) if qty else 0.0
            realized += matched * price - sell_fee_alloc - cost_basis
    open_qty = int(sum(lot[0] for lot in lots))
    open_cost = float(sum(lot[0] * lot[1] for lot in lots))
    return {
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
        "open_qty": open_qty,
        "open_cost": round(open_cost, 4) if open_qty else 0.0,
        "open_avg_cost": round(open_cost / open_qty, 4) if open_qty else None,
        "realized_pnl": round(realized, 2) if (buy_qty or sell_qty) else None,
        "fees_total": round(fees_total, 2),
        "insufficient_history": insufficient,
    }


def trading_close_status(decision_at: datetime) -> str:
    """粗略标注决策发生在盘前/盘中/盘后（按自然时间，不含节假日日历）。"""
    cn = decision_at.astimezone(CN_TZ) if decision_at.tzinfo else decision_at.replace(tzinfo=CN_TZ)
    t = cn.timetz().replace(tzinfo=None)
    if t < time(9, 30):
        return "pre_open"
    if t <= time(15, 0):
        return "intraday"
    return "post_close"


__all__ = [
    "CN_TZ",
    "PERSPECTIVE_NOTE",
    "compute_counterfactual",
    "position_from_trades",
    "trading_close_status",
]
