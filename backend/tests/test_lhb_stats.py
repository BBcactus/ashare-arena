"""龙虎榜席位画像：纯函数口径 + 刷新链路（一次性库）。

纯函数部分不碰数据库，默认全跑；写库用例需要一次性 PG16，设
`ARENA_TEST_WRITE_DB=1` 才启用，避免误写共享开发库：
    $env:DATABASE_URL = "postgresql+asyncpg://.../ashare_arena_s5_test"
    $env:ARENA_TEST_WRITE_DB = "1"
    python -m pytest tests/test_lhb_stats.py -q
"""
from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.marketdata.application.lhb_stats import (
    alias_grade,
    alias_profile_tags,
    alias_profiles,
    seat_events_with_returns,
    seat_stats,
    seat_tags,
)
from app.marketdata.application.refresh_seat_stats import RefreshLhbSeatStats
from app.marketdata.domain.models import LhbSeatEvent, LhbSeatStatsRow
from app.marketdata.infrastructure.container import market_repo_scope

WRITE_DB = os.environ.get("ARENA_TEST_WRITE_DB") == "1"

D = Decimal


def _event(
    *, day: date, seat: str = "T9001", code: str = "000001", side: str = "buy",
    buy: str | None = "1000000", sell: str | None = None, seat_type: str = "normal",
) -> LhbSeatEvent:
    return LhbSeatEvent(
        trade_date=day,
        code=code,
        seat_code=seat,
        seat_name=f"测试席位{seat}",
        side=side,
        buy=None if buy is None else D(buy),
        sell=None if sell is None else D(sell),
        seat_type=seat_type,
    )


def _bars(
    days: Sequence[date], closes: Sequence[str], *, adj: bool = True
) -> dict[str, list[tuple[date, Decimal | None, Decimal | None]]]:
    rows = [(day, D(close), D(close) if adj else None) for day, close in zip(days, closes)]
    return {"000001": rows}


