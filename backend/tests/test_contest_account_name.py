"""item 378：比赛账户自动命名 `{赛事名}·YYYYMMDD-YYYYMMDD[·第N期]`。

为什么这些用例要卡得这么细：账户名是控制台上唯一的人读标识，方向错一步就会同时
毁掉三件事——排序（日期必须 `YYYYMMDD`）、可读（不能出现「周赛赛账户」）、唯一
（同赛事第二届不能和第 — 届同名）。截断规则也在这里钉死：**只截赛事名，日期区间
与期次后缀永不截**，否则超长赛事名会让不同赛期的账户撞名。
"""
from __future__ import annotations

from datetime import date

from app.competition.domain.account_name import (
    MAX_NAME,
    contest_account_name,
    with_period,
)

START = date(2026, 12, 1)
END = date(2026, 12, 8)


def test_name_is_contest_plus_date_span():
    assert contest_account_name("周赛", START, END) == "周赛·20261201-20261208"


def test_contest_name_with_sai_suffix_not_duplicated():
    """owner 原文是「{赛事名}赛账户」，但赛事名本身已含「赛」，不能拼成「周赛赛账户」。"""
    name = contest_account_name("周赛", START, END)
    assert "周赛赛" not in name
    assert "赛账户" not in name


def test_dates_are_sortable():
    early = contest_account_name("月赛", date(2026, 12, 1), date(2026, 12, 8))
    late = contest_account_name("月赛", date(2027, 1, 5), date(2027, 1, 12))
    assert early < late


def test_second_period_gets_suffix():
    assert contest_account_name("周赛", START, END, period=2) == "周赛·20261201-20261208·第2期"
    assert contest_account_name("周赛", START, END, period=1) == "周赛·20261201-20261208"


def test_whitespace_is_flattened():
    assert contest_account_name("  周 赛\n杯\t", START, END) == "周 赛 杯·20261201-20261208"


def test_long_contest_name_truncated_but_span_kept():
    name = contest_account_name("超长赛事名称" * 12, START, END)
    assert len(name) <= MAX_NAME
    assert name.endswith("20261201-20261208")
    assert name.startswith("超长赛事名称")


def test_truncation_keeps_at_least_one_char_of_contest_name():
    name = contest_account_name("秋季杯", START, END, period=12)
    assert len(name) <= MAX_NAME
    # 名称部分不为空：后缀和日期吃掉全部预算时，宁可只留 1 个字也能读
    assert name != name[len(name) - len("20261201-20261208·第12期") :]


def test_unicode_names_preserved():
    assert "中文" in contest_account_name("中文赛", START, END)


def test_with_period_appends_suffix():
    assert with_period("周赛·20261201-20261208", 2) == "周赛·20261201-20261208·第2期"
    assert with_period("周赛·20261201-20261208", 1) == "周赛·20261201-20261208"


def test_with_period_never_truncates_suffix():
    long_name = "赛" * 32
    out = with_period(long_name, 3)
    assert len(out) <= MAX_NAME
    assert out.endswith("·第3期")


def test_with_period_respects_existing_max_length():
    assert len(with_period("赛" * 40, 1)) == MAX_NAME


# ------------------------------------------------ adapter：建户时才知道是第几届


class _CountingRepo:
    """只回答「这场比赛的该 agent 已经建过几个户」。"""

    def __init__(self, existing: int) -> None:
        self.existing = existing

    async def count_contest_accounts(self, contest_id: int, agent_id: object) -> int:
        return self.existing


async def test_adapter_leaves_first_account_name_untouched():
    from app.competition.infrastructure.adapters import TradingAccountAdapter

    adapter = TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]
    base = contest_account_name("周赛", START, END)
    assert (
        await adapter._contest_account_name(_CountingRepo(0), 1, None, base)
        == base
    )


async def test_adapter_appends_period_for_later_account():
    """`(contest_id, owner_agent_id)` 唯一索引目前挡住了同一场比赛的第二个户，
    序号逻辑留作安全网：索引一旦放宽（例如按赛期分户），名字仍然唯一可读。"""
    from app.competition.infrastructure.adapters import TradingAccountAdapter

    adapter = TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]
    base = contest_account_name("周赛", START, END)
    assert (
        await adapter._contest_account_name(_CountingRepo(1), 1, None, base)
        == f"{base}·第2期"
    )


async def test_adapter_without_name_stays_unnamed():
    """非比赛来源的建户（个人账户）不受命名规则影响，空名照旧落空串。"""
    from app.competition.infrastructure.adapters import TradingAccountAdapter

    adapter = TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]
    assert await adapter._contest_account_name(_CountingRepo(3), 1, None, "") == ""
