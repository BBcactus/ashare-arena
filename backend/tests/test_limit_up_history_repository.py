"""近 N 日涨停事实只读适配器（`SqlLimitUpHistoryMarket`）对真表的集成测试。

只插自己那几只票、用 2099 年的合成交易日（不碰真实行情），跑完删干净。
需要真库（`ARENA_TEST_DATABASE_URL`；conftest 有生产库闸门），连不上就 skip。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, text

from app.analysis.application.limit_up_history_query import LimitUpHistoryFacts
from app.analysis.infrastructure.limit_up_history_repository import (
    SqlLimitUpHistoryMarket,
)
from app.marketdata.infrastructure.models import (
    KlineDaily,
    MarketDataGap,
    Security,
    ZbPool,
    ZtPool,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ

D1, D2, D3, D4, D5, D6, D7 = (
    date(2099, 1, 5),
    date(2099, 1, 6),
    date(2099, 1, 7),
    date(2099, 1, 8),
    date(2099, 1, 12),
    date(2099, 1, 13),
    date(2099, 1, 14),
)
DATES = (D1, D2, D3, D4, D5, D6, D7)
#: 只在「当日 zt_pool 一行都没有」用例里请求，避免影响其它用例的窗口。
D8 = date(2099, 1, 15)
CLEAN_DATES = (*DATES, D8)
A = "600981"  # 封板 / 触板 / 停牌 / 个股缺口
B = "600982"  # 正常有 bar 的对照票
N = "600983"  # 窗口中途上市
X = "600984"  # 已退市，不应被猜成停牌
Y = "600985"  # 不在 securities 里
Z = "600986"  # 有 bar，但当日自己的涨停池采集有缺口
L = "600989"  # 只用来让当日 zt_pool 非空的市场填充票
RESOLVED = datetime(2099, 1, 10, 9, 0, tzinfo=CN_TZ)


def _bar(code: str, day: date) -> KlineDaily:
    return KlineDaily(
        code=code,
        trade_date=day,
        open=Decimal(10),
        high=Decimal(11),
        low=Decimal("9.8"),
        close=Decimal(10),
        volume=1_000_000,
        amount=Decimal(10_000_000),
        change_pct=Decimal("0.01"),
    )


def _gap(
    day: date, data_point: str, *, code: str = "", resolved: bool = False
) -> MarketDataGap:
    return MarketDataGap(
        trade_date=day,
        data_point=data_point,
        code=code,
        source="test",
        error_type="empty_result",
        first_seen_at=RESOLVED,
        last_seen_at=RESOLVED,
        resolved_at=RESOLVED if resolved else None,
    )


async def _seed(session) -> None:
    session.add_all(
        [
            Security(
                code=A, name="测试甲", market="主板", is_st=False, listed_date=date(2020, 1, 2)
            ),
            Security(
                code=B, name="测试乙", market="主板", is_st=False, listed_date=date(2020, 1, 2)
            ),
            Security(
                code=N, name="测试新股", market="创业板", is_st=False, listed_date=D4
            ),
            Security(
                code=X,
                name="测试退市",
                market="主板",
                is_st=False,
                listed_date=date(2020, 1, 2),
                status="delisted",
            ),
            Security(
                code=Z,
                name="测试池缺口",
                market="主板",
                is_st=False,
                listed_date=date(2020, 1, 2),
            ),
            _bar(A, D1),
            _bar(A, D2),
            _bar(B, D1),
            _bar(B, D2),
            _bar(B, D3),
            _bar(B, D5),
            _bar(B, D6),
            _bar(B, D7),
            _bar(N, D5),
            _bar(N, D6),
            _bar(N, D7),
            _bar(Z, D7),
            ZtPool(code=A, trade_date=D1, limit_days=1),
            # D2/D3/D6/D7 用市场填充票让当日 zt_pool 非空（没有别的票封板的样子）。
            ZtPool(code=L, trade_date=D2, limit_days=1),
            ZtPool(code=L, trade_date=D3, limit_days=1),
            ZtPool(code=L, trade_date=D6, limit_days=1),
            ZtPool(code=L, trade_date=D7, limit_days=1),
            ZbPool(code=A, trade_date=D2, open_times=2),
            # D5 涨停池失败当天仍有一行触板：这一行不能用来证明「收盘没封板」。
            ZbPool(code=A, trade_date=D5, open_times=1),
            # D8 没有 zt_pool 行但有一个 zb_pool 行：池子可能只采了一半，仍按缺数据。
            ZbPool(code=B, trade_date=D8, open_times=1),
            _bar(A, D8),
            # D4 全市场日线失败；D5 涨停池失败；D6 A 的日线个股缺口。
            _gap(D4, "kline"),
            _gap(D5, "pools"),
            _gap(D6, "kline", code=A),
            # 个股级涨停池缺口：有 bar 也不能说明当天没封板。
            _gap(D7, "pools", code=Z),
            # 已解决的旧缺口不能继续把当天判成缺失（D3 的 A 应是已知停牌）。
            _gap(D3, "kline", code=A, resolved=True),
        ]
    )


async def _cleanup(session) -> None:
    codes = (A, B, N, X, Y, Z, L)
    for model in (ZtPool, ZbPool, KlineDaily):
        await session.execute(
            delete(model).where(
                model.code.in_(codes), model.trade_date.in_(CLEAN_DATES)
            )
        )
    await session.execute(
        delete(MarketDataGap).where(
            MarketDataGap.trade_date.in_(CLEAN_DATES),
            MarketDataGap.code.in_((*codes, "")),
        )
    )
    await session.execute(delete(Security).where(Security.code.in_(codes)))


@pytest.fixture
async def seeded() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机没有测试库
        pytest.skip(f"需要真库（ARENA_TEST_DATABASE_URL）：{exc}")
    async with session_scope() as session:
        await _seed(session)
    try:
        yield
    finally:
        async with session_scope() as session:
            await _cleanup(session)


async def _load(codes: tuple[str, ...]) -> LimitUpHistoryFacts:
    async with session_scope() as session:
        return await SqlLimitUpHistoryMarket(session).load(codes, DATES)


async def test_seal_touch_and_gap_classification(seeded: None) -> None:
    facts = await _load((A, B))
    a = facts.facts[A]
    assert a[D1].sealed is True
    assert a[D2].touched is True
    assert a[D2].sealed is False
    # D3 有已解决缺口 → 不应判 missing；市场数据齐且该股无记录 = 既有停牌口径。
    assert a[D3].suspended is True
    assert a[D4].missing is True
    assert "全市场无日线" in (a[D4].gap or "")
    assert a[D5].missing is True
    assert "涨停池未采集" in (a[D5].gap or "")
    assert a[D5].touched is False  # 池子缺日的触板行不能当收盘事实
    assert a[D6].missing is True
    assert "该股当日" in (a[D6].gap or "")
    assert a[D7].suspended is True

    b = facts.facts[B]
    assert b[D1].has_bar is True
    assert b[D4].missing is True
    assert b[D5].missing is True
    assert b[D6].has_bar is True
    assert b[D7].has_bar is True
    assert facts.listed_dates[A] == date(2020, 1, 2)


async def test_pre_listing_days_have_no_fact_and_delisted_is_not_suspended(
    seeded: None,
) -> None:
    facts = await _load((N, X, Y))
    n = facts.facts[N]
    assert D1 not in n and D2 not in n and D3 not in n
    assert n[D4].missing is True and n[D5].missing is True
    assert n[D6].has_bar is True and n[D7].has_bar is True
    assert facts.listed_dates[N] == D4

    # 退市票没有记录时留空，不猜停牌；市场级缺日仍是 missing（与个股状态无关）。
    x = facts.facts[X]
    assert D6 not in x and D7 not in x
    assert not any(fact.suspended for fact in x.values())
    assert x[D4].missing is True and x[D5].missing is True
    # 未入主数据的代码同样留空（只有市场级缺日仍记 missing），且没有上市日期。
    y = facts.facts[Y]
    assert not any(fact.suspended for fact in y.values())
    assert set(y) == {D4, D5}
    assert facts.listed_dates[X] == date(2020, 1, 2)
    assert Y not in facts.listed_dates


async def test_every_requested_code_gets_a_bucket(seeded: None) -> None:
    facts = await _load((A, B, N, X, Y, Z))
    assert set(facts.facts) == {A, B, N, X, Y, Z}
    # 个股级涨停池缺口优先于「有 bar」：有成交不等于收盘没封板。
    z = facts.facts[Z]
    assert z[D7].missing is True
    assert "涨停池" in (z[D7].gap or "")


async def test_empty_zt_pool_day_is_unknown_even_with_bar_or_touch(
    seeded: None,
) -> None:
    """当日 zt_pool 一行都没有：分不清「零封板」与「只采到一半」，整日按缺数据。

    部分采集失败不会写 `pools` 缺口行（`SyncPools` 只要有一个池写入就返回 ok），
    所以 zb 有行也不能反推 zt 采到了。
    """
    async with session_scope() as session:
        loaded = await SqlLimitUpHistoryMarket(session).load(
            (A, B), (*DATES, D8)
        )
    a8 = loaded.facts[A][D8]
    b8 = loaded.facts[B][D8]
    assert a8.missing is True
    assert "涨停池无任何记录" in (a8.gap or "")
    assert b8.missing is True
    assert b8.touched is False


async def test_empty_request_does_not_touch_db() -> None:
    async with session_scope() as session:
        loaded = await SqlLimitUpHistoryMarket(session).load((), DATES)
    assert loaded.facts == {}
    assert loaded.listed_dates == {}