class TestSeatEventsWithReturns:
    def test_ret1_ret3_and_two_day_board(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = _bars(days, ["10.00", "11.00", "12.10", "13.31"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")
        # 次日 11.00 涨停、T+2 12.10 继续涨停 → 连板
        assert out.next_lianban is True

    def test_single_limit_is_not_lianban(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(3)]
        bars = _bars(days, ["10.00", "11.00", "10.50"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.next_lianban is False

    def test_missing_future_bars_stay_none(self) -> None:
        days = [date(2026, 11, 2)]
        bars = _bars(days, ["10.00"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None and out.ret3 is None and out.next_lianban is None

    def test_gem_board_uses_20_percent_limit(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(3)]
        bars = {
            "300001": [
                (days[0], D("10.00"), D("10.00")),
                (days[1], D("11.00"), D("11.00")),  # 主板口径算涨停，创业板不算
                (days[2], D("12.10"), D("12.10")),
            ]
        }
        event = _event(day=days[0], code="300001")
        [out] = seat_events_with_returns([event], bars)
        assert out.next_lianban is False

    def test_returns_fall_back_to_close_when_adj_close_is_null(self) -> None:
        """全库 adj_close 为 NULL 时仍要用 close 算出 T+1 / T+3。"""
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = _bars(days, ["10.00", "11.00", "12.10", "13.31"], adj=False)
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")

    def test_returns_use_adj_close_when_both_ends_have_it(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {
            "000001": [
                (days[0], D("10.00"), D("12.00")),
                (days[1], D("11.00"), D("12.60")),
                (days[2], D("12.10"), D("13.86")),
                (days[3], D("13.31"), D("15.25")),
            ]
        }
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        # 复权口径 12.00 → 12.60 / 15.25，不是 close 的 10.00 → 11.00 / 13.31
        assert out.ret1 == D("0.0500")
        assert out.ret3 == D("0.2708")

    def test_never_mixes_adj_close_with_raw_close(self) -> None:
        """回填到一半（基准日有 adj、后续日没有）时两端统一回退 close。"""
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {
            "000001": [
                (days[0], D("10.00"), D("9.00")),
                (days[1], D("11.00"), None),
                (days[2], D("12.10"), D("12.00")),
                (days[3], D("13.31"), None),
            ]
        }
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        # ret1 用 close（10.00 → 11.00）；ret3 也回退 close（10.00 → 13.31），
        # 不能出现 9.00 → 11.00 这种跨口径假收益
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")

    def test_returns_stay_none_without_usable_prices(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {"000001": [(day, None, None) for day in days]}
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None and out.ret3 is None

    def test_zero_base_price_stays_none(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(2)]
        bars = _bars(days, ["0.00", "11.00"], adj=False)
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None


class TestSeatTags:
    @pytest.mark.parametrize(
        ("ret1", "expected"),
        [("0.0160", True), ("0.0159", False)],
    )
    def test_premium_threshold(self, ret1: str, expected: bool) -> None:
        tags = seat_tags(n_buy=10, n_sell=1, ret1_mean=D(ret1), lianban_hit=D("0"), hhi=D("0"))
        assert ("高溢价" in tags) is expected

    def test_all_tags_in_fixed_order(self) -> None:
        tags = seat_tags(
            n_buy=10,
            n_sell=10,
            ret1_mean=D("0.02"),
            lianban_hit=D("0.12"),
            hhi=D("0.6"),
        )
        assert tags == ("高溢价", "高连板", "出货型", "单票型")

    @pytest.mark.parametrize(
        ("lianban", "expected"),
        [("0.1200", True), ("0.1199", False)],
    )
    def test_lianban_threshold(self, lianban: str, expected: bool) -> None:
        tags = seat_tags(
            n_buy=10,
            n_sell=1,
            ret1_mean=D("0"),
            lianban_hit=D(lianban),
            hhi=D("0"),
        )
        assert ("高连板" in tags) is expected

    def test_none_never_becomes_zero(self) -> None:
        assert seat_tags(
            n_buy=None, n_sell=None, ret1_mean=None, lianban_hit=None, hhi=None
        ) == ()


class TestSeatStats:
    def _events(self, seats: int, days: int = 10) -> list[LhbSeatEvent]:
        start = date(2026, 11, 2)
        out: list[LhbSeatEvent] = []
        for index in range(seats):
            for offset in range(days):
                out.append(
                    _event(
                        day=start + timedelta(days=offset),
                        seat=f"T{9000 + index}",
                        buy=str(1000000 + index * 100000),
                        sell=str(950000 + index * 100000),
                    )
                )
        return out

    def test_active_floor_and_grade_mix(self) -> None:
        events = self._events(20)
        rows = seat_stats(events, as_of=date(2026, 11, 13))
        assert len(rows) == 20
        grades = [row.grade for row in rows]
        # 分位切分：S 1 个、A 1 个、B 4~5 个，其余观察池
        assert grades.count("S") == 1
        assert grades.count("A") == 1
        assert 3 <= grades.count("B") <= 6

    def test_seats_below_min_buy_are_dropped(self) -> None:
        start = date(2026, 11, 2)
        thin = [
            _event(day=start + timedelta(days=i), seat="T7777") for i in range(7)
        ]
        assert seat_stats(thin, as_of=date(2026, 11, 13)) == []
        # 画像需要全量成员时按 min_buy=0 保留
        assert len(seat_stats(thin, as_of=date(2026, 11, 13), min_buy=0)) == 1

    def test_institution_seats_do_not_enter_grade_pool(self) -> None:
        start = date(2026, 11, 2)
        events = [
            _event(day=start + timedelta(days=i), seat="T8888", seat_type="inst")
            for i in range(10)
        ]
        assert seat_stats(events, as_of=date(2026, 11, 13)) == []


class TestAliasProfileTags:
    def test_keeps_manual_tags_and_dedupes(self) -> None:
        tags = alias_profile_tags(
            style="短线打板",
            existing_tags=("大资金", "江苏路", "大资金"),
            win1=D("0.60"),
            net_sum=D("-1"),
            gross=D("30000000000"),
            has_stats=True,
        )
        assert tags == ("打板", "短线", "江苏路", "高胜率", "大资金", "净卖出")

    def test_no_recent_trade(self) -> None:
        tags = alias_profile_tags(
            style=None,
            existing_tags=("净卖出",),
            win1=None,
            net_sum=None,
            gross=None,
            has_stats=False,
        )
        assert tags == ("无近期交易",)


class TestAliasGrade:
    @pytest.mark.parametrize(
        ("score", "expected"),
        [
            ("65", "A"),
            ("64.99", "B"),
            ("55", "B"),
            ("54.99", "C"),
            ("45", "C"),
            ("44.99", "D"),
            (None, None),
        ],
    )
    def test_absolute_cuts(self, score: str | None, expected: str | None) -> None:
        assert alias_grade(None if score is None else D(score)) == expected


class TestAliasProfiles:
    def test_alias_level_returns_are_weighted_by_member_buy_count(self) -> None:
        members = [
            {"alias": "测试游资", "seat_code": "S1", "style": "短线打板"},
            {"alias": "测试游资", "seat_code": "S2", "style": "短线打板"},
        ]
        stats = [
            LhbSeatStatsRow(
                seat_code="S1",
                as_of_date=date(2026, 11, 13),
                n_buy=10,
                n_sell=3,
                buy_sum=D("100"),
                sell_sum=D("10"),
                ret1_mean=D("0.0100"),
                ret3_mean=D("0.0200"),
                win1=D("0.4000"),
                lianban_hit=D("0.0000"),
            ),
            LhbSeatStatsRow(
                seat_code="S2",
                as_of_date=date(2026, 11, 13),
                n_buy=30,
                n_sell=5,
                buy_sum=D("300"),
                sell_sum=D("20"),
                ret1_mean=D("0.0300"),
                ret3_mean=D("0.0600"),
                win1=D("0.6000"),
                lianban_hit=D("0.1000"),
            ),
        ]
        rows = alias_profiles(
            members,
            stats,
            existing={
                "测试游资": {
                    "alias_type": "youzi",
                    "style": "短线打板",
                    "tags": ("高胜率", "人工标签"),
                }
            },
            as_of=date(2026, 11, 13),
        )

        assert len(rows) == 1
        row = rows[0]
        assert row.seat_count == 2
        assert (row.n_buy, row.n_sell) == (40, 8)
        # 按成员 n_buy 加权：(0.01*10 + 0.03*30) / 40 = 0.025
        assert row.ret1_mean == D("0.0250")
        assert row.ret3_mean == D("0.0500")
        assert row.win1 == D("0.5500")
        assert row.lianban_hit == D("0.0750")
        assert row.tags == ("打板", "短线", "人工标签", "高胜率")

    def test_alias_without_member_stats_keeps_row_without_numbers(self) -> None:
        rows = alias_profiles(
            [{"alias": "测试游资", "seat_code": "S1", "style": None}],
            [],
            existing={"测试游资": {"alias_type": "youzi", "style": None, "tags": ()}},
            as_of=date(2026, 11, 13),
        )
        assert len(rows) == 1
        assert rows[0].n_buy is None
        assert rows[0].ret1_mean is None
        assert rows[0].win1 is None
        assert rows[0].grade is None
        assert rows[0].tags == ("无近期交易",)


# --------------------------------------------------------------------------- #
# 一次性库：刷新幂等 + dry-run 不写 + 读侧取最新日期
# --------------------------------------------------------------------------- #

as_of = date(2026, 11, 13)
_event_days = [date(2026, 11, 2) + timedelta(days=i) for i in range(12)]
_bar_days = _event_days + [date(2026, 11, 16), date(2026, 11, 17)]
_fixture_code = "000001"
_seat_codes = ("T9001", "T9002")
_alias = "单元测试游资"


async def _cleanup() -> None:
    from app.marketdata.infrastructure.models import (
        KlineDaily,
        LhbAliasProfile,
        LhbAliasSeat,
        LhbSeat,
        LhbSeatAlias,
        LhbSeatStats,
    )
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        await session.execute(
            delete(LhbSeatStats).where(LhbSeatStats.seat_code.in_(_seat_codes))
        )
        await session.execute(delete(LhbSeat).where(LhbSeat.seat_code.in_(_seat_codes)))
        await session.execute(
            delete(KlineDaily).where(
                KlineDaily.code == _fixture_code,
                KlineDaily.trade_date >= _event_days[0],
                KlineDaily.trade_date <= _bar_days[-1],
            )
        )
        await session.execute(
            delete(LhbSeatAlias).where(LhbSeatAlias.alias == _alias)
        )
        await session.execute(delete(LhbAliasSeat).where(LhbAliasSeat.alias == _alias))
        await session.execute(
            delete(LhbAliasProfile).where(LhbAliasProfile.alias == _alias)
        )


async def _seed() -> None:
    from app.marketdata.infrastructure.models import (
        KlineDaily,
        LhbAliasProfile,
        LhbAliasSeat,
        LhbSeat,
        LhbSeatAlias,
    )
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        for trade_id, day in enumerate(_event_days):
            for seat in _seat_codes:
                session.add(
                    LhbSeat(
                        trade_date=day,
                        trade_id=f"s5-test-{trade_id}-{seat}",
                        side="buy",
                        rank=1,
                        code=_fixture_code,
                        seat_name=f"测试席位{seat}",
                        seat_code=seat,
                        seat_type="normal",
                        buy=D("10000000"),
                        sell=D("100000"),
                        net=D("9900000"),
                    )
                )
        # 收盘价连续涨停：用于验证收益与连板口径能落库
        for index, day in enumerate(_bar_days):
            close = D("10.00") * (D("1.10") ** index)
            session.add(
                KlineDaily(
                    code=_fixture_code,
                    trade_date=day,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    adj_close=close,
                    volume=D("1000000"),
                    amount=D("10000000"),
                    change_pct=D("10.00"),
                )
            )
        session.add(
            LhbSeatAlias(
                seat_code="T9001",
                alias=_alias,
                style="短线打板",
                confidence=D("1"),
                source="test",
                valid_from=date(2026, 1, 1),
            )
        )
        session.add(LhbAliasSeat(alias=_alias, seat_code="T9001", source="test", confidence=D("1")))
        session.add(
            LhbAliasProfile(
                alias=_alias,
                alias_type="youzi",
                style="短线打板",
                tags=["人工标签"],
                source="test",
            )
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.skipif(not WRITE_DB, reason="写库用例需要一次性库（ARENA_TEST_WRITE_DB=1）")
async def test_refresh_is_idempotent_and_dry_run_does_not_write() -> None:
    from app.marketdata.infrastructure.models import LhbAliasProfile, LhbSeatStats
    from app.shared.infra.db import session_scope

    await _cleanup()
    await _seed()
    try:
        refresh = RefreshLhbSeatStats(market_repo_scope)
        async with session_scope() as session:
            before = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()

        dry = await refresh.execute(as_of=as_of, write=False)
        assert dry.gap is None
        assert dry.fact["dry_run"] is True
        assert dry.fact["seats"] == 2
        async with session_scope() as session:
            after_dry = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()
            tags = (
                await session.execute(
                    select(LhbAliasProfile.tags).where(LhbAliasProfile.alias == _alias)
                )
            ).scalar_one()
        assert after_dry == before  # dry-run 一行都没写

        first = await refresh.execute(as_of=as_of, write=True)
        assert first.fact["stats_written"] == 2
        second = await refresh.execute(as_of=as_of, write=True)
        assert second.fact["stats_written"] == 2
        async with session_scope() as session:
            count = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()
            tags = (
                await session.execute(
                    select(LhbAliasProfile.tags).where(LhbAliasProfile.alias == _alias)
                )
            ).scalar_one()
        assert count == before + 2  # 跑两次行数不变
        assert "人工标签" in tags and "打板" in tags and "短线" in tags
        assert tags.count("大资金") <= 1

        # 读侧按 max(as_of_date) 取刚写入的评级/标签
        async with market_repo_scope() as repo:
            mapping = await repo.seat_grade_tags(["T9001", "T9002"])
        assert set(mapping) == {"T9001", "T9002"}
        assert mapping["T9001"]["grade"] in {"S", "A", "B", "观察池"}
    finally:
        await _cleanup()
