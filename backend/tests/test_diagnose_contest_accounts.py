"""比赛账户对账脚本的分类纯函数（item 108 P2-02 / 评审 P2-A 的收口口径）。

`scripts/diagnose_contest_accounts.py` 是「报名/结算没收口干净」的最后一道人工出口。
审计 P2-02 的形态——报名失败后留下的**无 entry、刚注资**的比赛账户——被单列为
`no_entry`，但**默认只报告**（评审 P2-A）：这个形态同时可能是「entry 写失败后留待
重试复用」的账户，收口会归档 (contest, agent) 唯一的比赛账户，重试报名被
`409 contest.account_archived` 拒绝。真正收口要显式 `--apply-no-entry`。

有交易痕迹或账上已无钱的「无报名账户」按 `orphan_entry` 只报告：前者更像报名行
被误删，后者没有可回收的资金。
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from scripts.diagnose_contest_accounts import (
    FIXABLE,
    OPT_IN_FIXABLE,
    ContestAccountRow,
    classify,
    fixable_rows,
)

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


def test_funded_account_without_entry_is_report_only() -> None:
    """P2-02 形态归 no_entry，但默认不收口：它也可能是重试复用行（评审 P2-A）。"""
    row = _row()
    assert classify(row) == "no_entry"
    assert "no_entry" not in FIXABLE
    assert "no_entry" in OPT_IN_FIXABLE
    assert fixable_rows([row]) == []
    assert fixable_rows([row], include_no_entry=True) == [row]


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
    """空账户（0 本金 0 现金）没有可回收资金，只报告。"""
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


def test_default_fixable_set_excludes_no_entry() -> None:
    """`--apply` 只收三类常规可修复；no_entry 必须显式 opt-in。"""
    assert FIXABLE == {"orphan_contest", "terminal_contest", "inactive_entry"}
    orphan = _row(contest_status=None)
    inactive = _row(entry_status="cancelled")
    stale = _row()
    rows = [orphan, inactive, stale]
    assert fixable_rows(rows) == [orphan, inactive]
    assert fixable_rows(rows, include_no_entry=True) == [orphan, inactive, stale]


async def test_apply_no_entry_without_apply_is_refused(monkeypatch) -> None:
    """单独给 `--apply-no-entry` 拒绝执行，且三个常规可修类一个都不收（评审 P3-1）。

    过去 `diagnose()` 的只读条件是 `not apply and not apply_no_entry`，只带
    `--apply-no-entry` 会直接进写路径，把 orphan_contest / terminal_contest /
    inactive_entry 也一并 release——想只看 no_entry 的操作员会误收其它账户。
    """
    from scripts import diagnose_contest_accounts as diag

    rows = [
        _row(contest_status=None),          # orphan_contest（可被 --apply 收口）
        _row(contest_status="cancelled"),   # terminal_contest
        _row(entry_status="cancelled"),     # inactive_entry
        _row(),                             # no_entry（opt-in 才收口）
    ]
    assert {classify(row) for row in rows} == {
        "orphan_contest", "terminal_contest", "inactive_entry", "no_entry",
    }

    released: list[bool] = []

    async def fake_apply_fixes(rows, *, include_no_entry=False):
        released.append(include_no_entry)
        return 0

    def fail_engine(url):  # pragma: no cover - 走到这里测试就失败了
        raise AssertionError("单独 --apply-no-entry 不应进入读库/写库路径")

    monkeypatch.setattr(diag, "apply_fixes", fake_apply_fixes)
    monkeypatch.setattr(diag, "create_async_engine", fail_engine)

    code = await diag.diagnose(apply=False, apply_no_entry=True)

    assert code == 2
    assert released == []  # 一个账户都没收（尤其那三个常规可修类）
