"""`fact_valuation` 真库契约：同日重跑幂等 + COALESCE 只补 NULL。

为什么必须真库：语义落在 `INSERT ... ON CONFLICT DO UPDATE SET x = COALESCE(excluded.x, x)`
上，假仓储按 Python dict 更新复现不出「已有值不被空值覆盖」。库连不上整个文件 skip。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import delete, select, text

from app.marketdata.domain.models import ValuationRow
from app.marketdata.infrastructure.models import FactValuation
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
TRADE_DATE = datetime(2026, 11, 19, 15, 18, tzinfo=UTC).date()
INGESTED = datetime(2026, 11, 19, 7, 18, tzinfo=UTC)
CODES = ("600000", "000001")


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    import pytest

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"fact_valuation 真库契约需要 Postgres：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(FactValuation).where(FactValuation.code.in_(CODES))
        )
        await session.commit()


async def _rows() -> dict[str, FactValuation]:
    async with session_scope() as session:
        result = await session.execute(
            select(FactValuation).where(FactValuation.code.in_(CODES))
        )
        return {row.code: row for row in result.scalars().all()}


async def test_upsert_is_idempotent_and_coalesces_nulls(db: None) -> None:
    first = [
        ValuationRow(
            code="600000",
            pe_ttm=None,
            pb=Decimal("0.45"),
            volume_ratio=Decimal("1.50"),
            total_cap=Decimal(100),
            float_cap=Decimal(80),
            as_of=INGESTED,
        ),
        ValuationRow(
            code="000001",
            pe_ttm=Decimal("4.49"),
            pb=None,
            volume_ratio=None,
            total_cap=Decimal(200),
            float_cap=None,
            as_of=INGESTED,
        ),
    ]
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        assert await repo.upsert_valuations(
            TRADE_DATE, first, ingested_at=INGESTED, source="eastmoney"
        ) == 2
        await session.commit()

    # 第二轮：600000 补 PE、PB 改成 9.9（已有非空值不覆盖）；000001 补 PB/量比/流通市值
    second = [
        ValuationRow(
            code="600000",
            pe_ttm=Decimal("6.36"),
            pb=Decimal("9.90"),
            volume_ratio=None,
            total_cap=None,
            float_cap=None,
            as_of=INGESTED,
        ),
        ValuationRow(
            code="000001",
            pe_ttm=Decimal("99.0"),
            pb=Decimal("0.49"),
            volume_ratio=Decimal("1.07"),
            total_cap=None,
            float_cap=Decimal(150),
            as_of=INGESTED,
        ),
    ]
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        assert await repo.upsert_valuations(
            TRADE_DATE, second, ingested_at=INGESTED, source="eastmoney"
        ) == 2
        await session.commit()

    rows = await _rows()
    assert set(rows) == {"600000", "000001"}
    assert rows["600000"].pe_ttm == Decimal("6.3600")  # NULL → 补上
    assert rows["600000"].pb == Decimal("0.4500")  # 已有值不被 9.90 覆盖
    assert rows["600000"].volume_ratio == Decimal("1.5000")
    assert rows["000001"].pe_ttm == Decimal("4.4900")  # 已有值不被 99.0 覆盖
    assert rows["000001"].pb == Decimal("0.4900")  # NULL → 补上
    assert rows["000001"].volume_ratio == Decimal("1.0700")
    assert rows["000001"].float_cap == Decimal("150.00")

    # 第三轮同值重跑仍是两行，不重复插入
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        await repo.upsert_valuations(TRADE_DATE, second, ingested_at=INGESTED)
        await session.commit()
    assert len(await _rows()) == 2
