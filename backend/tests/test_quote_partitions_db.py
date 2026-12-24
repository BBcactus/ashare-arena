"""quote_tick / quote_book 日分区迁移、裁剪、并发建区与保留期清理（真库，隔离 schema）。

所有对象都建在测试库（`ARENA_TEST_DATABASE_URL` 指定的 `ashare_arena_test`）下的随机
临时 schema 里，不碰 public schema、不碰任何真实/生产数据；每个用例结束 `DROP SCHEMA
... CASCADE`。迁移用 Alembic `Operations` 上下文直接驱动 `20261310_quote_partitions`
的 upgrade/downgrade，不需要把整条迁移链重放一遍。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.marketdata.application.purge_quote_details import PurgeQuoteDetails
from app.marketdata.domain.models import DepthLevel
from app.marketdata.domain.snapshot import BookRow, TickRow
from app.marketdata.infrastructure.quote_partitions import (
    ensure_quote_partition,
    ensure_quote_partitions,
)
from app.marketdata.infrastructure.quote_snapshot_repository import (
    SqlQuoteSnapshotRepository,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import InvalidArgument

pytestmark = pytest.mark.asyncio(loop_scope="session")

_CN = ZoneInfo("Asia/Shanghai")

_LEGACY_DDL = """
CREATE TABLE quote_tick (
    code text NOT NULL,
    ts timestamptz NOT NULL,
    price numeric(10,3),
    change_pct numeric(7,4),
    volume bigint,
    amount numeric(18,2),
    etl_error text,
    ingested_at timestamptz DEFAULT now() NOT NULL,
    source text,
    CONSTRAINT pk_quote_tick PRIMARY KEY (code, ts)
);
CREATE INDEX ix_quote_tick_ts ON quote_tick (ts);
CREATE TABLE quote_book (
    code text NOT NULL,
    ts timestamptz NOT NULL,
    ask1_price numeric(10,3),
    ask1_vol integer,
    ask2_price numeric(10,3),
    ask2_vol integer,
    ask3_price numeric(10,3),
    ask3_vol integer,
    ask4_price numeric(10,3),
    ask4_vol integer,
    ask5_price numeric(10,3),
    ask5_vol integer,
    bid1_price numeric(10,3),
    bid1_vol integer,
    bid2_price numeric(10,3),
    bid2_vol integer,
    bid3_price numeric(10,3),
    bid3_vol integer,
    bid4_price numeric(10,3),
    bid4_vol integer,
    bid5_price numeric(10,3),
    bid5_vol integer,
    ingested_at timestamptz DEFAULT now() NOT NULL,
    source text,
    CONSTRAINT pk_quote_book PRIMARY KEY (code, ts)
);
CREATE INDEX ix_quote_book_ts ON quote_book (ts);
"""


def _load_migration():
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "20261310_quote_partitions.py"
    )
    spec = importlib.util.spec_from_file_location("quote_partitions_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture(loop_scope="session")
async def schema_env() -> AsyncIterator[tuple[str, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    schema = f"quote_part_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(settings.database_url)
    try:
        async with admin.begin() as conn:
            await conn.execute(text("select 1"))
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception as exc:  # noqa: BLE001 - 连不上测试库就整组 skip
        await admin.dispose()
        pytest.skip(f"quote 分区真库用例需要测试库：{exc}")
    engine = create_async_engine(
        settings.database_url,
        connect_args={"server_settings": {"search_path": f"{schema}, public"}},
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        yield schema, engine, session_factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def _create_legacy(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        for statement in _LEGACY_DDL.split(";"):
            if statement.strip():
                await conn.execute(text(statement))


async def _run_migration(engine: AsyncEngine, direction: str) -> None:
    migration = _load_migration()

    def _sync(sync_conn) -> None:
        from alembic.operations import Operations
        from alembic.runtime.migration import MigrationContext

        ctx = MigrationContext.configure(sync_conn)
        with Operations.context(ctx):
            getattr(migration, direction)()

    async with engine.begin() as conn:
        await conn.run_sync(_sync)


async def _seed_legacy(session_factory: async_sessionmaker[AsyncSession]) -> None:
    ingested = datetime(2026, 12, 22, 9, 30, 5, tzinfo=_CN)
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO quote_tick (code, ts, price, change_pct, volume, amount,"
                " etl_error, ingested_at, source) VALUES"
                " ('000001', :ts1, 10.123, 1.2500, 1000, 10123.00, NULL, :ing, 'test'),"
                " ('600000', :ts2, 8.500, -0.5000, 2000, 17000.00, 'probe', :ing, NULL)"
            ),
            {
                "ts1": datetime(2026, 12, 22, 9, 30, tzinfo=_CN),
                # UTC 12-22 16:05 = 上海 12-23 00:05，验证按上海自然日而不是 UTC 切
                "ts2": datetime(2026, 12, 22, 16, 5, tzinfo=ZoneInfo("UTC")),
                "ing": ingested,
            },
        )
        await session.execute(
            text(
                "INSERT INTO quote_book (code, ts, ask1_price, ask1_vol, bid1_price,"
                " bid1_vol, ingested_at, source) VALUES"
                " ('000001', :ts1, 10.2, 100, 10.1, 200, :ing, 'test'),"
                " ('600000', :ts2, 8.6, 300, 8.4, 400, :ing, NULL)"
            ),
            {
                "ts1": datetime(2026, 12, 22, 9, 30, tzinfo=_CN),
                "ts2": datetime(2026, 12, 23, 9, 30, tzinfo=_CN),
                "ing": ingested,
            },
        )


async def _children(session: AsyncSession) -> list[tuple[str, str]]:
    rows = (
        await session.execute(
            text(
                "SELECT p.relname, c.relname FROM pg_inherits i"
                " JOIN pg_class p ON p.oid = i.inhparent"
                " JOIN pg_class c ON c.oid = i.inhrelid"
                " JOIN pg_namespace n ON n.oid = p.relnamespace"
                " WHERE n.nspname = current_schema()"
                "   AND p.relname IN ('quote_tick', 'quote_book')"
                " ORDER BY 1, 2"
            )
        )
    ).all()
    return [(str(parent), str(child)) for parent, child in rows]


async def _relkind(session: AsyncSession, table: str) -> str:
    return str(
        (
            await session.execute(
                text(
                    "SELECT c.relkind::text FROM pg_class c"
                    " JOIN pg_namespace n ON n.oid = c.relnamespace"
                    " WHERE n.nspname = current_schema() AND c.relname = :table"
                ),
                {"table": table},
            )
        ).scalar_one()
    )


async def test_migration_upgrade_prunes_preserves_and_roundtrips(schema_env) -> None:
    _schema, engine, session_factory = schema_env
    await _create_legacy(engine)
    await _seed_legacy(session_factory)
    await _run_migration(engine, "upgrade")

    async with session_factory() as session:
        # 父表变成分区表，已有行按上海自然日进了这两天分区
        assert await _relkind(session, "quote_tick") == "p"
        assert await _relkind(session, "quote_book") == "p"
        assert await _children(session) == [
            ("quote_book", "quote_book_20261222"),
            ("quote_book", "quote_book_20261223"),
            ("quote_tick", "quote_tick_20261222"),
            ("quote_tick", "quote_tick_20261223"),
        ]
        tick_rows = (
            await session.execute(
                text(
                    "SELECT tableoid::regclass::text, code, price, change_pct, volume,"
                    " amount, etl_error, ingested_at, source FROM quote_tick ORDER BY ts"
                )
            )
        ).all()
        assert [row[0] for row in tick_rows] == [
            "quote_tick_20261222",
            "quote_tick_20261223",
        ]
        assert tick_rows[0][1:] == (
            "000001",
            Decimal("10.123"),
            Decimal("1.2500"),
            1000,
            Decimal("10123.00"),
            None,
            datetime(2026, 12, 22, 1, 30, 5, tzinfo=ZoneInfo("UTC")),
            "test",
        )
        assert tick_rows[1][1] == "600000"
        assert tick_rows[1][6] == "probe"  # etl_error 原样保留
        assert tick_rows[1][8] is None  # source NULL 保留

        book_rows = (
            await session.execute(
                text(
                    "SELECT tableoid::regclass::text, code, ask1_price, ask1_vol,"
                    " bid1_price, bid1_vol, source FROM quote_book ORDER BY ts"
                )
            )
        ).all()
        assert [row[0] for row in book_rows] == [
            "quote_book_20261222",
            "quote_book_20261223",
        ]
        assert book_rows[0][1:] == (
            "000001",
            Decimal("10.200"),
            100,
            Decimal("10.100"),
            200,
            "test",
        )

        # PK/索引在父表上、子表继承
        pks = (
            (
                await session.execute(
                    text(
                        "SELECT conname FROM pg_constraint"
                        " WHERE conrelid = 'quote_tick'::regclass AND contype = 'p'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert pks == ["pk_quote_tick"]
        child_indexes = (
            (
                await session.execute(
                    text(
                        "SELECT indexname FROM pg_indexes"
                        " WHERE schemaname = current_schema()"
                        "   AND tablename = 'quote_tick_20261222'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(child_indexes) == 2
        parent_indexes = (
            (
                await session.execute(
                    text(
                        "SELECT indexname FROM pg_indexes"
                        " WHERE schemaname = current_schema() AND tablename = 'quote_tick'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(parent_indexes) == {"pk_quote_tick", "ix_quote_tick_ts"}

    # 幂等写入路径不变：ON CONFLICT (code, ts) DO NOTHING 仍可用
    async with session_factory() as session, session.begin():
        duplicate = await session.execute(
            text(
                "INSERT INTO quote_tick (code, ts, price) VALUES ('000001', :ts, 10.0)"
                " ON CONFLICT (code, ts) DO NOTHING"
            ),
            {"ts": datetime(2026, 12, 22, 9, 30, tzinfo=_CN)},
        )
        assert duplicate.rowcount == 0

    # 典型 code + 时间范围查询结果正确且计划只扫当天分区
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT code, price FROM quote_tick"
                    " WHERE code = '000001' AND ts >= :start AND ts < :end"
                ),
                {
                    "start": datetime(2026, 12, 22, 0, 0, tzinfo=_CN),
                    "end": datetime(2026, 12, 23, 0, 0, tzinfo=_CN),
                },
            )
        ).all()
        assert [(str(row[0]), row[1]) for row in rows] == [("000001", Decimal("10.123"))]
        plan = (
            await session.execute(
                text(
                    "EXPLAIN (FORMAT JSON) SELECT price FROM quote_tick"
                    " WHERE code = '000001' AND ts >= :start AND ts < :end"
                ),
                {
                    "start": datetime(2026, 12, 22, 0, 0, tzinfo=_CN),
                    "end": datetime(2026, 12, 23, 0, 0, tzinfo=_CN),
                },
            )
        ).scalar()
        plan_text = plan if isinstance(plan, str) else json.dumps(plan)
        assert "quote_tick_20261222" in plan_text
        assert "quote_tick_20261223" not in plan_text

    # 新交易日缺分区必须报错（没有 DEFAULT 兜底）；ensure 后可写并按日路由
    async with session_factory() as session:
        with pytest.raises(Exception) as excinfo:
            await session.execute(
                text("INSERT INTO quote_tick (code, ts, price) VALUES ('000001', :ts, 9.9)"),
                {"ts": datetime(2026, 12, 24, 9, 30, tzinfo=_CN)},
            )
        assert "no partition of relation" in str(excinfo.value).lower()

    async with session_factory() as session, session.begin():
        created = await ensure_quote_partitions(
            session, "quote_tick", [date(2026, 12, 24), date(2026, 12, 24)]
        )
        assert created == ["quote_tick_20261224"]
        assert await ensure_quote_partitions(session, "quote_tick", [date(2026, 12, 24)]) == []
        await session.execute(
            text("INSERT INTO quote_tick (code, ts, price) VALUES ('000001', :ts, 9.9)"),
            {"ts": datetime(2026, 12, 24, 9, 30, tzinfo=_CN)},
        )
        tableoid = (
            await session.execute(
                text("SELECT tableoid::regclass::text FROM quote_tick WHERE ts = :ts"),
                {"ts": datetime(2026, 12, 24, 9, 30, tzinfo=_CN)},
            )
        ).scalar_one()
        assert tableoid == "quote_tick_20261224"

    # 降级：回普通表，数据一条不丢、PK/索引恢复
    await _run_migration(engine, "downgrade")
    async with session_factory() as session:
        assert await _relkind(session, "quote_tick") == "r"
        assert await _relkind(session, "quote_book") == "r"
        assert await _children(session) == []
        tick_count = (await session.execute(text("SELECT count(*) FROM quote_tick"))).scalar_one()
        book_count = (await session.execute(text("SELECT count(*) FROM quote_book"))).scalar_one()
        assert (tick_count, book_count) == (3, 2)
        assert (
            await session.execute(text("SELECT price FROM quote_tick WHERE code = '600000'"))
        ).scalar_one() == Decimal("8.500")
        indexes = set(
            (
                await session.execute(
                    text(
                        "SELECT indexname FROM pg_indexes"
                        " WHERE schemaname = current_schema()"
                        "   AND tablename IN ('quote_tick', 'quote_book')"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {"pk_quote_tick", "ix_quote_tick_ts", "pk_quote_book", "ix_quote_book_ts"} <= indexes
    async with session_factory() as session, session.begin():
        duplicate = await session.execute(
            text(
                "INSERT INTO quote_tick (code, ts, price) VALUES ('000001', :ts, 10.0)"
                " ON CONFLICT (code, ts) DO NOTHING"
            ),
            {"ts": datetime(2026, 12, 22, 9, 30, tzinfo=_CN)},
        )
        assert duplicate.rowcount == 0

    # 再升级：按现有行日期重建分区，数据仍按日路由
    await _run_migration(engine, "upgrade")
    async with session_factory() as session:
        assert await _relkind(session, "quote_tick") == "p"
        assert await _children(session) == [
            ("quote_book", "quote_book_20261222"),
            ("quote_book", "quote_book_20261223"),
            ("quote_tick", "quote_tick_20261222"),
            ("quote_tick", "quote_tick_20261223"),
            ("quote_tick", "quote_tick_20261224"),
        ]
        rows = (
            await session.execute(
                text("SELECT tableoid::regclass::text, code, ts FROM quote_tick ORDER BY ts")
            )
        ).all()
        assert len(rows) == 3
        assert rows[2][0] == "quote_tick_20261224"
        assert rows[2][1] == "000001"


async def test_concurrent_ensure_partition_is_idempotent(schema_env) -> None:
    _schema, engine, session_factory = schema_env
    await _create_legacy(engine)
    await _run_migration(engine, "upgrade")
    day = date(2026, 12, 24)

    async def _ensure_one(delay_after_create: float) -> list[str]:
        async with session_factory() as session, session.begin():
            created = await ensure_quote_partitions(session, "quote_tick", [day])
            if created:
                await asyncio.sleep(delay_after_create)
            return created

    results = await asyncio.gather(_ensure_one(0.3), _ensure_one(0.0), _ensure_one(0.0))
    created_flat = [name for names in results for name in names]
    assert created_flat == ["quote_tick_20261224"]
    assert sorted(len(names) for names in results) == [0, 0, 1]

    async with session_factory() as session:
        assert await _children(session) == [("quote_tick", "quote_tick_20261224")]
        assert await ensure_quote_partition(session, "quote_tick", day) is False
        # 另一张表 + 多日期：按日期升序建，互不影响
        created = await ensure_quote_partitions(
            session, "quote_book", [date(2026, 12, 24), date(2026, 12, 23)]
        )
        await session.commit()
    assert created == ["quote_book_20261223", "quote_book_20261224"]


async def test_snapshot_repository_creates_missing_partitions_before_insert(schema_env) -> None:
    _schema, engine, session_factory = schema_env
    await _create_legacy(engine)
    await _run_migration(engine, "upgrade")

    async with session_factory() as session, session.begin():
        repo = SqlQuoteSnapshotRepository(session)
        # 同一批跨上海午夜：23:59 与次日 00:01 分属两个自然日，应自动建两个分区
        created_ticks = await repo.save_ticks(
            [
                TickRow(
                    "600000",
                    datetime(2026, 12, 24, 23, 59, tzinfo=_CN),
                    Decimal("10.5"),
                    Decimal("1.25"),
                    100,
                    Decimal("1050.00"),
                    source="test",
                ),
                TickRow(
                    "600000",
                    datetime(2026, 12, 25, 0, 1, tzinfo=_CN),
                    Decimal("10.6"),
                    None,
                    200,
                    Decimal("2120.00"),
                    source="test",
                ),
            ]
        )
        assert created_ticks == 2
        created_books = await repo.save_books(
            [
                BookRow(
                    "600000",
                    datetime(2026, 12, 24, 23, 59, tzinfo=_CN),
                    bids=(DepthLevel(Decimal("10.4"), 300),),
                    asks=(DepthLevel(Decimal("10.6"), 400),),
                    source="test",
                )
            ]
        )
        assert created_books == 1
        # 同键重写幂等，不增行
        assert (
            await repo.save_ticks(
                [
                    TickRow(
                        "600000",
                        datetime(2026, 12, 24, 23, 59, tzinfo=_CN),
                        Decimal("99.9"),
                        None,
                        None,
                        None,
                        source="test",
                    )
                ]
            )
            == 0
        )
        assert (
            await repo.save_books(
                [
                    BookRow(
                        "600000",
                        datetime(2026, 12, 24, 23, 59, tzinfo=_CN),
                        source="test",
                    )
                ]
            )
            == 0
        )

    async with session_factory() as session:
        assert await _children(session) == [
            ("quote_book", "quote_book_20261224"),
            ("quote_tick", "quote_tick_20261224"),
            ("quote_tick", "quote_tick_20261225"),
        ]
        tick_rows = (
            await session.execute(
                text("SELECT tableoid::regclass::text, ts, price FROM quote_tick ORDER BY ts")
            )
        ).all()
        assert [row[0] for row in tick_rows] == [
            "quote_tick_20261224",
            "quote_tick_20261225",
        ]
        assert tick_rows[0][2] == Decimal("10.500")  # 重复写没覆盖原值
        book_row = (
            await session.execute(
                text(
                    "SELECT tableoid::regclass::text, ask1_price, ask1_vol, bid1_price,"
                    " bid1_vol FROM quote_book"
                )
            )
        ).one()
        assert book_row == (
            "quote_book_20261224",
            Decimal("10.600"),
            400,
            Decimal("10.400"),
            300,
        )


async def _seed_partition_row(session: AsyncSession, table: str, day: date, code: str) -> None:
    ts = datetime(day.year, day.month, day.day, 9, 30, tzinfo=_CN)
    if table == "quote_tick":
        await session.execute(
            text(
                "INSERT INTO quote_tick (code, ts, price, source)"
                " VALUES (:code, :ts, 10.0, 'retention-test')"
            ),
            {"code": code, "ts": ts},
        )
    else:
        await session.execute(
            text(
                "INSERT INTO quote_book (code, ts, ask1_price, bid1_price, source)"
                " VALUES (:code, :ts, 10.1, 9.9, 'retention-test')"
            ),
            {"code": code, "ts": ts},
        )


async def _run_purge(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    today: date,
    enabled: bool,
    dry_run: bool,
    retention_days: int = 5,
):
    async with session_factory() as session:
        return await PurgeQuoteDetails(
            SqlSyncRepository(session),
            retention_days=retention_days,
            enabled=enabled,
            dry_run=dry_run,
        ).execute(today=today)


async def _all_children(session_factory: async_sessionmaker[AsyncSession]) -> list[str]:
    async with session_factory() as session:
        return [child for _parent, child in await _children(session)]


async def test_retention_cleanup_defaults_dry_run_and_drop(schema_env) -> None:
    _schema, engine, session_factory = schema_env
    await _create_legacy(engine)
    await _run_migration(engine, "upgrade")
    tick_days = [
        date(2026, 12, 24),  # kept（今天）
        date(2026, 12, 18),  # kept（5 个交易日 cutoff 当天）
        date(2026, 12, 17),  # candidate
        date(2026, 12, 16),  # candidate
        date(2026, 12, 12),  # 周六且早于 cutoff → 跳过不删
    ]
    book_days = [date(2026, 12, 24), date(2026, 12, 17)]
    async with session_factory() as session, session.begin():
        await ensure_quote_partitions(session, "quote_tick", tick_days)
        await ensure_quote_partitions(session, "quote_book", book_days)
        for index, day in enumerate(tick_days):
            await _seed_partition_row(session, "quote_tick", day, f"00000{index}")
        for index, day in enumerate(book_days):
            await _seed_partition_row(session, "quote_book", day, f"60000{index}")

    all_partitions = [
        "quote_book_20261217",
        "quote_book_20261224",
        "quote_tick_20261212",
        "quote_tick_20261216",
        "quote_tick_20261217",
        "quote_tick_20261218",
        "quote_tick_20261224",
    ]
    assert await _all_children(session_factory) == all_partitions
    candidates = ["quote_book_20261217", "quote_tick_20261216", "quote_tick_20261217"]

    # 默认关闭：即便 dry_run=False 也绝不删
    disabled = await _run_purge(
        session_factory, today=date(2026, 12, 24), enabled=False, dry_run=False
    )
    assert disabled.fact["action"] == "disabled"
    assert disabled.fact["enabled"] is False
    assert disabled.fact["cutoff"] == "2026-12-18"
    assert [item["partition"] for item in disabled.fact["candidates"]] == candidates
    assert [item["partition"] for item in disabled.fact["dropped"]] == []
    assert [item["partition"] for item in disabled.fact["skipped_non_trading"]] == [
        "quote_tick_20261212"
    ]
    assert [item["partition"] for item in disabled.fact["kept"]] == [
        "quote_book_20261224",
        "quote_tick_20261218",
        "quote_tick_20261224",
    ]
    assert await _all_children(session_factory) == all_partitions

    # 启用但默认 dry_run：列候选、不删
    dry = await _run_purge(session_factory, today=date(2026, 12, 24), enabled=True, dry_run=True)
    assert dry.fact["action"] == "dry_run"
    assert [item["partition"] for item in dry.fact["candidates"]] == candidates
    assert dry.fact["dropped"] == []
    assert await _all_children(session_factory) == all_partitions

    # 非交易日：即使 enabled 且 dry_run=False 也跳过不删
    non_trading = await _run_purge(
        session_factory, today=date(2026, 12, 26), enabled=True, dry_run=False
    )
    assert non_trading.fact["action"] == "skipped_non_trading_day"
    assert non_trading.fact["today_is_trading_day"] is False
    assert non_trading.fact["dropped"] == []
    assert await _all_children(session_factory) == all_partitions

    # 显式启用且关闭 dry_run：只 DROP 过期交易日分区，保留 5 个交易日内 + 非交易日分区
    live = await _run_purge(session_factory, today=date(2026, 12, 24), enabled=True, dry_run=False)
    assert live.fact["action"] == "dropped"
    assert [item["partition"] for item in live.fact["dropped"]] == candidates
    assert live.evidence is not None and "DROP TABLE" in live.evidence
    remaining = [
        "quote_book_20261224",
        "quote_tick_20261212",
        "quote_tick_20261218",
        "quote_tick_20261224",
    ]
    assert await _all_children(session_factory) == remaining
    async with session_factory() as session:
        tick_left = (
            (await session.execute(text("SELECT code FROM quote_tick ORDER BY code")))
            .scalars()
            .all()
        )
        book_left = (
            (await session.execute(text("SELECT code FROM quote_book ORDER BY code")))
            .scalars()
            .all()
        )
    # tick 保留 12-24/12-18/12-12 三行；book 保留 12-24 一行
    assert tick_left == ["000000", "000001", "000004"]
    assert book_left == ["600000"]

    # 幂等：再跑一次没有候选也不删
    again = await _run_purge(session_factory, today=date(2026, 12, 24), enabled=True, dry_run=False)
    assert again.fact["action"] == "dropped"
    assert again.fact["candidates"] == []
    assert again.fact["dropped"] == []
    assert await _all_children(session_factory) == remaining

    # 分区名防注入/防误删
    async with session_factory() as session:
        repo = SqlSyncRepository(session)
        with pytest.raises(InvalidArgument):
            await repo.drop_quote_partition("oms_order", "oms_order_20261224")
        with pytest.raises(InvalidArgument):
            await repo.drop_quote_partition("quote_tick", "quote_tick_20261224; drop table x")
        with pytest.raises(InvalidArgument):
            await repo.drop_quote_partition("quote_tick", "quote_tick_custom")
    assert await _all_children(session_factory) == remaining
