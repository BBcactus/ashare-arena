"""板块资金对拍留档：rel_diff 可以 >1000，列精度不能溢出（2026-12-17 生产事故）。"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import delete, select

from app.marketdata.infrastructure.models import SectorFlowRecon
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

pytestmark = pytest.mark.asyncio(loop_scope="session")

DAY = date(2026, 12, 17)
KIND = "industry"


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(SectorFlowRecon).where(
                SectorFlowRecon.trade_date == DAY, SectorFlowRecon.kind == KIND
            )
        )


async def test_recon_rel_diff_beyond_thousand_persists() -> None:
    """上游净额趋零时 rel_diff 会到千级：`numeric(7,4)` 上限 999.9999 会 `numeric field
    overflow`，整条对拍任务失败（2026-12-17 15:50 生产日志）。列需放宽到 `(12,4)`。"""
    await _cleanup()
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_sector_flow_recon(
                {
                    "trade_date": DAY,
                    "kind": KIND,
                    "boards": 496,
                    "compared": 495,
                    "mismatched": 0,
                    "skipped_no_members": 0,
                    "skipped_dynamic": 0,
                    "skipped_missing": 0,
                    "max_rel_diff": 12345.6789,
                    "median_rel_diff": 0.0,
                    "details": [],
                }
            )
            await session.commit()

        async with session_scope() as session:
            row = (
                await session.execute(
                    select(SectorFlowRecon).where(
                        SectorFlowRecon.trade_date == DAY,
                        SectorFlowRecon.kind == KIND,
                    )
                )
            ).scalar_one()
            assert float(row.max_rel_diff) == pytest.approx(12345.6789)
    finally:
        await _cleanup()
