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
from app.marketdata.infrastructure.container import market_repo_scope
from app.marketdata.infrastructure.db_snapshot import DbSnapshotAdapter
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from scripts.backfill_lhb_derived import recompute_day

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
async def test_mixed_batch_rewrites_target_derived_and_preserves_stray_derived(
    caplog: pytest.LogCaptureFixture,
):
    """目标日 + 顺带日混合（批内含重复主键）：派生只重写目标日，顺带日派生行原样保留。

    真库版组合锁（假 repo 版见 `test_lhb_sync_window.py::
    test_mixed_trade_dates_rewrites_only_target_day_derived`）：P2-2 之前 `SyncLhb`
    按 `derive_lhb_by_day` 的每个交易日各调一次 `replace_lhb_derived`，把顺带日既有
    派生行整日删掉重写——本用例在顺带日个股统计与 `record_count=7` 上红。raw 层同时
    锁 P8 删除面：目标日整日替换、顺带日只精确替换本批键。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _raw_row(TARGET, "A1", "目标日旧行"),
            _raw_row(STRAY, "S1", "顺带日旧行"),
            _raw_row(STRAY, "S2", "顺带日仅库内"),
            _stock_stat(TARGET, "600000", "A1"),
            _stock_stat(STRAY, "600002", "S1"),
            _org(TARGET, "600000"),
            _org(STRAY, "600002"),
            _market(TARGET, 99),
            _market(STRAY, 7),
        )

        with caplog.at_level(logging.WARNING):
            result = await _run(
                [
                    _detail("B1", code="600001", name="目标日新行"),
                    _detail("B1", code="600001", name="目标日重复行"),  # 重复键：保留第一条
                    _detail("S3", day=STRAY, code="600002", name="顺带日新行"),
                ]
            )

        raw, stats, orgs, market = await _snapshot()
        # raw：目标日整日替换（A1 被带走）；顺带日只精确替换本批键——S1 不在本批、留下，
        # S3 新增；重复键在用例入口去重，B1 只写一条。
        assert raw == {
            (TARGET, "B1"): "目标日新行",
            (STRAY, "S1"): "顺带日旧行",
            (STRAY, "S2"): "顺带日仅库内",
            (STRAY, "S3"): "顺带日新行",
        }
        # 派生：目标日整日重写（旧行被带走；本批无席位 → org 空）；顺带日不写不删。
        assert stats == {(TARGET, "600001"): "B1", (STRAY, "600002"): "S1"}
        assert orgs == {(STRAY, "600002", "机构专用"): Decimal(1)}
        assert market == {TARGET: 1, STRAY: 7}
        assert result.fact is not None
        assert result.fact["records"] == 2  # 重复键已在用例入口去重（B1 + S3）
        assert result.fact["stats"] == 1
        assert result.fact["market"] == 1
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any(
            "非目标交易日" in message and STRAY.isoformat() in message
            for message in messages
        ), f"未找到点名顺带日的 warning，实际日志：{messages}"
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_all_stray_batch_keeps_target_and_updates_only_batch_stray_rows(
    caplog: pytest.LogCaptureFixture,
):
    """全顺带日组合锁：两层都跳过目标日；顺带日 raw 只精确替换本批键、派生一行不动。

    旧实现（P8 前的 raw 层 / P9 前的派生层）会把目标日整日删空；P8 前的 raw 层还会
    按本批全部日期整日 DELETE，顺带日不在本批的 `S2` 也会被带走 → 均红。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _raw_row(TARGET, "A1", "目标日旧行"),
            _raw_row(STRAY, "S1", "顺带日旧行"),
            _raw_row(STRAY, "S2", "顺带日仅库内"),
            _stock_stat(TARGET, "600000", "A1"),
            _stock_stat(STRAY, "600002", "S1"),
            _org(TARGET, "600000"),
            _org(STRAY, "600002"),
            _market(TARGET, 99),
            _market(STRAY, 7),
        )

        with caplog.at_level(logging.WARNING):
            result = await _run([_detail("S1", day=STRAY, name="顺带日新行")])

        raw, stats, orgs, market = await _snapshot()
        assert raw == {
            (TARGET, "A1"): "目标日旧行",  # 目标日守卫：不整日删
            (STRAY, "S1"): "顺带日新行",  # 顺带日只精确替换本批键
            (STRAY, "S2"): "顺带日仅库内",  # 不在本批 → 留下
        }
        # 派生层整体跳过：两天的既有派生行都原样保留。
        assert stats == {(TARGET, "600000"): "A1", (STRAY, "600002"): "S1"}
        assert orgs == {
            (TARGET, "600000", "机构专用"): Decimal(1),
            (STRAY, "600002", "机构专用"): Decimal(1),
        }
        assert market == {TARGET: 99, STRAY: 7}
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
async def test_empty_batch_keeps_target_raw_and_derived_rows():
    """空批：`SyncLhb` 在上游返回空列表时提前返回，不触碰任何行。

    锁行为（非本片回归）：提前返回（`missing`，「尚未发布」）在 P8/P9 之前就有，
    旧实现同样绿；仓储层的空批守卫另见
    `test_lhb_replace_delete_scope.py::test_empty_batch_touches_nothing`。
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

        result = await _run([])

        raw, stats, orgs, market = await _snapshot()
        assert raw == {(TARGET, "A1"): "目标日旧行"}
        assert stats == {(TARGET, "600000"): "A1"}
        assert orgs == {(TARGET, "600000", "机构专用"): Decimal(1)}
        assert market == {TARGET: 99}
        assert result.fact is None
        assert result.gap is not None and "尚未发布" in result.gap
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_dirty_primary_code_does_not_break_target_batch():
    """顺带日 primary 脏 code 不拖垮整批：派生只做目标日，顺带日不进入派生计算。

    P10 首版 `SyncLhb` 用 `derive_lhb_by_day(details)[target]`，会把批次里**所有**交易日
    都派生一遍——顺带日某条 primary 的 code 非法时，`_primary_details` 的
    `normalize_code` 抛 `InvalidArgument`，raw 已写但未 commit，整批回滚（基线不归一、
    能落库）。修复后只派生 `target_details`：raw 目标日整日替换、顺带日按主键精确替换
    （脏 code 原样落 raw），派生只写目标日，无异常。生产暂不可达（东财适配器先归一且按
    请求日盖章），这是上游混源 / 回放 / 未来适配器的契约防护。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(_raw_row(TARGET, "A1", "目标日旧行"))

        result = await _run(
            [
                _detail("B1", code="600001", name="目标日新行"),
                _detail("S9", day=STRAY, code="bad!!code", name="顺带日脏行"),
            ]
        )

        raw, stats, orgs, market = await _snapshot()
        assert raw == {
            (TARGET, "B1"): "目标日新行",
            (STRAY, "S9"): "顺带日脏行",  # raw 不做归一：脏 code 原样落库
        }
        assert stats == {(TARGET, "600001"): "B1"}  # 派生只写目标日
        assert orgs == {}
        assert market == {TARGET: 1}
        assert result.fact is not None
        assert result.fact["records"] == 2
        assert result.fact["stats"] == 1
        assert result.fact["market"] == 1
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


