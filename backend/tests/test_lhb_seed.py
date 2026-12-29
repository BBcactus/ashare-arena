"""龙虎榜参考数据种子（item 390）：幂等 + 不覆盖人工改动。

两条用例都在**外层事务里跑完再整体回滚**，不往库里留任何行（共享开发库安全）：
`AsyncSession(bind=conn, join_transaction_mode="create_savepoint")` 让种子内部的
`session.commit()` 只释放 savepoint，最后 `trans.rollback()` 全部撤销。
"""
from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.infrastructure.lhb_seed import load_lhb_seed, seed_lhb_reference
from app.marketdata.infrastructure.models import (
    LhbAliasProfile,
    LhbAliasSeat,
    LhbSeatAlias,
    LhbSeatStats,
)
from app.shared.infra.db import get_engine

# 与应用同一条事件循环：engine 的连接池不能跨 loop 复用（与 tests/test_active_turn_index_db.py 同口径）
pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _seed_row_counts(session: AsyncSession, data: dict[str, Any]) -> dict[str, int]:
    """按种子文件里的主键逐表数行：共享库可能有导出之后新增的行，只核对这批。"""
    tables = data["tables"]
    seat_codes = [row["seat_code"] for row in tables["lhb_seat_alias"]]
    pairs = [(row["alias"], row["seat_code"]) for row in tables["lhb_alias_seat"]]
    aliases = [row["alias"] for row in tables["lhb_alias_profile"]]
    stats_as_of = date.fromisoformat(data["seat_stats_as_of_date"])

    async def _count(statement: Any) -> int:
        return int((await session.execute(statement)).scalar() or 0)

    return {
        "lhb_seat_alias": await _count(
            select(func.count()).select_from(LhbSeatAlias).where(
                LhbSeatAlias.seat_code.in_(seat_codes)
            )
        ),
        "lhb_alias_seat": await _count(
            select(func.count()).select_from(LhbAliasSeat).where(
                tuple_(LhbAliasSeat.alias, LhbAliasSeat.seat_code).in_(pairs)
            )
        ),
        "lhb_alias_profile": await _count(
            select(func.count()).select_from(LhbAliasProfile).where(
                LhbAliasProfile.alias.in_(aliases)
            )
        ),
        "lhb_seat_stats": await _count(
            select(func.count()).select_from(LhbSeatStats).where(
                LhbSeatStats.as_of_date == stats_as_of
            )
        ),
    }


async def test_seed_lhb_reference_is_idempotent_and_complete() -> None:
    data = load_lhb_seed()
    assert data["counts"], "lhb_seed.json 缺失或没有数据"

    async with get_engine().connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
        try:
            await seed_lhb_reference(session)
            counts = await _seed_row_counts(session, data)
            # 共享真库里同一作用域可能已有种子之外的行（例如某天采集到 187 个席位、
            # 种子里只有 183 个），所以只断言「种子这批一行不少」，不钉绝对数。
            for name, expected in data["counts"].items():
                assert counts[name] >= expected, f"{name}: {counts[name]} < 种子 {expected}"

            again = await seed_lhb_reference(session)
            assert again == {name: 0 for name in data["counts"]}, "第二次 seed 不应再插行"
            # 幂等的判定是「第二次一行没插」+「数不变」，而不是等于种子条数：
            # 共享真库的同一作用域里可能本来就有比种子更多的行。
            assert await _seed_row_counts(session, data) == counts
        finally:
            await session.close()
            await trans.rollback()


async def test_seed_does_not_overwrite_manual_edits() -> None:
    data = load_lhb_seed()
    first = data["tables"]["lhb_alias_profile"][0]

    async with get_engine().connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
        try:
            await seed_lhb_reference(session)
            row = (
                await session.execute(
                    select(LhbAliasProfile).where(
                        LhbAliasProfile.alias == first["alias"]
                    )
                )
            ).scalar_one()
            row.style = "人工改过的风格"
            row.description = "人工改过的描述"
            row.tags = ["人工标签"]
            await session.flush()

            inserted = await seed_lhb_reference(session)
            assert inserted["lhb_alias_profile"] == 0

            session.expire_all()
            kept = (
                await session.execute(
                    select(LhbAliasProfile).where(
                        LhbAliasProfile.alias == first["alias"]
                    )
                )
            ).scalar_one()
            assert kept.style == "人工改过的风格"
            assert kept.description == "人工改过的描述"
            assert kept.tags == ["人工标签"]
        finally:
            await session.close()
            await trans.rollback()
