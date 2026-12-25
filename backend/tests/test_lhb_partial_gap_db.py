"""龙虎榜 partial 收口的真库链路（C 路线评审 F1，与 `lhb_landed` / 调度续跑对齐）。

覆盖三段事实：
1. partial 批次落库：行照写，但 `market_data_gap`（data_point=lhb, code=partial）
   写未收口行，fact 带 `skipped="fetch_failed"`（调度器 `_needs_another_round`
   据此在 17:00–20:00 窗口内继续轮询），且 `SqlSyncRepository.lhb_landed` 仍判
   「未完整落库」（注入：退回「有行即 landed」→ 本用例红）；
2. 后续完整批次落库 → 缺口行 resolve、`lhb_landed` 转 True，skip_if_landed 命中
   后不再爬上游；
3. 端口未实现 `get_lhb_batch`（完整性契约缺失）→ 保守按 partial，不声明完整落库。

「库里原有行、下一轮覆盖」只有真库看得见，沿用 `test_lhb_derived_guard.py` 的
2099 年探针日期 + 用例后清理。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.marketdata.application.sync import SyncLhb
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE
from app.marketdata.domain.models import LhbBatch, LhbDetail
from app.marketdata.infrastructure import models as orm
from app.marketdata.infrastructure.gap_recorder import SqlGapRecorder
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.system.application.scheduler import _needs_another_round

LOOP_SCOPE = "session"

DAY = date(2099, 3, 4)  # 探针日：与真实行情永不撞日
NOW = datetime(2099, 3, 4, 17, 0, tzinfo=UTC)
CODE = "600999"


def _detail(trade_id: str, code: str = CODE, net: int = 1_000_000) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="探针股",
        trade_date=DAY,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(10_000_000),
        net_buy=Decimal(net),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="探针原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
    )


class _BatchPort:
    def __init__(self, batch: LhbBatch) -> None:
        self.batch = batch
        self.calls = 0

    async def get_lhb_batch(self, trade_date: date) -> LhbBatch:
        self.calls += 1
        return self.batch


class _ListOnlyPort:
    """旧契约端口：只有 `get_lhb_detail`，给不出完整性元数据。"""

    def __init__(self, details: list[LhbDetail]) -> None:
        self.details = details
        self.calls = 0

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        self.calls += 1
        return list(self.details)


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(select(1))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"partial 收口要落到真库才成立：{exc}")


async def _cleanup() -> None:
    for model in (
        orm.LhbRecord,
        orm.LhbSeat,
        orm.LhbStockStat,
        orm.LhbOrg,
        orm.LhbMarketStat,
    ):
        async with session_scope() as session:
            await session.execute(delete(model).where(model.trade_date == DAY))
    async with session_scope() as session:
        await session.execute(
            delete(orm.MarketDataGap).where(
                orm.MarketDataGap.trade_date == DAY,
                orm.MarketDataGap.data_point == LHB_DATA_POINT,
            )
        )
        await session.commit()


async def _open_partial_gap() -> int:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(orm.MarketDataGap.id).where(
                    orm.MarketDataGap.trade_date == DAY,
                    orm.MarketDataGap.data_point == LHB_DATA_POINT,
                    orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                    orm.MarketDataGap.resolved_at.is_(None),
                )
            )
        ).all()
    return len(rows)


async def _landed() -> bool:
    async with session_scope() as session:
        return await SqlSyncRepository(session).lhb_landed(DAY)


async def test_partial_batch_lands_rows_but_not_landed():
    await _require_db()
    await _cleanup()
    port = _BatchPort(
        LhbBatch(
            details=(_detail("P1"),),
            partial_reports=("RPT_BILLBOARD_DAILYDETAILSSELL",),
        )
    )
    recorder = SqlGapRecorder()
    async with session_scope() as session:
        result = await SyncLhb(port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY
        )
        await session.commit()

    try:
        assert result.fact is not None
        # 行落了，但回执声明「没跑完」：调度器窗口判据必须续跑（注入：fact 不带
        # skipped / landed 判据不看缺口 → 这两条断言红）。
        assert result.fact["skipped"] == "fetch_failed"
        assert result.fact["partial_reports"] == ["RPT_BILLBOARD_DAILYDETAILSSELL"]
        assert result.fact["records"] == 1
        assert _needs_another_round(result.fact) is True
        assert await _open_partial_gap() == 1
        assert await _landed() is False
    finally:
        await _cleanup()


async def test_next_complete_batch_resolves_gap_and_stops_polling():
    await _require_db()
    await _cleanup()
    recorder = SqlGapRecorder()
    partial_port = _BatchPort(
        LhbBatch(details=(_detail("P1"),), partial_reports=("RPT_BILLBOARD_DAILYDETAILSBUY",))
    )
    async with session_scope() as session:
        await SyncLhb(partial_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY
        )
        await session.commit()
    assert await _open_partial_gap() == 1

    # 窗口下一轮：lhb_landed=False → 必须重新爬上游（skip_if_landed 不拦 partial 日）。
    full_port = _BatchPort(LhbBatch(details=(_detail("P2", net=2_000_000),)))
    async with session_scope() as session:
        result = await SyncLhb(full_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY, skip_if_landed=True
        )
        await session.commit()
    assert full_port.calls == 1
    assert result.fact is not None and "skipped" not in result.fact
    assert await _open_partial_gap() == 0
    assert await _landed() is True

    # 再下一轮：已完整落库 → 不再爬上游。
    idle_port = _BatchPort(LhbBatch(details=()))
    async with session_scope() as session:
        result = await SyncLhb(idle_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY, skip_if_landed=True
        )
    assert idle_port.calls == 0
    assert result.fact == {"trade_date": DAY.isoformat(), "landed": True}
    await _cleanup()


async def test_port_without_batch_contract_is_conservatively_partial():
    """端口没实现 `get_lhb_batch`：不能把未知当完整——按 partial 落缺口，等补齐契约。"""
    await _require_db()
    await _cleanup()
    port = _ListOnlyPort([_detail("L1")])
    async with session_scope() as session:
        result = await SyncLhb(
            port, SqlSyncRepository(session), SqlGapRecorder()
        ).execute(trade_date=DAY)
        await session.commit()

    try:
        assert result.fact is not None
        assert result.fact["skipped"] == "fetch_failed"
        assert result.fact["partial_reports"] == ["contract_unknown"]
        assert await _open_partial_gap() == 1
        assert await _landed() is False
    finally:
        await _cleanup()
