"""选股读适配器（`SqlScreenMarket`）对真表的集成测试。

写的是独立测试库（`ARENA_TEST_DATABASE_URL`，conftest 有生产库闸门），
只插自己那几只票、跑完删干净；库里有更新的行情数据时直接 skip——
`load()` 要求 `trade_date` 恰是窗口最新一天，混进真数据会让断言失真。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.analysis.application.screen_query import ScreenQuery
from app.analysis.infrastructure.screen_repository import SqlScreenMarket
from app.marketdata.infrastructure.models import (
    FactValuation,
    KlineDaily,
    SectorMember,
    SectorMeta,
    Security,
    StockFlow,
    StockStatusHistory,
    ZbPool,
    ZtPool,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument

TODAY = date(2019, 1, 9)
WINDOW = [TODAY - timedelta(days=offset) for offset in range(6, 0, -1)] + [TODAY]
A = "600951"
B = "600952"
_CN = timezone(timedelta(hours=8))


@pytest.fixture
async def market_rows() -> AsyncIterator[None]:
    async with session_scope() as session:
        latest = await session.scalar(select(func.max(KlineDaily.trade_date)))
        if latest is not None and latest > TODAY:
            pytest.skip("测试库里已有更新的行情数据，跨日断言会失真")
        _insert(session)
    try:
        yield
    finally:
        async with session_scope() as session:
            await _cleanup(session)


def _insert(session) -> None:
    session.add_all(
        [
            Security(
                code=A,
                name="测试股份",
                market="主板",
                is_st=False,
                listed_date=date(2010, 1, 4),
                float_shares=1_000_000_000,
            ),
            Security(code=B, name="ST测试", market="主板", is_st=False),
            StockStatusHistory(
                code=B,
                start_date=date(2018, 1, 1),
                end_date=date(2020, 1, 1),
                is_st=True,
                name="ST测试",
                source="manual",
                observed_at=datetime(2018, 1, 1, tzinfo=_CN),
            ),
            *[
                KlineDaily(
                    code=A,
                    trade_date=day,
                    open=Decimal(10),
                    high=Decimal(11),
                    low=Decimal("9.8"),
                    close=Decimal(10) + Decimal(index) / 10,
                    volume=1_000_000 + index * 100_000,
                    amount=Decimal(20000000),
                    change_pct=Decimal("0.10") if day == TODAY else Decimal("0.01"),
                )
                for index, day in enumerate(WINDOW)
            ],
            *[
                KlineDaily(
                    code=B,
                    trade_date=day,
                    open=Decimal(20),
                    high=Decimal(21),
                    low=Decimal("19.8"),
                    close=Decimal(20) + Decimal(index) / 10,
                    volume=500_000,
                    amount=Decimal(10000000),
                    change_pct=Decimal("-0.02"),
                )
                for index, day in enumerate(WINDOW)
            ],
            FactValuation(
                code=A,
                trade_date=TODAY,
                pe_ttm=Decimal(15),
                volume_ratio=Decimal("2.5"),
                total_cap=Decimal(5000000000),
                float_cap=Decimal(4000000000),
                as_of=datetime(2019, 1, 9, 15, 10, tzinfo=_CN),
            ),
            FactValuation(
                code=B,
                trade_date=TODAY,
                pe_ttm=Decimal(-50),
                volume_ratio=Decimal("0.8"),
                as_of=datetime(2019, 1, 9, 15, 10, tzinfo=_CN),
            ),
            StockFlow(code=A, trade_date=TODAY, main_net=Decimal(100000000)),
            ZtPool(
                code=A,
                trade_date=TODAY,
                limit_days=2,
                zt_stat="2连板",
                first_limit_time=datetime(2019, 1, 9, 9, 35, tzinfo=_CN),
                last_limit_time=datetime(2019, 1, 9, 14, 20, tzinfo=_CN),
                seal_amount=Decimal(10000000),
                seal_ratio=Decimal("0.002"),
            ),
            ZbPool(code=B, trade_date=TODAY, open_times=1),
            SectorMeta(board_code="801010", board_name="银行", kind="industry"),
            SectorMember(board_code="801010", code=A),
            SectorMeta(board_code="880001", board_name="微盘股", kind="concept"),
            SectorMember(board_code="880001", code=A),
            SectorMeta(board_code="880002", board_name="高送转", kind="concept"),
            SectorMember(board_code="880002", code=B),
        ]
    )


async def _cleanup(session) -> None:
    codes = (A, B)
    await session.execute(delete(SectorMember).where(SectorMember.code.in_(codes)))
    await session.execute(
        delete(SectorMeta).where(SectorMeta.board_code.in_(("801010", "880001", "880002")))
    )
    for model in (ZtPool, ZbPool, StockFlow, FactValuation, KlineDaily, StockStatusHistory):
        await session.execute(delete(model).where(model.code.in_(codes)))
    await session.execute(delete(Security).where(Security.code.in_(codes)))


async def test_screen_assembles_real_columns(market_rows: None) -> None:
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": TODAY.isoformat(),
                "where": {"and": [{"field": "is_st", "op": "=", "value": False}]},
                "order_by": [{"field": "volume_ratio", "dir": "desc"}],
                "include": [
                    "volume_ratio",
                    "pe_ttm",
                    "pb",
                    "main_net",
                    "industry",
                    "concept",
                    "concept_count",
                    "in_dynamic_sector",
                    "turnover_rate",
                    "is_limit_up",
                    "first_seal_time",
                    "board_count",
                    "amount",
                ],
            }
        )
    fact = result.to_dict()["fact"]
    assert fact["trade_date"] == TODAY.isoformat()
    assert fact["is_exact_date"] is True
    assert [item["code"] for item in fact["items"]] == [A]
    item = fact["items"][0]
    assert item["name"] == "测试股份"
    assert item["board"] == "main"
    assert item["volume_ratio"] == pytest.approx(2.5)
    assert item["pe_ttm"] == pytest.approx(15.0)
    assert item["main_net"] == pytest.approx(100_000_000.0)
    assert item["industry"] == "银行"
    assert item["concept"] == ["微盘股"]
    assert item["concept_count"] == 1
    assert item["in_dynamic_sector"] is True
    assert item["turnover_rate"] == pytest.approx(1_600_000 / 1_000_000_000)
    assert item["is_limit_up"] is True
    assert item["first_seal_time"] == "09:35:00"
    assert item["board_count"] == 2
    # 估值只采到 pe/量比时 pb 必须是 null 而不是 0
    assert item["pb"] is None
    assert item["missing"] == []


async def test_st_history_overrides_securities_flag(market_rows: None) -> None:
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": TODAY.isoformat(),
                "where": {"and": [{"field": "is_st", "op": "=", "value": True}]},
                "include": ["break_count", "concept"],
            }
        )
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == [B]
    assert fact["items"][0]["break_count"] == 1


async def test_missing_source_tables_degrade_to_unavailable(market_rows: None) -> None:
    """迁移没升到位、库里缺 fact_valuation 时，读适配要降级而不是抛 SQL 错误。"""

    async def no_optional_tables(self: SqlScreenMarket) -> set[str]:
        return set()

    original = SqlScreenMarket._existing_tables
    SqlScreenMarket._existing_tables = no_optional_tables  # type: ignore[method-assign]
    try:
        async with session_scope() as session:
            market = SqlScreenMarket(session)
            universe = await market.load(TODAY, is_exact_date=True)
            assert universe is not None
            row = next(item for item in universe.rows if item["code"] == A)
            assert row["volume_ratio"] is None
            assert row["board_count"] is None  # 表不存在 → null，而不是 0
            assert universe.availability["fact_valuation"] is False
            with pytest.raises(InvalidArgument) as caught:
                await ScreenQuery(market).execute(
                    {
                        "trade_date": TODAY.isoformat(),
                        "where": {"field": "volume_ratio", "op": ">", "value": 1},
                    }
                )
            assert caught.value.code == "screen.field_unavailable"
    finally:
        SqlScreenMarket._existing_tables = original  # type: ignore[method-assign]
