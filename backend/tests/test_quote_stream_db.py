"""M1 3 秒行情流落库集成：真实测试库写现有分区表 `quote_tick`/`quote_book` 与幂等。

只用测试库（`ARENA_TEST_DATABASE_URL`，`.env` 派生 `/ashare_arena_test`），不连生产库。
为了不触碰共享测试库的 `public` 分区/数据，本测试在测试库建一个专用隔离 schema，
用 `LIKE public.{table} INCLUDING DEFAULTS` 复制列结构并 `PARTITION BY RANGE (ts)`
重建分区父表（对齐 M1a 模型），在 schema 内验证 `SqlQuoteSnapshotRepository` 写前
`ensure_quote_partitions` 自动建当日分区、批量写与幂等，结束后 `DROP SCHEMA ... CASCADE`。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.marketdata.application.collect_quote_stream import (
    CollectQuoteStream,
    QuoteStreamSequencer,
)
from app.marketdata.domain.models import Depth, DepthLevel, Quote
from app.marketdata.domain.quote_stream import QuoteStreamBatch, QuoteStreamRing
from app.marketdata.domain.snapshot import ScopeResult, SymbolGroup
from app.marketdata.infrastructure.models import QuoteBook, QuoteTick
from app.marketdata.infrastructure.quote_snapshot_repository import (
    SqlQuoteSnapshotRepository,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = "quote_stream_test_m1b"
NOW = datetime(2026, 12, 24, 10, 0, 0, tzinfo=CN_TZ)
SRC_TS_A = NOW - timedelta(seconds=2)
SRC_TS_B = NOW - timedelta(seconds=8)  # 同批不同代码 as_of 最大差示例
CODES = ("699901", "699902")


async def _use_schema(session) -> None:
    await session.execute(text(f'SET LOCAL search_path TO "{SCHEMA}", public'))


@pytest_asyncio.fixture(loop_scope="session")
async def stream_schema():
    try:
        async with session_scope() as session:
            exists = await session.scalar(
                text("select to_regclass('public.quote_tick') is not null")
            )
            if not exists:
                raise RuntimeError("public.quote_tick 不存在（测试库未迁移）")
            await session.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
            await session.execute(text(f'CREATE SCHEMA "{SCHEMA}"'))
            for table in ("quote_tick", "quote_book"):
                await session.execute(
                    text(
                        f'CREATE TABLE "{SCHEMA}".{table} '
                        f"(LIKE public.{table} INCLUDING DEFAULTS) "
                        "PARTITION BY RANGE (ts)"
                    )
                )
                await session.execute(
                    text(
                        f'ALTER TABLE "{SCHEMA}".{table} '
                        "ADD PRIMARY KEY (code, ts)"
                    )
                )
    except Exception as exc:  # noqa: BLE001 - 测试库未起/未迁移时跳过
        pytest.skip(f"需要已迁移的测试库（{type(exc).__name__}）")
    try:
        yield
    finally:
        async with session_scope() as session:
            await session.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))


def _quote(code: str, ts: datetime) -> Quote:
    return Quote(
        code=code,
        name="测试股",
        price=Decimal("10.50"),
        change_pct=Decimal("0.0096"),
        prev_close=Decimal("10.40"),
        limit_up=Decimal("11.44"),
        limit_down=Decimal("9.36"),
        volume=30630174 if code.startswith("68") else 10000,
        amount=Decimal(105000),
        as_of=ts,
        ingested_at=ts,
        source="tencent",
        open=Decimal("10.45"),
        high=Decimal("10.60"),
        low=Decimal("10.30"),
    )


def _depth(code: str, ts: datetime) -> Depth:
    return Depth(
        code=code,
        bids=(
            DepthLevel(price=Decimal("10.49"), qty=2900),
            DepthLevel(price=Decimal("10.48"), qty=1500),
        ),
        asks=(),
        ts=ts,
        ingested_at=ts,
        source="tencent",
    )


class _Source:
    def __init__(self, batch: QuoteStreamBatch) -> None:
        self.batch = batch
        self.calls: list[list[str]] = []

    async def get_quote_stream(self, codes: list[str]) -> QuoteStreamBatch:
        self.calls.append(list(codes))
        return self.batch


class _Scope:
    async def list_groups(self) -> ScopeResult:
        return ScopeResult(groups=(SymbolGroup("position", CODES),))


async def _beat(
    source: _Source,
    ring: QuoteStreamRing,
    sequencer: QuoteStreamSequencer,
    now: datetime,
):
    async with session_scope() as session:
        await _use_schema(session)
        collector = CollectQuoteStream(
            source,
            SqlQuoteSnapshotRepository(session),
            ring=ring,
            sequencer=sequencer,
            scope=_Scope(),
            enabled=True,
        )
        result = await collector.execute(now=now)
        await session.flush()
        return result


async def test_batch_writes_existing_tables_per_code_as_of_and_second_beat_is_idempotent(
    stream_schema,
):
    batch = QuoteStreamBatch(
        quotes={code: _quote(code, ts) for code, ts in zip(CODES, (SRC_TS_A, SRC_TS_B), strict=True)},
        depths={code: _depth(code, ts) for code, ts in zip(CODES, (SRC_TS_A, SRC_TS_B), strict=True)},
    )
    source = _Source(batch)
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()

    first = await _beat(source, ring, sequencer, NOW)

    assert first.ran is True and first.frame is not None
    assert first.seq == 1
    assert first.ticks == 2 and first.books == 2
    async with session_scope() as session:
        await _use_schema(session)
        ticks = (
            await session.execute(
                select(QuoteTick).where(QuoteTick.code.in_(CODES)).order_by(QuoteTick.code)
            )
        ).scalars().all()
        books = (
            await session.execute(
                select(QuoteBook).where(QuoteBook.code.in_(CODES)).order_by(QuoteBook.code)
            )
        ).scalars().all()
    assert [row.code for row in ticks] == list(CODES)
    assert [row.ts for row in ticks] == [SRC_TS_A, SRC_TS_B]  # 按代码 as_of，不是批次 NOW
    assert [row.source for row in ticks] == ["tencent", "tencent"]
    assert ticks[0].price == Decimal("10.50") and ticks[0].volume == 10000
    assert [row.ts for row in books] == [SRC_TS_A, SRC_TS_B]
    assert books[0].bid1_price == Decimal("10.49") and books[0].bid1_vol == 2900
    assert books[0].ask1_price is None and books[0].ask1_vol is None  # 单边空不填 0
    assert len(ring.series(CODES[0])) == 1

    # 写前 ensure 路径在隔离 schema 内自动建出了当日分区（子分区继承父表 PK/索引）
    async with session_scope() as session:
        await _use_schema(session)
        partitions = (
            await session.execute(
                text(
                    "select c.relname from pg_class c "
                    "join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = :schema and c.relname in "
                    "('quote_tick_20261224', 'quote_book_20261224') "
                    "order by c.relname"
                ),
                {"schema": SCHEMA},
            )
        ).scalars().all()
    assert partitions == ["quote_book_20261224", "quote_tick_20261224"]

    # 第二拍：同 (code, as_of) 重复响应 → ON CONFLICT DO NOTHING 不新增不覆盖，ring 不重复计
    second = await _beat(source, ring, sequencer, NOW + timedelta(seconds=3))

    assert second.seq == 2
    assert second.ticks == 0 and second.books == 0
    assert second.duplicates == 2
    assert second.ring_appended == 0
    async with session_scope() as session:
        await _use_schema(session)
        tick_count = (
            await session.execute(
                select(func.count()).select_from(QuoteTick).where(QuoteTick.code.in_(CODES))
            )
        ).scalar_one()
        book_count = (
            await session.execute(
                select(func.count()).select_from(QuoteBook).where(QuoteBook.code.in_(CODES))
            )
        ).scalar_one()
    assert tick_count == 2 and book_count == 2


async def test_new_as_of_appends_rows_without_touching_previous_beat(stream_schema):
    source = _Source(
        QuoteStreamBatch(
            quotes={CODES[0]: _quote(CODES[0], SRC_TS_A)},
            depths={CODES[0]: _depth(CODES[0], SRC_TS_A)},
        )
    )
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()

    await _beat(source, ring, sequencer, NOW)
    newer = SRC_TS_A + timedelta(seconds=3)
    source.batch = QuoteStreamBatch(
        quotes={CODES[0]: _quote(CODES[0], newer)},
        depths={CODES[0]: _depth(CODES[0], newer)},
    )
    second = await _beat(source, ring, sequencer, NOW + timedelta(seconds=3))

    assert second.ticks == 1 and second.books == 1
    assert second.duplicates == 0 and second.ring_appended == 1
    async with session_scope() as session:
        await _use_schema(session)
        tick_count = (
            await session.execute(
                select(func.count()).select_from(QuoteTick).where(QuoteTick.code == CODES[0])
            )
        ).scalar_one()
    assert tick_count == 2
    assert [entry.seq for entry in ring.series(CODES[0])] == [1, 2]


async def test_next_trading_day_beat_ensures_new_day_partitions_and_resets_seq(
    stream_schema,
):
    day1 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=CN_TZ)
    day2 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=CN_TZ)
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()

    first = await _beat(
        _Source(
            QuoteStreamBatch(
                quotes={CODES[0]: _quote(CODES[0], day1)},
                depths={CODES[0]: _depth(CODES[0], day1)},
            )
        ),
        ring,
        sequencer,
        day1,
    )
    assert first.ticks == 1 and first.books == 1 and first.ran is True
    assert first.seq == 1

    # 次日拍：写前 ensure 建缺失的 25 日分区（不因缺分区丢行），seq 跨日重置为 1
    second = await _beat(
        _Source(
            QuoteStreamBatch(
                quotes={CODES[0]: _quote(CODES[0], day2)},
                depths={CODES[0]: _depth(CODES[0], day2)},
            )
        ),
        ring,
        sequencer,
        day2,
    )
    assert second.seq == 1
    assert second.ticks == 1 and second.books == 1
    assert len(ring.series(CODES[0])) == 1  # 跨日 ring 清空只留新日帧

    async with session_scope() as session:
        await _use_schema(session)
        partitions = (
            await session.execute(
                text(
                    "select c.relname from pg_class c "
                    "join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = :schema and c.relname in "
                    "('quote_tick_20261224', 'quote_tick_20261225', "
                    "'quote_book_20261224', 'quote_book_20261225') "
                    "order by c.relname"
                ),
                {"schema": SCHEMA},
            )
        ).scalars().all()
        rows = (
            await session.execute(
                text(
                    f'select code, ts from "{SCHEMA}".quote_tick '
                    "where code = :code order by ts"
                ),
                {"code": CODES[0]},
            )
        ).all()
    assert partitions == [
        "quote_book_20261224",
        "quote_book_20261225",
        "quote_tick_20261224",
        "quote_tick_20261225",
    ]
    assert [(code, ts) for code, ts in rows] == [
        (CODES[0], day1),
        (CODES[0], day2),
    ]


async def test_db_tick_write_failure_rolls_back_savepoint_and_session_remains_usable(
    stream_schema,
):
    """真实写入报错只回滚 ticks savepoint：books 仍能写、session 不被污染、不虚报 ticks。"""
    # 超出 NUMERIC(10, 3) 范围：真实 INSERT 报 DataError（ring 编码仍可容纳）
    bad_quote = replace(
        _quote(CODES[0], SRC_TS_A), price=Decimal("100000000000.00")
    )
    source = _Source(
        QuoteStreamBatch(
            quotes={CODES[0]: bad_quote},
            depths={CODES[0]: _depth(CODES[0], SRC_TS_A)},
        )
    )
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()

    first = await _beat(source, ring, sequencer, NOW)

    assert first.ran is True and first.frame is not None
    assert first.ticks == 0 and first.books == 1  # 失败表不虚报写入
    assert first.frame.ticks and first.frame.books  # 观测数据仍进 ring/帧
    details = [g.detail for g in first.frame.gaps if g.reason == "db_write_failed"]
    assert len(details) == 1 and details[0] in ("ticks:DataError", "ticks:DBAPIError")
    async with session_scope() as session:
        await _use_schema(session)
        ticks = (
            await session.execute(
                select(func.count()).select_from(QuoteTick).where(
                    QuoteTick.code == CODES[0]
                )
            )
        ).scalar_one()
        books = (
            await session.execute(
                select(func.count()).select_from(QuoteBook).where(
                    QuoteBook.code == CODES[0]
                )
            )
        ).scalar_one()
    assert ticks == 0 and books == 1

    # 同一 session 在失败后仍可用于下一拍，正常写入并提交
    later = SRC_TS_A + timedelta(seconds=3)
    source.batch = QuoteStreamBatch(
        quotes={CODES[0]: _quote(CODES[0], later)},
        depths={CODES[0]: _depth(CODES[0], later)},
    )
    second = await _beat(source, ring, sequencer, NOW + timedelta(seconds=3))
    assert second.ticks == 1 and second.books == 1
    async with session_scope() as session:
        await _use_schema(session)
        tick_count = (
            await session.execute(
                select(func.count()).select_from(QuoteTick).where(
                    QuoteTick.code == CODES[0]
                )
            )
        ).scalar_one()
    assert tick_count == 1


async def test_db_book_write_failure_rolls_back_savepoint_without_losing_ticks(
    stream_schema,
):
    """books 写入失败只回滚自己的 savepoint，已成功写出的 ticks 不随之丢失。"""
    ts = datetime(2026, 12, 24, 10, 1, 0, tzinfo=CN_TZ)
    bad_depth = replace(
        _depth(CODES[0], ts),
        # 超出 Integer(int32) 范围：真实 INSERT 报 DataError（ring int64 仍可编码）
        asks=(DepthLevel(price=Decimal("10.50"), qty=2**40),),
    )
    source = _Source(
        QuoteStreamBatch(
            quotes={CODES[0]: _quote(CODES[0], ts)},
            depths={CODES[0]: bad_depth},
        )
    )
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()

    result = await _beat(
        source,
        ring,
        sequencer,
        datetime(2026, 12, 24, 10, 1, 3, tzinfo=CN_TZ),
    )

    assert result.ticks == 1 and result.books == 0
    details = [g.detail for g in result.frame.gaps if g.reason == "db_write_failed"]
    assert len(details) == 1 and details[0] in ("books:DataError", "books:DBAPIError")
    async with session_scope() as session:
        await _use_schema(session)
        ticks = (
            await session.execute(
                select(func.count()).select_from(QuoteTick).where(
                    QuoteTick.code == CODES[0], QuoteTick.ts == ts
                )
            )
        ).scalar_one()
        books = (
            await session.execute(
                select(func.count()).select_from(QuoteBook).where(
                    QuoteBook.code == CODES[0], QuoteBook.ts == ts
                )
            )
        ).scalar_one()
    assert ticks == 1 and books == 0
