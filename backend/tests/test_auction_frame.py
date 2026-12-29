"""`auction_frame`（集合竞价过程帧）S1：ORM 形状 + 仓储 upsert/search + 缺口口径。

为什么要真库：`upsert_frames` 的幂等靠 `ON CONFLICT (code, trade_date, captured_at)
DO UPDATE ... WHERE 业务列 IS DISTINCT FROM`，假仓储永远测不出「PK 冲突怎么写、
`NULL` 是不是落成 NULL、`numeric(7,4)` 会不会把比例截断」——这些只有 Postgres 说了算。

本表**只读**：matcher / 风控不读它，所以这里不测撮合链路，只测「写进去读出来一致」。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.marketdata.domain.models import AuctionFrame
from app.marketdata.infrastructure.models import AuctionFrame as AuctionFrameRow
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

#: 本文件所有真库用例共用的交易日与证券代码；`_cleanup` 按 code 清干净。
TRADE_DATE = date(2026, 12, 9)
CODES = ("600000", "000001", "300750")


def _frame(
    code: str = "600000",
    *,
    hour: int = 9,
    minute: int = 20,
    second: int = 0,
    **kwargs,
) -> AuctionFrame:
    return AuctionFrame(
        code=code,
        trade_date=TRADE_DATE,
        captured_at=datetime(2026, 12, 9, hour, minute, second, tzinfo=UTC),
        **kwargs,
    )


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(delete(AuctionFrameRow).where(AuctionFrameRow.code.in_(CODES)))


def _db_loop(func):
    """真库用例统一挂 session 级事件循环（engine 是进程内单例）。"""
    return pytest.mark.asyncio(loop_scope="session")(func)


def test_table_shape_matches_design_spec() -> None:
    """列名/类型/可空/主键/索引与 `docs/design/auction-process-capture.md` §4.1 逐字对齐。"""
    table = AuctionFrameRow.__table__
    assert table.name == "auction_frame"
    assert [column.name for column in table.primary_key.columns] == [
        "code",
        "trade_date",
        "captured_at",
    ]
    # 时序表用自然复合主键，不加自增 id（backend/CLAUDE.md 惯例）
    assert "id" not in table.columns

    assert table.c.code.nullable is False
    assert table.c.trade_date.nullable is False
    assert table.c.captured_at.nullable is False
    assert table.c.ingested_at.nullable is False
    for nullable in (
        "source_ts",
        "match_price",
        "match_volume",
        "match_amount",
        "unmatched_volume",
        "unmatched_side",
        "bid1_price",
        "bid1_volume",
        "ask1_price",
        "ask1_volume",
        "prev_close",
        "change_pct",
        "source",
    ):
        assert table.c[nullable].nullable is True, nullable

    assert (table.c.match_price.type.precision, table.c.match_price.type.scale) == (10, 3)
    assert (table.c.prev_close.type.precision, table.c.prev_close.type.scale) == (10, 3)
    assert (table.c.bid1_price.type.precision, table.c.bid1_price.type.scale) == (10, 3)
    assert (table.c.ask1_price.type.precision, table.c.ask1_price.type.scale) == (10, 3)
    assert (table.c.match_amount.type.precision, table.c.match_amount.type.scale) == (18, 2)
    assert (table.c.change_pct.type.precision, table.c.change_pct.type.scale) == (7, 4)
    # 数量单位是股，整型
    for volume in ("match_volume", "unmatched_volume", "bid1_volume", "ask1_volume"):
        assert table.c[volume].type.python_type is int, volume

    assert "ix_auction_frame_date_time" in {index.name for index in table.indexes}


def test_domain_defaults_are_none_not_zero() -> None:
    """领域实体缺省全 `None`：拿不到就留空，不伪造 0（铁律）。"""
    frame = _frame()
    assert frame.match_price is None
    assert frame.match_volume is None
    assert frame.unmatched_volume is None
    assert frame.unmatched_side is None
    assert frame.change_pct is None


@_db_loop
async def test_upsert_frames_is_idempotent() -> None:
    """同 PK 二次写不新增行：第二次原样写回 rowcount=0，行数不变。"""
    ingested = datetime(2026, 12, 9, 9, 20, 1, tzinfo=UTC)
    rows = [
        _frame("600000", match_price=Decimal("10.500"), match_volume=1200, change_pct=Decimal("0.0500")),
        _frame("000001", match_price=Decimal("8.010"), match_volume=300, change_pct=Decimal("-0.0125")),
    ]
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            assert await repo.upsert_frames(rows, ingested_at=ingested) == 2

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            assert await repo.upsert_frames(rows, ingested_at=ingested) == 0

            count = await session.scalar(
                select(func.count()).select_from(AuctionFrameRow).where(
                    AuctionFrameRow.trade_date == TRADE_DATE
                )
            )
            assert count == 2
    finally:
        await _cleanup()


@_db_loop
async def test_upsert_frames_updates_changed_columns_in_place() -> None:
    """同 PK 业务列变了才更新（不新增行），价格/量额/比例都要读回新值。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_frames(
                [_frame(match_price=Decimal("10.500"), match_volume=1200)],
                ingested_at=datetime(2026, 12, 9, 9, 20, 1, tzinfo=UTC),
            )

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            updated = await repo.upsert_frames(
                [
                    _frame(
                        match_price=Decimal("10.780"),
                        match_volume=4500,
                        match_amount=Decimal("4851000.00"),
                        change_pct=Decimal("0.0999"),
                    )
                ],
                ingested_at=datetime(2026, 12, 9, 9, 20, 21, tzinfo=UTC),
            )
            assert updated == 1

            row = await session.scalar(
                select(AuctionFrameRow).where(AuctionFrameRow.code == "600000")
            )
            assert row is not None
            assert row.match_price == Decimal("10.780")
            assert row.match_volume == 4500
            assert row.match_amount == Decimal("4851000.00")
            assert row.change_pct == Decimal("0.0999")
    finally:
        await _cleanup()