# --------------------------------------------------------------------------- #
# 重算脚本（backfill_lhb_derived）的席位缺失守卫（P11 复审 P2-1，真库）
# --------------------------------------------------------------------------- #

SEATLESS_DAY = date(2099, 3, 5)  # 独立探针日，不与上面 PROBE_DAYS 相撞


async def _seatless_cleanup() -> None:
    for model in (
        orm.LhbRecord,
        orm.LhbSeat,
        orm.LhbStockStat,
        orm.LhbOrg,
        orm.LhbMarketStat,
    ):
        async with session_scope() as session:
            await session.execute(delete(model).where(model.trade_date == SEATLESS_DAY))
            await session.commit()


async def _probe_org_rows() -> list[tuple[str, Decimal]]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    select(orm.LhbOrg.code, orm.LhbOrg.buy_amt).where(
                        orm.LhbOrg.trade_date == SEATLESS_DAY
                    )
                )
            ).all()
        )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_backfill_skips_seat_missing_day_instead_of_clearing_it():
    """record 有行、lhb_seat 无行的日期：重算必须跳过，既有派生行原样保留。

    复现（P11 复审对抗报告 §2.3）：旧守卫只看「派生三元组全空」——这种日 primary 存在、
    `stats` 非空但 `orgs=[]`，`--apply` 会把该日 `lhb_org` 整日删空（样例 74→0 行）、
    stock/market 金额列抹成 NULL，还打印成功、退出码 0。本用例断言派生行保留 +
    skip 原因点名「席位缺失」，旧实现必红（org 行被删、skipped 为 None）。

    守卫在写库 scope 打开之前（结构不变）：跳过时不可能已经动过任何表。
    """
    await _require_db()
    await _seatless_cleanup()
    try:
        await _seed(
            orm.LhbRecord(
                trade_date=SEATLESS_DAY,
                trade_id="P1",
                code=CODE,
                name="席位缺失探针票",
                is_primary=True,
                net_buy=Decimal(1000),
                buy_inst=Decimal(0),
                sell_inst=Decimal(0),
                reason="测试原因",
                ingested_at=NOW,
            ),
            orm.LhbSeat(
                trade_date=SEATLESS_DAY,
                trade_id="P1",
                side="sell",
                rank=1,
                code=CODE,
                seat_name="机构专用",
                seat_type="inst",
                buy=Decimal(0),
                sell=Decimal(777),
                net=Decimal(-777),
                ingested_at=NOW,
            ),
            _stock_stat(SEATLESS_DAY, CODE, "P1"),
            orm.LhbOrg(
                trade_date=SEATLESS_DAY,
                code=CODE,
                explanation="机构专用",
                buy_amt=Decimal(999),  # 特征值：若被整日重写/删空，这行不会原样回来
                sell_amt=Decimal(0),
                net_amt=Decimal(999),
                buy_times=1,
                sell_times=0,
                ingested_at=NOW,
            ),
            _market(SEATLESS_DAY, 1),
        )
        # 模拟「席位采集不完整」：删掉该日 raw 席位行，只留 record。
        async with session_scope() as session:
            await session.execute(
                delete(orm.LhbSeat).where(orm.LhbSeat.trade_date == SEATLESS_DAY)
            )
            await session.commit()

        outcome = await recompute_day(
            SEATLESS_DAY,
            details_for=DbSnapshotAdapter(session_scope).get_lhb_detail,
            open_repo=market_repo_scope,
            apply=True,
            ingested_at=NOW,
        )

        assert outcome.skipped is not None, f"席位缺失日不允许直接重写（旧实现会清空），got {outcome}"
        assert "席位缺失" in outcome.skipped
        assert "record 1" in outcome.skipped  # 点名 record 条数，供人判断采集缺口
        assert not outcome.written
        # 派生行原样保留：特征 org 行仍在且值未变，stock/market 也没被抹。
        assert await _probe_org_rows() == [(CODE, Decimal(999))]
        async with session_scope() as session:
            stock = (
                await session.execute(
                    select(orm.LhbStockStat.trade_date).where(
                        orm.LhbStockStat.trade_date == SEATLESS_DAY
                    )
                )
            ).all()
            market = (
                await session.execute(
                    select(orm.LhbMarketStat.trade_date).where(
                        orm.LhbMarketStat.trade_date == SEATLESS_DAY
                    )
                )
            ).all()
            rec = (
                await session.execute(
                    select(orm.LhbRecord.trade_id).where(
                        orm.LhbRecord.trade_date == SEATLESS_DAY
                    )
                )
            ).scalars().all()
        assert stock and market, "守卫跳过时三张派生表都必须原样保留"
        assert list(rec) == ["P1"], "raw 不许被动"
    finally:
        await _seatless_cleanup()
