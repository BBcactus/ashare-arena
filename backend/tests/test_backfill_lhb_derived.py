"""`scripts/backfill_lhb_derived.py` 的纯单测：不连库，用假 session/repo 记录调用。

锁四件事：
- 日期窗口筛选（闭区间、升序、空窗口）；
- 不可还原/席位缺失/无 primary 的日期**跳过且不写库**（不能被改成「照写不误」把派生日
  删空——P11 复审 P2-1 的席位缺失真库版见 `test_lhb_derived_guard.py`）；
- dry-run 绝不写库（假 repo 记录调用；若把写库挪到 apply 判断之外，这里必红）；
- 退出码与计数差判据（候选日全跳过必须非 0；「库内/差值」按将写 vs 现有算）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal

from app.marketdata.domain.models import LhbDetail, LhbSeat
from app.shared.kernel.errors import DataUnavailable
from scripts.backfill_lhb_derived import (
    DayOutcome,
    compute_exit_code,
    diff_note,
    filter_days,
    recompute_day,
)

D = Decimal
DAY = date(2026, 12, 1)
OTHER = date(2026, 12, 2)
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def _seat(name: str, side: str, *, buy: str, sell: str, seat_type: str = "inst") -> LhbSeat:
    return LhbSeat(
        name=name,
        side=side,
        buy=D(buy),
        sell=D(sell),
        net=D(buy) - D(sell),
        seat_type=seat_type,
        seat_code="I1",
    )


def _detail(
    code: str,
    trade_id: str,
    *,
    is_primary: bool = True,
    seats_buy: tuple[LhbSeat, ...] = (),
    seats_sell: tuple[LhbSeat, ...] = (),
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name=f"测试{code}",
        trade_date=DAY,
        close_price=D("10.00"),
        change_pct=D("0.0500"),
        turnover_rate=D("0.0100"),
        accum_amount=D("100000000"),
        net_buy=D("6000000"),
        buy_inst=D(0),
        sell_inst=D(0),
        reason="日涨幅偏离值达 7%",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
        is_primary=is_primary,
        seats_buy=seats_buy,
        seats_sell=seats_sell,
    )


class FakeRepo:
    """记录 `replace_lhb_derived` / `commit` 调用，绝不碰真库。"""

    def __init__(self) -> None:
        self.replace_calls: list[dict] = []
        self.commits = 0

    async def replace_lhb_derived(
        self, trade_date, *, stock_stats, market_stat, orgs, ingested_at
    ) -> None:
        self.replace_calls.append(
            {
                "trade_date": trade_date,
                "stock_stats": stock_stats,
                "market_stat": market_stat,
                "orgs": orgs,
                "ingested_at": ingested_at,
            }
        )

    async def commit(self) -> None:
        self.commits += 1


def _scope(repo: FakeRepo):
    @asynccontextmanager
    async def open_repo():
        yield repo

    return open_repo


def _details_for(details: list[LhbDetail] | None = None, *, error: str | None = None):
    async def details_for(day: date) -> list[LhbDetail]:
        if error is not None:
            raise DataUnavailable(error)
        return list(details or [])

    return details_for


class TestFilterDays:
    def test_window_is_inclusive_on_both_ends(self) -> None:
        days = [OTHER, DAY, date(2026, 12, 3)]
        assert filter_days(days, since=DAY, until=OTHER) == [DAY, OTHER]

    def test_no_bounds_keeps_all_sorted(self) -> None:
        assert filter_days([OTHER, DAY]) == [DAY, OTHER]

    def test_empty_window_returns_empty(self) -> None:
        assert filter_days([DAY], since=date(2026, 11, 1), until=date(2026, 11, 30)) == []

    def test_none_days_survive_as_empty(self) -> None:
        assert filter_days([]) == []


class TestRecomputeDayDryRunNeverWrites:
    async def test_dry_run_computes_counts_without_touching_repo(self) -> None:
        repo = FakeRepo()
        sell_only = _detail(
            "600000",
            "T1",
            seats_sell=(_seat("机构专用", "sell", buy="0", sell="2000000"),),
        )

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([sell_only]),
            open_repo=_scope(repo),
            apply=False,
            ingested_at=NOW,
        )

        assert isinstance(outcome, DayOutcome)
        assert outcome.skipped is None
        # 行数按真实派生结果给（org 行存在证明 derive_lhb 跑了），但不写库
        assert outcome.stock == 1 and outcome.org == 1 and outcome.market
        assert repo.replace_calls == []
        assert repo.commits == 0
        assert not outcome.written


class TestRecomputeDayApply:
    async def test_apply_rewrites_day_with_fixed_sell_bucket(self) -> None:
        repo = FakeRepo()
        detail = _detail(
            "600000",
            "T1",
            seats_sell=(_seat("机构专用", "sell", buy="0", sell="2000000"),),
        )

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([detail]),
            open_repo=_scope(repo),
            apply=True,
            ingested_at=NOW,
        )

        assert outcome.written
        assert len(repo.replace_calls) == 1
        assert repo.commits == 1
        call = repo.replace_calls[0]
        assert call["trade_date"] == DAY
        [org] = call["orgs"]
        assert org.sell_amt == D("2000000")  # 卖出桶口径（P11 修复）随派生进入写参
        assert org.buy_amt == D(0)
        assert org.net_amt == D("-2000000")
        assert call["market_stat"] is not None
        assert call["ingested_at"] == NOW


class TestRecomputeDaySkips:
    async def test_data_unavailable_skips_without_write(self) -> None:
        repo = FakeRepo()

        outcome = await recompute_day(
            DAY,
            details_for=_details_for(error=f"本地库没有 {DAY.isoformat()} 龙虎榜数据"),
            open_repo=_scope(repo),
            apply=True,  # 即便 --apply，不可还原日也不能写
            ingested_at=NOW,
        )

        assert outcome.skipped is not None and "不可还原" in outcome.skipped
        assert repo.replace_calls == [] and repo.commits == 0

    async def test_no_details_skips_without_write(self) -> None:
        repo = FakeRepo()

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([]),
            open_repo=_scope(repo),
            apply=True,
            ingested_at=NOW,
        )

        assert outcome.skipped == "库里该日没有 lhb_record 行，无明细可派生"
        assert repo.replace_calls == []

    async def test_no_primary_details_skips_instead_of_emptying_day(self) -> None:
        """有明细、有席位但零 primary：派生三元组全空，整日替换=删空。必须跳过（同 SyncLhb 守卫）。

        席位刻意保留（P2-1 守卫后，无席位的日会先被「席位缺失」拦下，到不了本判据）。
        """
        repo = FakeRepo()
        non_primary = _detail(
            "600000",
            "T1",
            is_primary=False,
            seats_sell=(_seat("机构专用", "sell", buy="0", sell="100"),),
        )

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([non_primary]),
            open_repo=_scope(repo),
            apply=True,
            ingested_at=NOW,
        )

        assert outcome.skipped is not None and "is_primary" in outcome.skipped
        assert repo.replace_calls == []
        assert not outcome.written


class TestSeatsMissingGuard:
    """record 有行、席位总数为 0 的日必须跳过（P11 复审 P2-1，纯函数版）。

    旧实现只有「三元组全空」守卫：这种日 `orgs=[]` 而 `stats` 非空，会被整日替换，
    库里既有 `lhb_org` 删空、金额抹 NULL 还报成功。把守卫条件删掉/挪到写库之后，
    本类断言必红。真库版见 `test_lhb_derived_guard.py`。
    """

    async def test_details_without_seats_skip_and_never_write(self) -> None:
        repo = FakeRepo()
        no_seat_detail = _detail("600000", "T1")  # primary，但 seats_buy/seats_sell 全空

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([no_seat_detail]),
            open_repo=_scope(repo),
            apply=True,  # --apply 下也不许写
            ingested_at=NOW,
        )

        assert outcome.skipped is not None
        assert "席位缺失" in outcome.skipped and "record 1" in outcome.skipped
        assert repo.replace_calls == [] and repo.commits == 0
        assert outcome.records == 1 and outcome.seats == 0

    async def test_non_primary_rows_with_seats_still_count_as_seated(self) -> None:
        """判据看的是「明细有没有席位行」，与 primary 无关：零 primary 由下一条守卫拦。"""
        repo = FakeRepo()
        seated_non_primary = _detail(
            "600000", "T1", is_primary=False, seats_buy=(_seat("机构专用", "buy", buy="100", sell="0"),)
        )

        outcome = await recompute_day(
            DAY,
            details_for=_details_for([seated_non_primary]),
            open_repo=_scope(repo),
            apply=True,
            ingested_at=NOW,
        )

        # 走的是「没有任何 is_primary 记录」的跳过，而不是席位缺失
        assert outcome.skipped is not None and "is_primary" in outcome.skipped
        assert "席位缺失" not in outcome.skipped
        assert repo.replace_calls == []


class TestDiffNote:
    def test_zero_diff_reads_as_unchanged(self) -> None:
        assert diff_note(74, 74) == "（库内 74，+0）"

    def test_negative_diff(self) -> None:
        assert diff_note(0, 74) == "（库内 74，-74）"

    def test_positive_diff(self) -> None:
        assert diff_note(80, 74) == "（库内 74，+6）"


class TestComputeExitCode:
    def test_all_skipped_is_failure(self) -> None:
        # P2-1：候选日全被跳过还「成功退出」会把数据不完整伪装成正常完成。
        assert compute_exit_code(recomputed=0, total_days=5, failed=0) == 1

    def test_partial_skip_is_success(self) -> None:
        assert compute_exit_code(recomputed=4, total_days=5, failed=0) == 0

    def test_failed_day_is_failure(self) -> None:
        assert compute_exit_code(recomputed=3, total_days=5, failed=1) == 1

    def test_empty_window_is_noop_success(self) -> None:
        assert compute_exit_code(recomputed=0, total_days=0, failed=0) == 0
