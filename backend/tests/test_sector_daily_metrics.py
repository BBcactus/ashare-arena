"""`sector_daily` 派生列（rank_pct / crowd / share_delta / main_net / zt_count）口径。

纯函数用例不依赖数据库；写路径与回填用例用探针板块代码，结束后清理，
需要 `ARENA_TEST_DATABASE_URL` 指向测试库（没有环境变量时整套 skip）。

写路径按「交易日 + kind」整批重算，不是按板块重算，共享开发库里真实的
industry 行会被一起扫到。因此这里用**专属探针 kind + 未来日期**隔离：

- 换 kind 而不是换日期：`rank_pct` 的分母是 `sector_meta` 里同 kind 的全部板块，
  `sector_meta` 与日期无关，只有专属 kind 才能把分母锁死在探针板块上；
- 用未来日期：`zt_count` 的 NULL 语义取决于「当日全库有没有 zt_pool 数据」，
  挑共享库肯定没采集过的日期，才验得到「没有涨停池 → NULL，不写 0」。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text

from app.marketdata.domain.sector_metrics import rank_pct_series, share_delta
from app.marketdata.infrastructure.models import (
    SectorDaily,
    SectorFlowDaily,
    SectorMember,
    SectorMeta,
    ZtPool,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from scripts.backfill_sector_daily_metrics import backfill

LOOP_SCOPE = "session"
NOW = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)

# 专属探针 kind：生产只写 industry/concept/sw1/sw2，这里用一个不会与真实采集
# 撞车的值，把 refresh 的横截面（sector_daily/sector_meta）锁在探针数据上。
KIND = "sdm_probe"

# 选未来交易日，共享开发库里肯定没有这些日期的采集数据（含 zt_pool）。
# 2029-12-31（周一）的上一交易日是 2029-12-28（周五）；2027 起没有休市表，
# `previous_trading_day` 按「周一至周五」兜底，结果确定。
TARGET = date(2029, 12, 31)
PREVIOUS = date(2029, 12, 28)
HISTORY = [
    date(2029, 12, 24),
    date(2029, 12, 25),
    date(2029, 12, 26),
    date(2029, 12, 27),
    date(2029, 12, 28),
]
BOARD_A = "BKTST_SDM_A"
BOARD_B = "BKTST_SDM_B"
BOARD_C = "BKTST_SDM_C"
BOARD_MISSING = "BKTST_SDM_M"  # 只在 sector_meta，当日无快照
BOARDS = (BOARD_A, BOARD_B, BOARD_C, BOARD_MISSING)
ZT_CODES = ("BKTST_SDM_ZT1", "BKTST_SDM_ZT2", "BKTST_SDM_ZT3")


# ---------------------------------------------------------------- 纯函数


def test_rank_pct_series_matches_read_side_formula():
    shares = {
        "A": Decimal("0.10"),
        "B": Decimal("0.05"),
        "C": Decimal("0.02"),
    }
    ranks = rank_pct_series(shares)
    assert ranks == {
        "A": Decimal("1.0000"),
        "B": Decimal("0.5000"),
        "C": Decimal("0.0000"),
    }
    # 读侧会把 sector_meta 里当日缺失的板块计入分母（追加在末尾）。
    assert rank_pct_series(shares, total_boards=5)["B"] == Decimal("0.7500")


def test_rank_pct_series_breaks_share_ties_by_amount_then_code():
    # share 都是 4 位小数，真实并列；amount 是未舍入的排序依据。
    shares = {"A": Decimal("0.05"), "B": Decimal("0.05"), "C": Decimal("0.02")}
    amounts = {"A": Decimal(50000), "B": Decimal(50001), "C": Decimal(20000)}
    ranks = rank_pct_series(shares, total_boards=4, tie_breakers=amounts)
    assert ranks == {
        "B": Decimal("1.0000"),
        "A": Decimal("0.6667"),
        "C": Decimal("0.3333"),
    }
    # amount 也并列时才按 board_code 升序，保证重复跑结果一致。
    same = rank_pct_series(
        {"B": Decimal("0.05"), "A": Decimal("0.05")},
        tie_breakers={"A": Decimal(1), "B": Decimal(1)},
    )
    assert same == {"A": Decimal("1.0000"), "B": Decimal("0.0000")}


def test_rank_pct_series_single_board_is_one():
    assert rank_pct_series({"A": Decimal("0.1")}) == {"A": Decimal("1.0000")}


def test_share_delta_subtracts_previous_trading_day():
    assert share_delta(Decimal("0.0500"), Decimal("0.0400")) == Decimal("0.0100")
    assert share_delta(Decimal("0.0400"), Decimal("0.0500")) == Decimal("-0.0100")


def test_share_delta_missing_side_is_none_not_zero():
    assert share_delta(None, Decimal("0.04")) is None
    assert share_delta(Decimal("0.05"), None) is None


def test_share_delta_quantizes_to_four_places():
    assert share_delta(Decimal("0.05001"), Decimal("0.04002")) == Decimal("0.0100")


# ---------------------------------------------------------------- 真库写路径


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（ARENA_TEST_DATABASE_URL）：{exc}")


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(delete(ZtPool).where(ZtPool.code.in_(ZT_CODES)))
        await session.execute(
            delete(SectorMember).where(SectorMember.board_code.in_(BOARDS))
        )
        await session.execute(
            delete(SectorFlowDaily).where(SectorFlowDaily.board_code.in_(BOARDS))
        )
        await session.execute(
            delete(SectorDaily).where(SectorDaily.board_code.in_(BOARDS))
        )
        await session.execute(
            delete(SectorMeta).where(SectorMeta.board_code.in_(BOARDS))
        )
        await session.commit()


def _daily(code: str, day: date, share: str, amount: str) -> SectorDaily:
    return SectorDaily(
        board_code=code,
        board_name=f"探针{code}",
        kind=KIND,
        trade_date=day,
        share=Decimal(share),
        amount=Decimal(amount),
        ingested_at=NOW,
        source="test",
    )


async def _seed() -> None:
    async with session_scope() as session:
        session.add_all(
            [
                SectorMeta(board_code=code, board_name=f"探针{code}", kind=KIND)
                for code in BOARDS
            ]
        )
        # 5 个历史交易日：A/B 都有 0.04；C 在上一交易日（10-30）缺行。
        for day in HISTORY:
            session.add_all(
                [
                    _daily(BOARD_A, day, "0.04", "40000"),
                    _daily(BOARD_B, day, "0.04", "40000"),
                ]
            )
            if day != PREVIOUS:
                session.add(_daily(BOARD_C, day, "0.04", "40000"))
        # 目标日：A/B 的 share 都四舍五入到 0.05，但 amount B 略大 → B 排第一。
        session.add_all(
            [
                _daily(BOARD_A, TARGET, "0.05", "50000"),
                _daily(BOARD_B, TARGET, "0.05", "50001"),
                _daily(BOARD_C, TARGET, "0.02", "20000"),
            ]
        )
        session.add_all(
            [
                SectorFlowDaily(
                    board_code=BOARD_A,
                    trade_date=TARGET,
                    main_net=Decimal("123.45"),
                    ingested_at=NOW,
                    source="test",
                ),
                SectorFlowDaily(
                    board_code=BOARD_C,
                    trade_date=TARGET,
                    main_net=Decimal("-67.89"),
                    ingested_at=NOW,
                    source="test",
                ),
                ZtPool(code=ZT_CODES[0], trade_date=TARGET, name="涨停一", ingested_at=NOW),
                ZtPool(code=ZT_CODES[1], trade_date=TARGET, name="涨停二", ingested_at=NOW),
            ]
        )
        session.add_all(
            [
                SectorMember(board_code=BOARD_A, code=ZT_CODES[0], ingested_at=NOW),
                SectorMember(board_code=BOARD_A, code=ZT_CODES[1], ingested_at=NOW),
                SectorMember(board_code=BOARD_B, code=ZT_CODES[2], ingested_at=NOW),
                SectorMember(board_code=BOARD_C, code="BKTST_SDM_ZT4", ingested_at=NOW),
            ]
        )
        await session.commit()


async def _daily_rows() -> dict[str, SectorDaily]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(SectorDaily).where(
                    SectorDaily.kind == KIND,
                    SectorDaily.trade_date == TARGET,
                    SectorDaily.board_code.in_(BOARDS),
                )
            )
        ).scalars()
        return {row.board_code: row for row in rows}


async def _refresh(day: date = TARGET) -> dict[str, int]:
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        stats = await repo.refresh_sector_daily_metrics(day, kinds=[KIND])
        await session.commit()
        return stats


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_refresh_writes_five_columns_with_read_side_semantics():
    await _require_db()
    await _cleanup()
    try:
        await _seed()
        assert await _refresh() == {KIND: 3}

        rows = await _daily_rows()
        a, b, c = rows[BOARD_A], rows[BOARD_B], rows[BOARD_C]

        # rank_pct：B 的 amount 更大，和 A 的 share 并列时排前；M 计入分母。
        assert a.rank_pct == Decimal("0.6667")
        assert b.rank_pct == Decimal("1.0000")
        assert c.rank_pct == Decimal("0.3333")
        # crowd：前 5 个有数据的交易日；C 只有 4 个 → None。
        assert a.crowd == Decimal("1.250")
        assert b.crowd == Decimal("1.250")
        assert c.crowd is None
        # share_delta：C 在上一交易日无行 → None，不跨日偷算。
        assert a.share_delta == Decimal("0.0100")
        assert b.share_delta == Decimal("0.0100")
        assert c.share_delta is None
        # main_net：没有资金流行的板块保持 None。
        assert a.main_net == Decimal("123.45")
        assert b.main_net is None
        assert c.main_net == Decimal("-67.89")
        # zt_count：0 是「有涨停池、该板块 0 只」，不是缺数据。
        assert a.zt_count == 2
        assert b.zt_count == 0
        assert c.zt_count == 0
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_refresh_is_idempotent():
    await _require_db()
    await _cleanup()
    try:
        await _seed()
        await _refresh()
        first = {
            code: (
                row.rank_pct,
                row.crowd,
                row.share_delta,
                row.main_net,
                row.zt_count,
            )
            for code, row in (await _daily_rows()).items()
        }
        await _refresh()
        second = {
            code: (
                row.rank_pct,
                row.crowd,
                row.share_delta,
                row.main_net,
                row.zt_count,
            )
            for code, row in (await _daily_rows()).items()
        }
        assert second == first
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_refresh_keeps_zt_count_null_without_zt_pool():
    await _require_db()
    await _cleanup()
    try:
        await _seed()
        # HISTORY[3]（未来日期）全库都没有 zt_pool 数据：zt_count 必须是 NULL，不能写 0。
        await _refresh(HISTORY[3])
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(SectorDaily.board_code, SectorDaily.zt_count, SectorDaily.main_net)
                    .where(
                        SectorDaily.kind == KIND,
                        SectorDaily.trade_date == HISTORY[3],
                        SectorDaily.board_code.in_(BOARDS),
                    )
                )
            ).all()
        assert rows
        assert all(row.zt_count is None for row in rows)
        assert all(row.main_net is None for row in rows)
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_refresh_empty_day_updates_nothing():
    await _require_db()
    await _cleanup()
    try:
        assert await _refresh(date(2030, 2, 1)) == {KIND: 0}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_backfill_is_idempotent_and_reports_counts():
    await _require_db()
    await _cleanup()
    try:
        await _seed()
        first = await backfill(apply=True, start=TARGET, end=TARGET, kinds=(KIND,))
        assert first["rows_updated"] == 3
        assert first["delta"]["rank_pct"] == 3
        assert first["delta"]["crowd"] == 2
        assert first["delta"]["share_delta"] == 2
        assert first["delta"]["main_net"] == 2
        assert first["delta"]["zt_count"] == 3

        snapshot = {
            code: (
                row.rank_pct,
                row.crowd,
                row.share_delta,
                row.main_net,
                row.zt_count,
            )
            for code, row in (await _daily_rows()).items()
        }
        second = await backfill(apply=True, start=TARGET, end=TARGET, kinds=(KIND,))
        assert second["rows_updated"] == 3
        after = {
            code: (
                row.rank_pct,
                row.crowd,
                row.share_delta,
                row.main_net,
                row.zt_count,
            )
            for code, row in (await _daily_rows()).items()
        }
        assert after == snapshot
    finally:
        await _cleanup()
