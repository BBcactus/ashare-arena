"""日权益快照的纯计算：净出入金口径 + 两种盈亏口径。

**为什么需要这一层**：`capital_account.day_start_equity` 只存「今天」，每天 09:20 被
覆盖（`trading/application/mandate.py:record_day_start_equity`），所以日与日之间的盈亏
事后算不出来。落一张 `account_equity_daily` 之后，日历要能同时回答两个问题：

- **含出入金**（`amount_net`）：账上实际变动 = 今日收盘权益 − 上一交易日收盘权益
- **剔除出入金**（`amount_ex_flow`）：只看交易本身 = 上者 − 当日净出入金

服务端只放纯函数，读写与调度在 application / infrastructure（`backend/CLAUDE.md` §1）。

口径（`docs/data-model.md` §账户权益快照）：
- `net_flow` **正 = 资金流入账户**（充值 / 比赛奖金 / 报名费退款），
  **负 = 资金流出账户**（提现 / 报名费 / 归档回流）。
- 买卖成交**不算**出入金：现金 ↔ 持仓是账户内部转换，权益不变。
- 百分比是 ratio（0.0123 = 1.23%），分母 = **上一交易日收盘权益**；分母 <= 0 时
  百分比无意义（例如账户清零），返回 `None`，绝不拿 0 当分母。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from app.trading.domain.models import LedgerType, money

# 资金进出账户的流水类型：这些才是「出入金」，买卖与手续费不是。
# `writeoff`（运维清零已归档账户）也算流出——钱不是亏掉的，算进净出入金才能让
# 日历的「剔除出入金盈亏」归零，否则清零当天会被记成 -100% 交易亏损（item 385）。
FLOW_LEDGER_TYPES: frozenset[str] = frozenset(
    {
        LedgerType.CAPITAL_IN,
        LedgerType.CAPITAL_OUT,
        LedgerType.CONTEST_ENTRY,
        LedgerType.CONTEST_PRIZE,
        LedgerType.CONTEST_REFUND,
        LedgerType.WRITEOFF,
    }
)

_RATIO_STEP = Decimal("0.000001")


def net_flow_of(entries: Iterable[tuple[str, Decimal]]) -> Decimal:
    """把 `(ledger_type, delta_cash)` 流水汇总成当日净出入金。

    `oms_ledger.delta_cash` 本身带符号（入账为正、出账为负），所以这里只做筛选求和，
    不再套一次正负号——重复取反会把方向弄反。
    """
    total = Decimal("0.00")
    for ledger_type, delta_cash in entries:
        if ledger_type in FLOW_LEDGER_TYPES:
            total += Decimal(delta_cash)
    return money(total)


@dataclass(frozen=True, slots=True)
class EquityDaily:
    """一天一行快照（写入模型）。`net_flow` 正=流入、负=流出（见模块文档）。"""

    account_id: UUID
    trade_date: date
    equity_close: Decimal
    cash_close: Decimal
    net_flow: Decimal


@dataclass(frozen=True, slots=True)
class PnlMeasures:
    """一天的两个盈亏口径。金额到分，比例为 ratio（除零时为 `None`）。"""

    amount_net: Decimal
    pct_net: Decimal | None
    amount_ex_flow: Decimal
    pct_ex_flow: Decimal | None


def pnl_measures(
    prev_equity: Decimal, equity_close: Decimal, net_flow: Decimal
) -> PnlMeasures:
    """`prev_equity` = 上一交易日收盘权益，`net_flow` = 当日至上一交易日之间的净出入金。"""
    prev = money(prev_equity)
    amount_net = money(equity_close) - prev
    amount_ex_flow = amount_net - money(net_flow)
    return PnlMeasures(
        amount_net=amount_net,
        pct_net=_ratio(amount_net, prev),
        amount_ex_flow=amount_ex_flow,
        pct_ex_flow=_ratio(amount_ex_flow, prev),
    )


def _ratio(amount: Decimal, base: Decimal) -> Decimal | None:
    if base <= 0:
        return None
    return (amount / base).quantize(_RATIO_STEP, rounding=ROUND_HALF_UP)


__all__ = [
    "FLOW_LEDGER_TYPES",
    "EquityDaily",
    "PnlMeasures",
    "net_flow_of",
    "pnl_measures",
]
