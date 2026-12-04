"""派生层目标日守卫（P9）：本批不含目标日明细时，不重写目标日派生统计。

raw 明细层 `replace_lhb` 在 `no_target_rows` 批次下已跳过目标日整日删（P8 复审），
但 `SyncLhb.execute` 仍会用 `derive_lhb_by_day` 的目标日空组调用
`replace_lhb_derived`，把目标日既有派生行删空——两层在异常输入下不对称。P9 在
用例层补同一守卫：没有目标日明细就跳过派生重写、保留既有行并点名
（`no_target_rows`，与 raw 层同一原因串）。

「库里原有、本批没写」的派生行只有真库看得见，所以用真 `AsyncSession` +
2099 年探针日期（与真实行情永不撞日），用例结束清理。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.marketdata.application.sync import SyncLhb
from app.marketdata.domain.models import LhbDetail
from app.marketdata.infrastructure import models as orm
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"

TARGET = date(2099, 2, 3)  # 本批「完整覆盖」的目标交易日
STRAY = date(2099, 2, 4)  # 上游混进来的顺带交易日
CODE = "600000"
PROBE_DAYS = (TARGET, STRAY)
NOW = datetime(2099, 2, 3, 17, 0, tzinfo=UTC)


def _detail(trade_id: str, *, day: date = TARGET, code: str = CODE, name: str = "本批新行") -> LhbDetail:
    return LhbDetail(
        code=code,
        name=name,
        trade_date=day,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(1000000),
        net_buy=Decimal(0),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="测试原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
    )


class _Port:
    """只实现 `get_lhb_detail`：`SyncLhb.execute` 的取数入口。"""

    def __init__(self, details: list[LhbDetail]) -> None:
        self.details = details

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        return list(self.details)


def _raw_row(day: date, trade_id: str, name: str) -> orm.LhbRecord:
    return orm.LhbRecord(
        trade_date=day, trade_id=trade_id, code=CODE, name=name, ingested_at=NOW
    )


def _stock_stat(day: date, code: str, trade_id: str) -> orm.LhbStockStat:
    return orm.LhbStockStat(
        trade_date=day, code=code, primary_trade_id=trade_id, ingested_at=NOW
    )


def _org(day: date, code: str) -> orm.LhbOrg:
    return orm.LhbOrg(
        trade_date=day,
        code=code,
        explanation="机构专用",
        buy_amt=Decimal(1),
        sell_amt=Decimal(0),
        net_amt=Decimal(1),
        buy_times=1,
        sell_times=0,
        ingested_at=NOW,
    )


def _market(day: date, record_count: int) -> orm.LhbMarketStat:
    return orm.LhbMarketStat(
        trade_date=day,
        lhb_count=1,
        record_count=record_count,
        net_amt=Decimal(1),
        top_net=[],
        metrics={},
        ingested_at=NOW,
    )


async def _require_db() -> None:
    """连不上真库就 skip（同 `test_lhb_replace_delete_scope.py`）。"""
    try:
        async with session_scope() as session:
            await session.execute(select(1))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"派生层守卫要落到真库才看得出（backend/.env 的 DATABASE_URL）：{exc}")


async def _seed(*rows) -> None:
    async with session_scope() as session:
        session.add_all(list(rows))
        await session.commit()


async def _cleanup() -> None:
    for model in (
        orm.LhbRecord,
        orm.LhbSeat,
        orm.LhbStockStat,
        orm.LhbOrg,
        orm.LhbMarketStat,
    ):
        async with session_scope() as session:
            await session.execute(delete(model).where(model.trade_date.in_(PROBE_DAYS)))
            await session.commit()


async def _snapshot() -> tuple[dict, dict, dict, dict]:
    """探针日期的 raw / 个股统计 / 营业部统计 / 市场统计快照。"""
    async with session_scope() as session:
        raw = (
            await session.execute(
                select(
                    orm.LhbRecord.trade_date, orm.LhbRecord.trade_id, orm.LhbRecord.name
                ).where(orm.LhbRecord.trade_date.in_(PROBE_DAYS))
            )
        ).all()
        stats = (
            await session.execute(
                select(
                    orm.LhbStockStat.trade_date,
                    orm.LhbStockStat.code,
                    orm.LhbStockStat.primary_trade_id,
                ).where(orm.LhbStockStat.trade_date.in_(PROBE_DAYS))
            )
        ).all()
        orgs = (
            await session.execute(
                select(
                    orm.LhbOrg.trade_date,
                    orm.LhbOrg.code,
                    orm.LhbOrg.explanation,
                    orm.LhbOrg.buy_amt,
                ).where(orm.LhbOrg.trade_date.in_(PROBE_DAYS))
            )
        ).all()
        market = (
            await session.execute(
                select(orm.LhbMarketStat.trade_date, orm.LhbMarketStat.record_count).where(
                    orm.LhbMarketStat.trade_date.in_(PROBE_DAYS)
                )
            )
        ).all()
    return (
        {(day, tid): name for day, tid, name in raw},
        {(day, code): tid for day, code, tid in stats},
        {(day, code, explanation): buy for day, code, explanation, buy in orgs},
        {day: count for day, count in market},
    )


async def _run(details: list[LhbDetail]):
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        return await SyncLhb(_Port(details), repo).execute(trade_date=TARGET)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_all_stray_batch_preserves_target_derived_rows(
    caplog: pytest.LogCaptureFixture,
):
    """全顺带日批次：目标日 raw 明细与派生行都必须原样保留（P9 核心断言）。

    故障注入点：守卫之前 `SyncLhb` 用目标日空组调用 `replace_lhb_derived`，把
    `lhb_stock_stat` / `lhb_org` / `lhb_market_stat` 的目标日行整日删掉且不补——
    本用例在派生行断言上红，且没有 `no_target_rows` 日志。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _raw_row(TARGET, "A1", "目标日旧行"),
            _stock_stat(TARGET, CODE, "A1"),
            _org(TARGET, CODE),
            _market(TARGET, 1),
        )

        with caplog.at_level(logging.WARNING):
            result = await _run([_detail("S1", day=STRAY, name="顺带日新行")])

        raw, stats, orgs, market = await _snapshot()
        # raw 层守卫（P8）：目标日既有明细留下，顺带日新行写入。
        assert raw == {
            (TARGET, "A1"): "目标日旧行",
            (STRAY, "S1"): "顺带日新行",
        }
        # 派生层守卫（P9）：目标日既有派生行必须原样保留（旧实现被空组整日删掉 → 红）。
        assert stats == {(TARGET, CODE): "A1"}
        assert orgs == {(TARGET, CODE, "机构专用"): Decimal(1)}
        assert market == {TARGET: 1}

        assert result.fact is not None
        assert result.fact["stats"] == 0
        assert result.fact["market"] == 0
        assert result.fact["orgs"] == 0
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any(
            "no_target_rows" in message and TARGET.isoformat() in message
            for message in messages
        ), f"未找到点名目标日与 no_target_rows 的 warning，实际日志：{messages}"
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_target_day_batch_still_rewrites_target_derived_rows():
    """目标日有明细时行为不变：整日替换目标日派生行，库里旧统计被带走。

    防「修过头」的反向断言：若守卫扩成「顺带日输入就不重写」或派生重写被整体跳过，
    旧 code `600000` 的个股/营业部统计与 `record_count=99` 的市场统计会留在库里。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _raw_row(TARGET, "A1", "目标日旧行"),
            _stock_stat(TARGET, "600000", "A1"),
            _org(TARGET, "600000"),
            _market(TARGET, 99),
        )

        result = await _run([_detail("B1", code="600001", name="目标日新行")])

        raw, stats, orgs, market = await _snapshot()
        assert raw == {(TARGET, "B1"): "目标日新行"}
        assert stats == {(TARGET, "600001"): "B1"}
        assert orgs == {}
        assert market == {TARGET: 1}
        assert result.fact is not None
        assert result.fact["stats"] == 1
        assert result.fact["market"] == 1
    finally:
        await _cleanup()
