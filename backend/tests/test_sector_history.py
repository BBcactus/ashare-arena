"""每日成分、独立历史口径与迁移的实库回归，全部写随机隔离 schema。"""

import importlib.util
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import insert, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.marketdata.application.sector_history import RebuildLocalSectorHistory
from app.marketdata.domain.sector_history import local_sector_water
from app.marketdata.infrastructure.models import (
    KlineDaily,
    SectorDaily,
    SectorDailyLocal,
    SectorMember,
    SectorMemberSnapshot,
    SectorMemberSnapshotBatch,
    SectorMeta,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import Base
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 12, 1)
MOMENT = datetime(2026, 12, 3, 16, 0, tzinfo=CN_TZ)


def board(code, amount, *, count=1, priced=1, expected=2):
    return {
        "board_code": code,
        "snapshot_date": DAY,
        "kind": "industry",
        "board_name": code,
        "member_count": count,
        "priced_count": priced,
        "expected_boards": expected,
        "amount": Decimal(amount) if amount is not None else None,
        "as_of": MOMENT,
    }


def test_complete_universe_and_missing_data_are_distinct():
    complete = local_sector_water([board("A", 100), board("B", 300)])
    assert [r["share"] for r in complete] == [Decimal("0.2500"), Decimal("0.7500")]
    assert all(r["source"] == "local_members_daily" and r["universe_complete"] for r in complete)
    incomplete = local_sector_water([board("A", 100), board("B", 300, count=2)])
    assert all(r["share"] is None for r in incomplete)
    assert incomplete[0]["amount"] == 100 and incomplete[1]["amount"] is None
    assert local_sector_water([board("A", 100)])[0]["share"] is None
    assert local_sector_water([board("A", -1, expected=1)])[0]["amount"] is None
    assert local_sector_water([]) == []


@pytest_asyncio.fixture(loop_scope="session")
async def history_db():
    engine = create_async_engine(get_settings().database_url)
    schema = "test_sector_history_" + uuid4().hex[:12]
    module_spec = importlib.util.spec_from_file_location(
        "sector_history_migration",
        Path(__file__).resolve().parents[1] / "alembic/versions/20261266_sector_member_history.py",
    )
    migration = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(migration)
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET search_path TO "{schema}", pg_catalog'))
            await conn.run_sync(
                lambda c: Base.metadata.create_all(
                    c,
                    tables=[
                        m.__table__ for m in (KlineDaily, SectorMeta, SectorMember, SectorDaily)
                    ],
                )
            )

            def upgrade(c):
                with Operations.context(MigrationContext.configure(c)):
                    migration.upgrade()

            await conn.run_sync(upgrade)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                yield session
            await conn.rollback()

            def roundtrip(c):
                with Operations.context(MigrationContext.configure(c)):
                    migration.downgrade()
                    assert "sector_daily_local" not in inspect(c).get_table_names(schema=schema)
                    migration.upgrade()
                for model in (SectorMemberSnapshotBatch, SectorMemberSnapshot, SectorDailyLocal):
                    actual = {
                        col["name"]: col
                        for col in inspect(c).get_columns(model.__tablename__, schema=schema)
                    }
                    assert set(actual) == set(model.__table__.c.keys())
                    for col in model.__table__.c:
                        assert str(actual[col.name]["type"].compile(dialect=c.dialect)) == str(
                            col.type.compile(dialect=c.dialect)
                        )

            await conn.run_sync(roundtrip)
            await conn.commit()
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_snapshot_uses_exact_day_and_backfill_is_idempotent(history_db):
    session = history_db
    repo = SqlSyncRepository(session)
    await session.execute(
        insert(SectorMeta),
        [
            {"board_code": "BK1", "board_name": "一", "kind": "industry"},
            {"board_code": "BK2", "board_name": "二", "kind": "industry"},
        ],
    )
    observed = datetime(2026, 12, 1, 16, 0, tzinfo=CN_TZ)
    await repo.replace_sector_members(
        "BK1", None, ["600001", "600001"], ingested_at=observed, source="eastmoney"
    )
    await repo.replace_sector_members(
        "BK2", None, ["600002"], ingested_at=observed, source="eastmoney"
    )
    tomorrow = datetime(2026, 12, 2, 16, 0, tzinfo=CN_TZ)
    await repo.replace_sector_members(
        "BK1", None, ["600003"], ingested_at=tomorrow, source="eastmoney"
    )
    await session.execute(
        insert(KlineDaily),
        [
            {
                "code": code,
                "trade_date": DAY,
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10,
                "volume": 100,
                "amount": amount,
            }
            for code, amount in (("600001", 100), ("600002", 300), ("600003", 9000))
        ],
    )
    await session.commit()
    service = RebuildLocalSectorHistory(repo)
    preview = await service.execute(DAY, tomorrow.date(), now=MOMENT)
    assert preview["rows"] == 3 and not preview["applied"]
    assert await session.scalar(select(text("count(*)")).select_from(SectorDailyLocal)) == 0
    await service.execute(DAY, tomorrow.date(), apply=True, now=MOMENT)
    await service.execute(DAY, tomorrow.date(), apply=True, now=MOMENT)
    rows = await repo.sector_local_history_rows("BK1")
    assert len(rows) == 2
    assert rows[0]["amount"] == 100 and rows[0]["share"] == Decimal("0.2500")
    assert rows[1]["amount"] is None and rows[1]["share"] is None
    assert await session.scalar(select(text("count(*)")).select_from(SectorDailyLocal)) == 3
    old = (
        (
            await session.execute(
                select(SectorMemberSnapshot.code).where(
                    SectorMemberSnapshot.board_code == "BK1",
                    SectorMemberSnapshot.snapshot_date == DAY,
                )
            )
        )
        .scalars()
        .all()
    )
    assert old == ["600001"]
    # 没有观测过的过去日期绝不凭今天的名单制造历史。
    absent = await service.execute(date(2026, 11, 1), date(2026, 11, 30), now=MOMENT)
    assert absent["rows"] == 0 and absent["gaps"]


async def test_rebuild_rejects_future_or_intraday_range():
    with pytest.raises(InvalidArgument):
        await RebuildLocalSectorHistory(None).execute(
            DAY, MOMENT.date(), now=MOMENT.replace(hour=10)
        )


async def test_recent_rebuild_includes_only_closed_days():
    class Repo:
        async def rebuild_sector_daily_local(self, start, end, **kwargs):
            return {"start": start, "end": end}

        async def commit(self):
            pass

    service = RebuildLocalSectorHistory(Repo())
    intraday = await service.recent(now=MOMENT.replace(hour=10))
    closed = await service.recent(now=MOMENT)
    assert intraday["end"] == date(2026, 12, 2)
    assert closed["end"] == date(2026, 12, 3)
