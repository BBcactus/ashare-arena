"""龙虎榜 partial 收口的真库链路（C 路线评审 F1，与 `lhb_landed` / 调度续跑对齐）。

覆盖三段事实：
1. partial 批次落库：行照写，但 `market_data_gap`（data_point=lhb, code=partial）
   写未收口行，fact 带 `skipped="fetch_failed"`（调度器 `_needs_another_round`
   据此在 17:00–20:00 窗口内继续轮询），且 `SqlSyncRepository.lhb_landed` 仍判
   「未完整落库」（注入：退回「有行即 landed」→ 本用例红）；
2. 后续完整批次落库 → 缺口行 resolve、`lhb_landed` 转 True，skip_if_landed 命中
   后不再爬上游；
3. 端口未实现 `get_lhb_batch`（完整性契约缺失）→ 保守按 partial，不声明完整落库；
4. 第 6 轮 P3：**列表读侧**（EastmoneyAdapter.get_dragon_tiger）未取尽同样落
   `(lhb, partial)` 未收口行并翻转 `lhb_landed`（读侧只记不 resolve）。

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
# 读侧探针日必须是**早于当下**的过去日：`snapshot_as_of` 拒未来交易日
# （as_of 不能晚于当下）；2099 探针日只适用于不经 as_of 校验的采集路径。
# 一次性空库（`c6r_*`）里该日无真实行情，不与其他用例撞日。
READ_DAY = date(2025, 3, 4)
NOW = datetime(2099, 3, 4, 17, 0, tzinfo=UTC)
CODE = "600999"


def _detail(
    trade_id: str, code: str = CODE, net: int = 1_000_000, trade_date: date = DAY
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="探针股",
        trade_date=trade_date,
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
            await session.execute(
                delete(model).where(model.trade_date.in_([DAY, READ_DAY]))
            )
    async with session_scope() as session:
        await session.execute(
            delete(orm.MarketDataGap).where(
                orm.MarketDataGap.trade_date == DAY,
                orm.MarketDataGap.data_point == LHB_DATA_POINT,
                orm.MarketDataGap.trade_date.in_([DAY, READ_DAY]),
            )
        )
        await session.commit()


async def _open_partial_gap(day: date = DAY) -> int:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(orm.MarketDataGap.id).where(
                    orm.MarketDataGap.trade_date == day,
                    orm.MarketDataGap.data_point == LHB_DATA_POINT,
                    orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                    orm.MarketDataGap.resolved_at.is_(None),
                )
            )
        ).all()
    return len(rows)


async def _landed(day: date = DAY) -> bool:
    async with session_scope() as session:
        return await SqlSyncRepository(session).lhb_landed(day)


async def test_dragon_tiger_read_side_lands_open_partial_gap_row():
    """第 6 轮评审 P3：列表读侧未取尽 → 真库落未收口 `(lhb, partial)` 行并翻转已发布口径。

    前几条用例验采集侧 SyncLhb 收口；本条验**读侧**（东财适配器直查，REST/MCP
    列表入口同出口）经同一记录器落行：先完整落库（缺口零行、landed=True），
    再来一次未取尽的读——首屏行照还、缺口行落库、`lhb_landed` 翻 False。
    摘掉读侧缺口写入（`_record_dragon_tiger_partial_gap` 调用）时本用例红。
    语义注记：读侧只记**不**自动 resolve——历史日若采集窗口已关，这行会留到
    下一次该日重采收口，或在管理端人工处理；宁可把「读到过不完整」保守挂起，
    也不让一次侥幸取尽替采集侧提前合上缺口。
    """
    await _require_db()
    await _cleanup()
    import httpx

    from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
    from app.shared.kernel.errors import DataUnavailable

    recorder = SqlGapRecorder()
    try:
        # 底座：一个完整批次已落库——缺口零行、当天判已发布。
        async with session_scope() as session:
            await SyncLhb(
                _BatchPort(LhbBatch(details=(_detail("L1", trade_date=READ_DAY),))),
                SqlSyncRepository(session),
                recorder,
            ).execute(trade_date=READ_DAY)
            await session.commit()
        assert await _open_partial_gap(READ_DAY) == 0
        assert await _landed(READ_DAY) is True

        # 读侧一次未取尽（第 2 页失败）：首屏行仍返回，但缺口行必须落库。
        adapter = EastmoneyAdapter(
            httpx.AsyncClient(), install_edge=False, lhb_gap_recorder=SqlGapRecorder()
        )

        async def fake_get_json(url: str, params: dict[str, str], *, endpoint: str):
            if int(params["pageNumber"]) == 1:
                return {
                    "result": {
                        "count": 600,
                        "data": [
                            {
                                "TRADE_ID": "R1",
                                "SECURITY_CODE": CODE,
                                "SECURITY_NAME_ABBR": "探针股",
                                "BILLBOARD_NET_AMT": 100,
                                "EXPLANATION": "探针原因",
                                "CLOSE_PRICE": 10.0,
                                "CHANGE_RATE": 0.05,
                            }
                        ],
                    }
                }
            raise DataUnavailable("stub: 第 2 页失败")

        adapter._get_json = fake_get_json  # type: ignore[method-assign]
        rows = await adapter.get_dragon_tiger(READ_DAY)

        assert len(rows) == 1  # 首屏行照还（不是整报失败）
        assert await _open_partial_gap(READ_DAY) == 1  # 真库落行（假记录器用例只验调用）
        assert await _landed(READ_DAY) is False  # 「已发布」判据随之翻转
    finally:
        await _cleanup()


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