@_db_loop
async def test_missing_values_are_null_not_zero() -> None:
    """拿不到的字段落 NULL：`unmatched_volume/side`、盘口、源时间戳都不许写 0。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_frames(
                [_frame(match_price=Decimal("10.500"))],
                ingested_at=datetime(2026, 12, 9, 9, 20, 1, tzinfo=UTC),
            )

        async with session_scope() as session:
            row = await session.scalar(
                select(AuctionFrameRow).where(AuctionFrameRow.code == "600000")
            )
            assert row is not None
            assert row.match_volume is None
            assert row.match_amount is None
            assert row.unmatched_volume is None
            assert row.unmatched_side is None
            assert row.bid1_price is None
            assert row.bid1_volume is None
            assert row.ask1_price is None
            assert row.ask1_volume is None
            assert row.prev_close is None
            assert row.change_pct is None
            assert row.source is None
            assert row.source_ts is None
    finally:
        await _cleanup()


@_db_loop
async def test_change_pct_keeps_ratio_precision() -> None:
    """比例口径 +9.99% → 0.0999，`numeric(7,4)` 不截断成 0.1。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_frames(
                [_frame(change_pct=Decimal("0.0999"))],
                ingested_at=datetime(2026, 12, 9, 9, 20, 1, tzinfo=UTC),
            )

        async with session_scope() as session:
            value = await session.scalar(
                select(AuctionFrameRow.change_pct).where(AuctionFrameRow.code == "600000")
            )
            assert value == Decimal("0.0999")
            assert value != Decimal("0.1")
    finally:
        await _cleanup()


@_db_loop
async def test_search_frames_by_code_returns_ascending_series() -> None:
    """按 `code + trade_date` 取序列，按 `captured_at` 升序。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_frames(
                [
                    _frame("600000", hour=9, minute=22, match_price=Decimal("10.600")),
                    _frame("600000", hour=9, minute=20, match_price=Decimal("10.500")),
                    _frame("600000", hour=9, minute=21, match_price=Decimal("10.550")),
                    # 别的票不该被 code 过滤带出来
                    _frame("000001", hour=9, minute=20, match_price=Decimal("8.010")),
                ],
                ingested_at=datetime(2026, 12, 9, 9, 22, 1, tzinfo=UTC),
            )

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            frames = await repo.search_frames(trade_date=TRADE_DATE, code="600000")

        assert [frame["captured_at"].minute for frame in frames] == [20, 21, 22]
        assert [frame["match_price"] for frame in frames] == [
            Decimal("10.500"),
            Decimal("10.550"),
            Decimal("10.600"),
        ]
        assert {frame["code"] for frame in frames} == {"600000"}
    finally:
        await _cleanup()


@_db_loop
async def test_search_frames_by_time_range_spans_codes() -> None:
    """`trade_date + captured_at` 时间范围：不限 code 时取全市场，两端都含。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_frames(
                [
                    _frame("600000", hour=9, minute=15),
                    _frame("000001", hour=9, minute=20),
                    _frame("300750", hour=9, minute=20, second=20),
                    _frame("600000", hour=9, minute=25),
                ],
                ingested_at=datetime(2026, 12, 9, 9, 25, 1, tzinfo=UTC),
            )

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            frames = await repo.search_frames(
                trade_date=TRADE_DATE,
                start_at=datetime(2026, 12, 9, 9, 20, tzinfo=UTC),
                end_at=datetime(2026, 12, 9, 9, 20, 20, tzinfo=UTC),
            )

        assert [(frame["code"], frame["captured_at"].second) for frame in frames] == [
            ("000001", 0),
            ("300750", 20),
        ]
    finally:
        await _cleanup()


@_db_loop
async def test_upsert_frames_skips_invalid_code_but_writes_rest() -> None:
    """单行脏代码只跳过该行，其余行照常写入（不打断整批）。"""
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            written = await repo.upsert_frames(
                [_frame("not-a-code"), _frame("600000")],
                ingested_at=datetime(2026, 12, 9, 9, 20, 1, tzinfo=UTC),
            )
            assert written == 1

            count = await session.scalar(
                select(func.count()).select_from(AuctionFrameRow).where(
                    AuctionFrameRow.trade_date == TRADE_DATE
                )
            )
            assert count == 1
    finally:
        await _cleanup()
