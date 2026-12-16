"""近 60 个已结束交易日涨停事实：纯判断 + 批量查询边界（A1–A12 中本片可验部分）。

对应 `docs/design/agent-proactive-memory.md` §7.6：
- A1/A2 窗口第 60/61 日边界
- A3 触板未封（seal 不算 / touch 才算，且分开命名）
- A4 已知停牌 vs 真缺数据
- A5 上市不足 60 个交易日
- A6 窗口按交易日历后移（周末/节假日不占窗口）
- A7 重新评估不复活旧命中（本片只验无状态判断）
- A10 拒绝 as_of 当日及以后的事实
- A11 不写死涨跌停百分比，只认日期级封板事实
- A12 筛选与买入前复核同输入同输出

A8/A9（卖出放行、直买/加仓都走 BUY）属于下单路径，本片没有接入口，不在此文件伪造。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryFacts,
    LimitUpHistoryRequest,
    completed_trading_days_before,
    trading_days_before,
)
from app.analysis.domain.limit_up_history import (
    MODE_SEAL,
    MODE_TOUCH,
    STATUS_COMPLETE_NO_HIT,
    STATUS_HIT,
    STATUS_UNKNOWN,
    DayFact,
    evaluate_limit_up_history,
)
from app.marketdata.domain.trading_days import HOLIDAYS, is_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

AS_OF = date(2026, 11, 24)
DATES = trading_days_before(AS_OF, 60)
LISTED_OLD = date(2020, 1, 2)


def _bars(dates: tuple[date, ...]) -> dict[date, DayFact]:
    return {day: DayFact(trade_date=day, has_bar=True) for day in dates}


def _evaluate(
    *,
    code: str = "600000",
    dates: tuple[date, ...] = DATES,
    facts: dict[date, DayFact] | None = None,
    listed_date: date | None = LISTED_OLD,
    mode: str = MODE_SEAL,
    min_times: int = 1,
    as_of: date = AS_OF,
):
    return evaluate_limit_up_history(
        code=code,
        as_of=as_of,
        dates=dates,
        facts=facts if facts is not None else _bars(dates),
        listed_date=listed_date,
        mode=mode,
        min_times=min_times,
    )


class FakeMarket:
    """记录调用参数的批量 port；不做任何逐票查询。"""

    def __init__(
        self,
        facts: dict[str, dict[date, DayFact]] | None = None,
        listed: dict[str, date | None] | None = None,
    ) -> None:
        self.facts = facts or {}
        self.listed = listed or {}
        self.calls: list[tuple[tuple[str, ...], tuple[date, ...]]] = []

    async def load(
        self, codes: tuple[str, ...], dates: tuple[date, ...]
    ) -> LimitUpHistoryFacts:
        self.calls.append((tuple(codes), tuple(dates)))
        allowed = set(dates)
        # 真适配器只落 requested dates；fake 也过滤，避免把窗口外的事实带进判断。
        facts = {
            code: {day: fact for day, fact in rows.items() if day in allowed}
            for code, rows in self.facts.items()
        }
        return LimitUpHistoryFacts(facts=facts, listed_dates=self.listed)


# ---------------------------------------------------------------- A1/A2 窗口边界


def test_window_is_60_trading_days_and_ends_before_as_of() -> None:
    assert len(DATES) == 60
    assert DATES[-1] == date(2026, 11, 23)
    assert DATES[0] == trading_days_before(AS_OF, 61)[1]
    assert all(day < AS_OF for day in DATES)


def test_a1_seal_on_60th_previous_day_hits() -> None:
    day = DATES[0]
    result = _evaluate(facts={**(_bars(DATES)), day: DayFact(trade_date=day, sealed=True)})
    assert result.status == STATUS_HIT
    assert result.hit_dates == (day,)
    assert result.window_start == day


def test_a2_seal_on_61st_previous_day_is_not_in_window() -> None:
    day_61 = trading_days_before(AS_OF, 61)[0]
    assert day_61 < DATES[0]
    # 61 日的事实连传都传不进来：只要不在窗口内就拒绝，而不是静默计入。
    with pytest.raises(InvalidArgument):
        _evaluate(
            facts={
                **_bars(DATES),
                day_61: DayFact(trade_date=day_61, sealed=True),
            }
        )
    # 窗口内全都不封板 → 完整无命中，不是 unknown。
    result = _evaluate()
    assert result.status == STATUS_COMPLETE_NO_HIT
    assert result.hit_dates == ()


def test_a2_only_61st_day_seal_via_service_is_no_hit() -> None:
    day_61 = trading_days_before(AS_OF, 61)[0]
    market = FakeMarket(
        facts={
            "600000": {
                day_61: DayFact(trade_date=day_61, sealed=True),
                **{day: DayFact(trade_date=day, has_bar=True) for day in DATES},
            }
        },
        listed={"600000": LISTED_OLD},
    )
    result = _run(market, LimitUpHistoryRequest(codes=("600000",), as_of=AS_OF))
    item = result.fact["items"][0]
    assert item["status"] == STATUS_COMPLETE_NO_HIT
    assert item["hit_dates"] == []
    # 服务只请求了 60 个日期，第 61 日根本没进查询窗口。
    assert market.calls[0][1] == DATES


# ---------------------------------------------------------------- A3 触板未封


def test_a3_touch_only_does_not_count_as_seal() -> None:
    touch_day = DATES[30]
    facts = _bars(DATES)
    facts[touch_day] = DayFact(trade_date=touch_day, touched=True)

    seal_result = _evaluate(facts=facts, mode=MODE_SEAL)
    assert seal_result.status == STATUS_COMPLETE_NO_HIT
    assert seal_result.touch_dates == (touch_day,)
    assert "触板未封不算" in (seal_result.reason or "")

    touch_result = _evaluate(facts=facts, mode=MODE_TOUCH)
    assert touch_result.status == STATUS_HIT
    assert touch_result.hit_dates == (touch_day,)
    assert touch_result.touch_dates == (touch_day,)
    assert touch_result.mode == MODE_TOUCH


# ---------------------------------------------------------------- A4 停牌 vs 缺数据


def test_a4_known_suspension_is_not_unknown_and_does_not_block_hit() -> None:
    seal_day = DATES[10]
    suspended_day = DATES[40]
    facts = _bars(DATES)
    facts[seal_day] = DayFact(trade_date=seal_day, sealed=True)
    facts[suspended_day] = DayFact(trade_date=suspended_day, suspended=True)

    result = _evaluate(facts=facts)
    assert result.status == STATUS_HIT
    assert result.hit_dates == (seal_day,)
    assert result.suspended_days == (suspended_day,)
    assert result.unknown_days == ()
    assert result.gap is None


def test_a4_missing_day_does_not_erase_a_complete_hit() -> None:
    seal_day = DATES[10]
    missing_day = DATES[40]
    facts = _bars(DATES)
    facts[seal_day] = DayFact(trade_date=seal_day, sealed=True)
    facts[missing_day] = DayFact(
        trade_date=missing_day, missing=True, gap="当日日线采集失败"
    )

    result = _evaluate(facts=facts)
    assert result.status == STATUS_HIT
    assert result.hit_dates == (seal_day,)
    assert result.unknown_days == (missing_day,)


def test_a4_missing_day_blocks_negative_conclusion() -> None:
    missing_day = DATES[40]
    facts = _bars(DATES)
    facts[missing_day] = DayFact(
        trade_date=missing_day, missing=True, gap="当日日线采集失败"
    )

    result = _evaluate(facts=facts)
    assert result.status == STATUS_UNKNOWN
    assert result.unknown_days == (missing_day,)
    assert "当日日线采集失败" in (result.gap or "")
    assert "不补 0" not in (result.gap or "")  # 缺数据只说资料不足，不臆造数值


def test_a4_no_fact_for_a_day_is_unknown() -> None:
    facts = _bars(DATES)
    facts.pop(DATES[20])
    result = _evaluate(facts=facts)
    assert result.status == STATUS_UNKNOWN
    assert result.unknown_days == (DATES[20],)


def test_a4_suspension_resolves_the_day_without_turning_it_into_a_hit() -> None:
    facts = _bars(DATES)
    for day in DATES[:5]:
        facts[day] = DayFact(trade_date=day, suspended=True)
    result = _evaluate(facts=facts)
    assert result.status == STATUS_COMPLETE_NO_HIT
    assert result.suspended_days == DATES[:5]
    assert result.unknown_days == ()
    assert "已知停牌" in (result.reason or "")


# ---------------------------------------------------------------- A5 上市不足


def test_a5_new_stock_without_seal_is_unknown_not_no_hit() -> None:
    listed = DATES[45]
    result = _evaluate(facts=_bars(DATES[45:]), listed_date=listed)
    assert result.status == STATUS_UNKNOWN
    assert result.insufficient_history is True
    assert result.unknown_days == ()  # 上市前不是「缺数据」
    assert "上市不足" in (result.gap or "")


def test_a5_new_stock_with_seal_is_hit_with_insufficient_flag() -> None:
    listed = DATES[55]
    seal_day = DATES[57]
    facts = _bars(DATES[55:])
    facts[seal_day] = DayFact(trade_date=seal_day, sealed=True)
    result = _evaluate(facts=facts, listed_date=listed)
    assert result.status == STATUS_HIT
    assert result.hit_dates == (seal_day,)
    assert result.insufficient_history is True
    assert result.unknown_days == ()
    assert "命中证据已完整" in (result.reason or "")


def test_a5_unknown_listed_date_is_unknown() -> None:
    result = _evaluate(listed_date=None)
    assert result.status == STATUS_UNKNOWN
    assert "没有上市日期" in (result.gap or "")


# ---------------------------------------------------------------- A6 交易日历 / 周末节假日


def test_a6_window_skips_weekends_and_holidays() -> None:
    # 2026 国庆：10-01、10-02、10-05..10-08 休市；10-09 周五复市。
    window = trading_days_before(date(2026, 10, 9), 3)
    assert window == (date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30))
    assert all(day not in HOLIDAYS and day.weekday() < 5 for day in window)


def test_a6_as_of_on_holiday_uses_last_completed_trading_day() -> None:
    assert trading_days_before(date(2026, 10, 8), 1) == (date(2026, 9, 30),)


def test_a6_next_trading_day_shifts_window_by_one() -> None:
    next_day = date(2026, 11, 25)
    shifted = trading_days_before(next_day, 60)
    assert shifted[:-1] == DATES[1:]
    assert shifted[-1] == AS_OF
    assert len(set(shifted) - set(DATES)) == 1


def test_a6_weekend_as_of_does_not_consume_window() -> None:
    # 2026-11-21 是周六；窗口右端应是周五 11-20，不是周六。
    window = trading_days_before(date(2026, 11, 21), 5)
    assert window[-1] == date(2026, 11, 20)
    assert all(is_trading_day(day) for day in window)


# ---------------------------------------------------------------- A7 重新评估不复活旧命中


def test_a7_reevaluation_is_stateless_and_does_not_resurrect_old_hit() -> None:
    seal_day = DATES[10]
    first = _evaluate(
        facts={
            **_bars(DATES),
            seal_day: DayFact(trade_date=seal_day, sealed=True),
        }
    )
    assert first.status == STATUS_HIT

    second = _evaluate(facts=_bars(DATES))
    assert second.status == STATUS_COMPLETE_NO_HIT
    assert second.hit_dates == ()


# ---------------------------------------------------------------- A10 未来数据


def test_a10_window_cannot_include_as_of() -> None:
    with pytest.raises(InvalidArgument):
        _evaluate(dates=(*DATES[1:], AS_OF))


def test_a10_fact_dated_as_of_is_rejected() -> None:
    with pytest.raises(InvalidArgument):
        _evaluate(
            facts={
                **_bars(DATES),
                AS_OF: DayFact(trade_date=AS_OF, sealed=True),
            }
        )


def test_a10_completed_window_switches_at_market_close() -> None:
    today = date(2026, 11, 24)
    tomorrow = date(2026, 11, 25)
    before_close = datetime(2026, 11, 24, 14, 59, tzinfo=CN_TZ)
    at_close = datetime(2026, 11, 24, 15, 0, tzinfo=CN_TZ)
    assert completed_trading_days_before(tomorrow, 3, now=before_close)[-1] == date(
        2026, 11, 23
    )
    assert completed_trading_days_before(tomorrow, 3, now=at_close)[-1] == today


async def test_a10_service_fetches_only_dates_before_as_of() -> None:
    market = FakeMarket(
        facts={"600000": _bars(DATES)}, listed={"600000": LISTED_OLD}
    )
    now = datetime(2026, 12, 1, 10, 0, tzinfo=CN_TZ)
    result = await EvaluateLimitUpHistory(market, now=lambda: now).execute(
        LimitUpHistoryRequest(codes=("600000",), as_of=AS_OF)
    )
    _, requested = market.calls[0]
    assert max(requested) < AS_OF
    assert requested == DATES
    assert result.gap is None


async def test_a10_pre_market_today_is_not_a_completed_day() -> None:
    # 盘前为下一交易日筛选：今天还没开盘，当然不算「已结束交易日」。
    today = date(2026, 11, 24)
    tomorrow = date(2026, 11, 25)
    window = trading_days_before(today, 60)
    facts = _bars(window)
    facts[today] = DayFact(trade_date=today, sealed=True)
    market = FakeMarket(facts={"600000": facts}, listed={"600000": LISTED_OLD})

    now = datetime(2026, 11, 24, 9, 0, tzinfo=CN_TZ)
    result = await EvaluateLimitUpHistory(market, now=lambda: now).execute(
        LimitUpHistoryRequest(codes=("600000",), as_of=tomorrow)
    )
    assert result.fact["window"]["end"] == "2026-11-23"
    assert result.fact["items"][0]["hit_dates"] == []
    assert today not in market.calls[0][1]


async def test_a10_intraday_today_seal_does_not_enter_window() -> None:
    # 盘后为下一交易日（11-25）筛选，但当前是 11-24 的盘中：今天还没收盘，
    # 即使数据库里已有「今天封板」的行，也不能算进 60 个已结束交易日。
    today = date(2026, 11, 24)
    tomorrow = date(2026, 11, 25)
    window = trading_days_before(today, 60)
    facts = _bars(window)
    facts[today] = DayFact(trade_date=today, sealed=True)
    market = FakeMarket(facts={"600000": facts}, listed={"600000": LISTED_OLD})

    now = datetime(2026, 11, 24, 10, 30, tzinfo=CN_TZ)
    result = await EvaluateLimitUpHistory(market, now=lambda: now).execute(
        LimitUpHistoryRequest(codes=("600000",), as_of=tomorrow)
    )
    item = result.fact["items"][0]
    assert item["status"] == STATUS_COMPLETE_NO_HIT
    assert item["hit_dates"] == []
    assert result.fact["window"]["end"] == "2026-11-23"
    assert today not in market.calls[0][1]


async def test_a10_after_close_today_is_final_for_tomorrow() -> None:
    today = date(2026, 11, 24)
    tomorrow = date(2026, 11, 25)
    window = trading_days_before(tomorrow, 60)
    facts = _bars(window)
    facts[today] = DayFact(trade_date=today, sealed=True)
    market = FakeMarket(facts={"600000": facts}, listed={"600000": LISTED_OLD})

    now = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
    result = await EvaluateLimitUpHistory(market, now=lambda: now).execute(
        LimitUpHistoryRequest(codes=("600000",), as_of=tomorrow)
    )
    item = result.fact["items"][0]
    assert item["status"] == STATUS_HIT
    assert item["hit_dates"] == [today.isoformat()]
    assert result.fact["window"]["end"] == today.isoformat()
    assert result.as_of == datetime(2026, 11, 24, 15, 30, tzinfo=CN_TZ)


# ---------------------------------------------------------------- A11 板块/ST 不写死百分比


@pytest.mark.parametrize(
    "code",
    ["600000", "000001", "300001", "301001", "688001", "689009", "830001", "920001"],
)
def test_a11_seal_fact_counts_for_all_boards_without_price_percentage(code: str) -> None:
    seal_day = DATES[10]
    facts = _bars(DATES)
    facts[seal_day] = DayFact(trade_date=seal_day, sealed=True)
    result = _evaluate(code=code, facts=facts)
    # 判断层没有板块/涨跌停百分比入参：封板事实由 zt_pool 的日期级口径承载。
    assert result.status == STATUS_HIT
    assert result.hit_dates == (seal_day,)


def test_a11_bar_without_pool_fact_is_not_inferred_as_limit_up() -> None:
    # 即使当天涨了 10%，只要没有 zt_pool 事实，就不能自己推成涨停。
    result = _evaluate(facts=_bars(DATES))
    assert result.status == STATUS_COMPLETE_NO_HIT


# ---------------------------------------------------------------- A12 同口径 + 批量


async def test_a12_screening_and_prebuy_get_identical_result() -> None:
    seal_day = DATES[10]
    facts = {
        "600000": {
            **{
                day: DayFact(trade_date=day, has_bar=True)
                for day in DATES
                if day != seal_day
            },
            seal_day: DayFact(trade_date=seal_day, sealed=True),
        }
    }
    market = FakeMarket(facts=facts, listed={"600000": LISTED_OLD})
    service = EvaluateLimitUpHistory(market)
    request = LimitUpHistoryRequest(codes=("600000",), as_of=AS_OF)

    screening = await service.execute(request)
    prebuy = await service.execute(request)

    assert screening.fact["items"] == prebuy.fact["items"]
    assert screening.fact["window"] == prebuy.fact["window"]
    assert market.calls[0] == market.calls[1]


async def test_a12_batch_and_single_have_same_item_shape() -> None:
    seal_day = DATES[10]
    facts = {
        "600000": {
            **{
                day: DayFact(trade_date=day, has_bar=True)
                for day in DATES
                if day != seal_day
            },
            seal_day: DayFact(trade_date=seal_day, sealed=True),
        },
        "600001": _bars(DATES),
    }
    market = FakeMarket(
        facts=facts,
        listed={"600000": LISTED_OLD, "600001": LISTED_OLD},
    )
    service = EvaluateLimitUpHistory(market)

    batch = await service.execute(
        LimitUpHistoryRequest(codes=("600000", "600001"), as_of=AS_OF)
    )
    single = await service.execute(
        LimitUpHistoryRequest(codes=("600000",), as_of=AS_OF)
    )
    batch_item = next(i for i in batch.fact["items"] if i["code"] == "600000")
    assert batch_item == single.fact["items"][0]
    assert batch.fact["counts"] == {
        STATUS_HIT: 1,
        STATUS_COMPLETE_NO_HIT: 1,
        STATUS_UNKNOWN: 0,
    }
    # 批量只发一次 port 调用，绝不逐候选查库。
    assert len(market.calls) == 2
    assert market.calls[0][0] == ("600000", "600001")


async def test_a12_unknown_does_not_block_other_codes() -> None:
    market = FakeMarket(
        facts={
            "600000": _bars(DATES),
            "600001": {
                **{
                    day: DayFact(trade_date=day, has_bar=True)
                    for day in DATES
                    if day != DATES[5]
                },
                DATES[5]: DayFact(
                    trade_date=DATES[5], missing=True, gap="当日涨停池未采集"
                ),
            },
        },
        listed={"600000": LISTED_OLD, "600001": LISTED_OLD},
    )
    result = await EvaluateLimitUpHistory(market).execute(
        LimitUpHistoryRequest(codes=("600000", "600001"), as_of=AS_OF)
    )
    assert result.gap is not None
    assert "1/2" in result.gap
    statuses = {item["code"]: item["status"] for item in result.fact["items"]}
    assert statuses == {
        "600000": STATUS_COMPLETE_NO_HIT,
        "600001": STATUS_UNKNOWN,
    }


# ---------------------------------------------------------------- 参数校验


async def test_min_times_requires_that_many_hits() -> None:
    seal_days = (DATES[10], DATES[20])
    facts = _bars(DATES)
    for day in seal_days:
        facts[day] = DayFact(trade_date=day, sealed=True)

    assert _evaluate(facts=facts, min_times=2).status == STATUS_HIT
    assert _evaluate(facts=facts, min_times=3).status == STATUS_COMPLETE_NO_HIT


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "close"},
        {"min_times": 0},
        {"min_times": 61},
    ],
)
def test_invalid_options_are_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgument):
        _evaluate(**kwargs)


@pytest.mark.parametrize("count", [0, 251])
def test_window_size_is_bounded(count: int) -> None:
    with pytest.raises(InvalidArgument):
        trading_days_before(AS_OF, count)


async def test_empty_codes_are_rejected() -> None:
    with pytest.raises(InvalidArgument):
        await EvaluateLimitUpHistory(FakeMarket()).execute(
            LimitUpHistoryRequest(codes=(), as_of=AS_OF)
        )


async def test_code_dedupe_preserves_order() -> None:
    market = FakeMarket(
        facts={"600000": _bars(DATES)}, listed={"600000": LISTED_OLD}
    )
    await EvaluateLimitUpHistory(market).execute(
        LimitUpHistoryRequest(codes=("600000,600001", "600000"), as_of=AS_OF)
    )
    assert market.calls[0][0] == ("600000", "600001")


def _run(market: FakeMarket, request: LimitUpHistoryRequest):
    import asyncio

    return asyncio.run(EvaluateLimitUpHistory(market).execute(request))
