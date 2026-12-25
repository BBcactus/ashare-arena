"""保护触发价（OCO 止损/止盈）与策略意图共用的比例定价纯函数。

`ratio_price` 从 `trading/application/protection.py::_resolve_pct` 抽出（item 640 S2），
让 OCO 触发单、策略回放（`strategy/domain/rule_intent.py`）与守卫共享同一公式：
`round_price(cost_price × (1 + pct/100))`，`pct` 带符号（止损为负、止盈为正）。

纯领域模块：零框架依赖。
"""

from __future__ import annotations

from decimal import Decimal

from app.shared.kernel.trading_rules import round_price


def ratio_price(cost_price: Decimal, pct: Decimal) -> Decimal:
    """按成本价与带符号百分比算绝对价（四舍五入到分）。"""
    return round_price(cost_price * (Decimal(1) + pct / Decimal(100)))


__all__ = ["ratio_price"]
