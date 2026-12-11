"""比赛账户对账脚本的分类纯函数（item 108 P2-02 的运维侧兜底）。

`scripts/diagnose_contest_accounts.py` 是「报名/结算没收口干净」的最后一道人工出口。
审计 P2-02 的形态——报名扣费失败后留下的**无 entry、刚注资**的比赛账户——过去只被
归到 `orphan_entry`（只报告不修），运维要手工判断很久。现在把它单列一类并允许
`--apply` 收口：没有报名关系、没有成交与持仓、现金等于占用本金 = 注资没落地成报名，
回收只是把钱退回本金池，不会动到任何交易事实。

有成交痕迹的「无报名账户」仍按 `orphan_entry` 只报告：那种行更可能是报名被误删，
需要人工确认，不能让对账脚本替管理员决定。
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from scripts.diagnose_contest_accounts import FIXABLE, ContestAccountRow, classify

INITIAL = Decimal("100000.00")
#: 基线行结构（没有 `trade_count` 字段时按现有字段构造）：红要红在分类结果上，
#: 不是红在「用例引用了还不存在的列」。
_ROW_FIELDS = {field.name for field in dataclasses.fields(ContestAccountRow)}


def _row(**overrides) -> ContestAccountRow:
    base: dict = {
        "account_id": uuid4(),
        "contest_id": 7,
        "agent_id": uuid4(),
        "principal_id": uuid4(),
        "principal_kind": "agent",
        "principal_name": "alpha",
        "agent_name": "alpha",
        "owner_principal_id": uuid4(),
        "owner_name": "owner",
        "initial_capital": INITIAL,
        "cash": INITIAL,
        "frozen_cash": Decimal("0.00"),
        "position_count": 0,
        "trade_count": 0,
        "position_value": Decimal("0.00"),
        "position_cost": Decimal("0.00"),
        "active_bindings": 1,
        "contest_status": "running",
        "start_date": date(2026, 1, 1),
        # 远离 today：分类结果不随跑测日期漂移（entry 在赛 → ok）
        "end_date": date(2099, 1, 1),
        "settled_at": None,
        "entry_status": None,
    }
    base.update(overrides)
    return ContestAccountRow(
        **{key: value for key, value in base.items() if key in _ROW_FIELDS}
    )


def test_funded_account_without_entry_is_fixable() -> None:
    """P2-02 形态：注资成功但报名没建成 → 无 entry、未交易过，可 --apply 收口。"""
    row = _row()
    assert classify(row) == "no_entry"
    assert "no_entry" in FIXABLE


def test_account_without_entry_but_traded_stays_report_only() -> None:
    """有成交痕迹的无报名账户仍只报告（报名行可能被误删，需人工确认）。"""
    traded = _row(trade_count=3)
    assert classify(traded) == "orphan_entry"
    assert "orphan_entry" not in FIXABLE

    holding = _row(position_count=2, cash=Decimal("1000.00"))
    assert classify(holding) == "orphan_entry"

    spent = _row(cash=Decimal("50000.00"))  # 现金与占用本金对不上：钱动过
    assert classify(spent) == "orphan_entry"


def test_empty_account_without_entry_stays_report_only() -> None:
    """空账户（0 本金 0 现金）是报名重试的复用行，收口会挡住重试，只报告。"""
    empty = _row(initial_capital=Decimal("0.00"), cash=Decimal("0.00"))
    assert classify(empty) == "orphan_entry"
    assert "orphan_entry" not in FIXABLE


def test_terminal_contest_takes_precedence_over_no_entry() -> None:
    """赛事已结算/取消时仍按 terminal_contest 报（口径不变，别双报）。"""
    settled = _row(settled_at=datetime(2026, 12, 9, 15, 0))
    assert classify(settled) == "terminal_contest"
    cancelled = _row(contest_status="cancelled")
    assert classify(cancelled) == "terminal_contest"


def test_active_entry_account_is_ok() -> None:
    """正常在赛的账户不受影响。"""
    assert classify(_row(entry_status="active")) == "ok"
