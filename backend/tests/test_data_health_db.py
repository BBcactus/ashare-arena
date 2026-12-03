"""数据健康看板对**真库**的行数核对（SQLite 单测覆盖不到的 SQL 类型）。

`count_on` 用当天零点的 `timestamptz` 边界比较 `ingested_at`；SQLite 里 `timestamp with time zone`
不是合法类型（DDL 直接报错），只有 PG 能验证「入库时间按北京时间取日」这条语义。
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete, text

from app.marketdata.infrastructure.models import SectorMember
from app.shared.infra.db import session_scope
from app.system.domain.data_health import TABLE_SPECS
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository

LOOP_SCOPE = "session"
BOARD = "BKTST_HEALTH"
#: 用远早于真实数据的探针日，避免 count_on 把库里同一天的真实板块成分也数进来。
DAY = date(1998, 12, 2)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_count_on_ingested_at_uses_beijing_day() -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    # 北京时间 12-02 00:30 = UTC 12-01 16:30：按 UTC 归日会算成 12-01
    inside = datetime(1998, 12, 1, 16, 30, tzinfo=UTC)
    outside = datetime(1998, 12, 1, 15, 30, tzinfo=UTC)  # 北京 12-01 23:30

    async def _cleanup() -> None:
        async with session_scope() as session:
            await session.execute(delete(SectorMember).where(SectorMember.board_code == BOARD))
            await session.commit()

    await _cleanup()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    SectorMember(board_code=BOARD, code="600000", source="test", ingested_at=inside),
                    SectorMember(board_code=BOARD, code="600001", source="test", ingested_at=outside),
                ]
            )
            await session.commit()
        async with session_scope() as session:
            repo = SqlDataHealthRepository(session)
            # 用生产常量而不是手写表名：表名写错时这里要能红（2026-12-02 曾把
            # `sector_member` 写成 `sector_members`，整张健康表查询都会失败）。
            spec = next(s for s in TABLE_SPECS if s.table == "sector_member")
            count = await repo.count_on(spec, DAY)
        assert count == 1
    finally:
        await _cleanup()
