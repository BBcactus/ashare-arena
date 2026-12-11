"""两融缺口当日可见（issue 交付项 D）。

`margin_trade_daily` 的上游只给最近 5 个交易日（T+1 发布）：窗口内漏采下一轮能自愈，
但任务失败仍必须**当天**可见（否则可能一路拖出窗口）。所以失败必须
**当天**可见：`run_sync` 的缺口收口（P3 `market_data_gap`）要写一行、并发一条
`system.data_gap` 事件，16:30 的新鲜度守卫再把它折成 fail 告警。

用共享真库验证 SQL/事件语义；数据点与交易日用探针值，用例结束清理，不碰真数据。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text

from app.marketdata.application import sync_runner
from app.marketdata.infrastructure.gap_recorder import SqlGapRecorder
from app.marketdata.infrastructure.models import MarginTradeDaily, MarketDataGap
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.events.infrastructure.models import Event
from app.shared.infra.db import session_scope
from app.shared.kernel.result import missing
from app.shared.kernel.time import CN_TZ

LOOP_SCOPE = "session"
#: 探针交易日：远早于真实数据，清理时按它精确删除。
PROBE_DAY = date(1999, 1, 4)
PROBE_MOMENT = datetime(1999, 1, 4, 16, 25, tzinfo=CN_TZ)
DEDUPE_KEY = f"gap:{PROBE_DAY.isoformat()}:margin:"


class _Container:
    """`run_sync` 只用到缺口记录器；采集用例被替换成返回 gap 的假实现。"""

    gap_recorder = SqlGapRecorder()
    eastmoney = None
    calendar = None


@asynccontextmanager
async def _fake_scope():
    yield object()


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(MarketDataGap).where(
                MarketDataGap.trade_date == PROBE_DAY,
                MarketDataGap.data_point == "margin",
            )
        )
        await session.execute(delete(Event).where(Event.dedupe_key == DEDUPE_KEY))
        # `has_trade_data` 用例会往探针日插 `margin_trade_daily` 行（断言失败时
        # rollback 可能没执行到），按探针日精确清掉，避免污染下次运行。
        await session.execute(
            delete(MarginTradeDaily).where(MarginTradeDaily.trade_date == PROBE_DAY)
        )
        await session.commit()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_margin_failure_writes_gap_row_and_data_gap_event(monkeypatch) -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:

        class _FailingMargin:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def execute(self, *, trade_date=None, days: int = 5):
                return missing(
                    "两融汇总不可用：所有源均失败", evidence="datacenter", as_of=PROBE_MOMENT
                )

        monkeypatch.setattr(sync_runner, "SyncMarginTrade", _FailingMargin)
        monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: object())

        results = await sync_runner.run_sync(
            _Container(),
            ["margin"],
            session_scope=_fake_scope,
            trade_date=PROBE_DAY,
            now=PROBE_MOMENT,
        )

        assert results["margin"]["fact"] is None

        async with session_scope() as session:
            gaps = (
                await session.execute(
                    select(MarketDataGap).where(
                        MarketDataGap.trade_date == PROBE_DAY,
                        MarketDataGap.data_point == "margin",
                    )
                )
            ).scalars().all()
            events = (
                await session.execute(
                    select(Event).where(Event.dedupe_key == DEDUPE_KEY)
                )
            ).scalars().all()

        assert len(gaps) == 1
        assert gaps[0].error_type == "all_sources_failed"
        assert gaps[0].resolved_at is None
        assert len(events) == 1, "缺口首次出现必须发一条 system.data_gap 事件"
        assert events[0].type == "system.data_gap"
        assert events[0].payload["data_point"] == "margin"
        assert events[0].payload["trade_date"] == PROBE_DAY.isoformat()
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_repository_has_trade_data_requires_valid_margin_values() -> None:
    """存在性检查只认「有金额值」的 margin 行，且未登记的数据点保守返回 False。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            assert await repo.has_trade_data("margin", PROBE_DAY) is False
            # 未登记的数据点不做表映射，按「没有数据」处理（宁可多记缺口）。
            assert await repo.has_trade_data("pools", PROBE_DAY) is False

            row = MarginTradeDaily(trade_date=PROBE_DAY)  # 全 NULL 占位不算有效行
            session.add(row)
            await session.flush()
            assert await repo.has_trade_data("margin", PROBE_DAY) is False

            row.margin_balance = Decimal(2000000000000)
            await session.flush()
            assert await repo.has_trade_data("margin", PROBE_DAY) is True
            await session.rollback()
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_repository_has_trade_data_rejects_zero_and_yi_unit_rows() -> None:
    """「有效行」必须与 `margin_amounts_look_yuan` 同口径：0 / 亿元脏行不算数据。

    只有 `IS NOT NULL` 会把 0 或亿元量级的历史脏行当成有效行，永久压掉本应可见的
    缺口；全 NULL 占位行同样不算。
    """
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            row = MarginTradeDaily(trade_date=PROBE_DAY)
            session.add(row)
            await session.flush()

            row.margin_balance = Decimal(0)
            row.margin_finance = Decimal(0)
            row.margin_securities = Decimal(0)
            await session.flush()
            assert await repo.has_trade_data("margin", PROBE_DAY) is False

            # 亿元量级脏行（旧 importer 写入过）：数量级守卫判 False。
            row.margin_balance = Decimal(19005)
            row.margin_finance = Decimal(19000)
            row.margin_securities = Decimal(5)
            await session.flush()
            assert await repo.has_trade_data("margin", PROBE_DAY) is False

            # 只要有一列是元级有效值（其余未采到），就算有效行。
            row.margin_balance = Decimal(2000000000000)
            row.margin_finance = None
            row.margin_securities = None
            await session.flush()
            assert await repo.has_trade_data("margin", PROBE_DAY) is True
            await session.rollback()
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_sql_gap_recorder_persists_structured_unit_mismatch() -> None:
    """结构化类型经 `SqlGapRecorder` 落库后仍是 unit_mismatch（不是全源失败）。

    两融单位守卫的文案含大额数字（`1900500000000.0` / `403000000000`），若走文本分类
    会被 http_5xx/blocked 抢走；调用方传结构化 `error_type` 后，写库与事件 payload
    都必须保持 unit_mismatch。
    """
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        recorder = SqlGapRecorder()
        first = await recorder.record(
            trade_date=PROBE_DAY,
            data_point="margin",
            error_type="unit_mismatch",
            detail={
                "gap": (
                    "两融金额数量级不像契约口径「元」："
                    "balance=1900500000000.0 finance=403000000000"
                )
            },
            now=PROBE_MOMENT,
        )
        assert first is True

        async with session_scope() as session:
            gap = (
                await session.execute(
                    select(MarketDataGap).where(
                        MarketDataGap.trade_date == PROBE_DAY,
                        MarketDataGap.data_point == "margin",
                    )
                )
            ).scalar_one()
            event = (
                await session.execute(
                    select(Event).where(Event.dedupe_key == DEDUPE_KEY)
                )
            ).scalar_one()

        assert gap.error_type == "unit_mismatch"
        assert event.payload["error_type"] == "unit_mismatch"
    finally:
        await _cleanup()


async def test_record_gaps_prefers_structured_error_type_from_tool_result() -> None:
    """`_record_gaps` 先读 `ToolResult.extra["error_type"]`，不再只解析中文 gap。

    全源失败的文案里会带各源原因（timeout/502）；单位守卫文案里带大额数字。
    只要调用方给了结构化类型，缺口行就按它落库。
    """
    from app.shared.kernel.result import missing

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    all_sources = missing(
        "quote 所有源均不可用：eastmoney（timeout: 请求超时）；tencent（502）",
        error_type="all_sources_failed",
        as_of=PROBE_MOMENT,
    )
    unit = missing(
        "两融金额数量级不像契约口径「元」：balance=1900500000000.0 finance=403000000000",
        error_type="unit_mismatch",
        as_of=PROBE_MOMENT,
    )

    await sync_runner._record_gaps(
        container,
        [("quote", all_sources), ("margin", unit)],
        today,
        PROBE_MOMENT,
    )

    assert recorder.error_types == ["all_sources_failed", "unit_mismatch"]


class _RecordingRecorder:
    def __init__(self) -> None:
        self.resolved: list[tuple[date, str]] = []
        self.recorded: list[tuple[date, str]] = []
        self.error_types: list[str] = []
        self.details: list[dict] = []

    async def resolve(self, *, trade_date, data_point, code="", now=None) -> int:
        self.resolved.append((trade_date, data_point))
        return 0

    async def record(self, *, trade_date, data_point, **kwargs) -> bool:
        self.recorded.append((trade_date, data_point))
        self.error_types.append(str(kwargs.get("error_type") or ""))
        self.details.append(dict(kwargs.get("detail") or {}))
        return True


async def test_record_gaps_does_not_persist_expected_skip() -> None:
    """预期内跳过（待上市新股/非 A 股代码）不落缺口，并把当天旧缺口合上。

    否则每天新增一条 `all_sources_failed`，又没有任何成功日能 resolve 它，
    数据健康页会逐日堆到 owner 清不掉（item 500）。
    """
    from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 11)
    result = ToolResult(
        fact={"trade_date": today.isoformat(), "coverage": 0.999},
        gap="3 只上游有、库内没有且没上市日（待上市/申购中）：301639, 688815, 920097",
        as_of=PROBE_MOMENT,
        extra={"gap_kind": EXPECTED_SKIP_GAP_KIND},
    )

    await sync_runner._record_gaps(
        container, [("float-shares", result)], today, PROBE_MOMENT
    )

    assert recorder.recorded == []
    assert recorder.resolved == [(today, "float-shares")]


async def test_margin_backfill_resolves_gaps_of_older_dates() -> None:
    """12-02 补回 11-30 / 12-01 后，这两天的 margin 缺口也要 resolve，不能只合上今天。"""
    from app.shared.kernel.result import ok

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    older = [date(2026, 11, 30), date(2026, 12, 1)]

    await sync_runner._record_gaps(
        container,
        [
            (
                "margin",
                ok(
                    {
                        "trade_date": older[-1].isoformat(),
                        "written_dates": [d.isoformat() for d in older],
                    },
                    as_of=PROBE_MOMENT,
                ),
            ),
            ("pool-flow", ok({"trade_date": today.isoformat(), "rows": 1}, as_of=PROBE_MOMENT)),
        ],
        today,
        PROBE_MOMENT,
    )

    assert set(recorder.resolved) == {
        (today, "margin"),
        (older[0], "margin"),
        (older[1], "margin"),
        (today, "pool-flow"),
    }
    assert recorder.recorded == []


async def test_margin_partial_success_resolves_written_dates_and_keeps_rejected() -> None:
    """margin 部分成功（有 gap 但 valid 行已写）仍要 resolve 已写日期。

    旧实现只在 `result.ok` 时 resolve：单位守卫拒掉一行、其余行照写时结果是带 gap 的
    `ok=False`，已写日期的旧缺口会留到第二天仍不可见。被拒日期不能跟着被 resolve。
    """
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    written = [date(2026, 11, 28), date(2026, 12, 1), today]
    rejected = date(2026, 11, 27)
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(written),
            "written_dates": [d.isoformat() for d in written],
        },
        gap=f"1 行金额数量级不像「元」，已跳过：{rejected.isoformat()}",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )
    assert result.ok is False  # 前提：partial 成功带 gap

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT
    )

    # 已写日期逐日 resolve，包括目标日
    assert set(recorder.resolved) == {(d, "margin") for d in written}
    # 被拒日期没有被 resolve（它的旧缺口保持未解决）
    assert (rejected, "margin") not in recorder.resolved
    # 已写日期不能新记缺口（目标日已写入 → 本轮不写 record）
    assert recorder.recorded == []


async def test_margin_t1_partial_rejection_does_not_record_target_day_gap() -> None:
    """两融 T+1：written_dates 不含 today，旧日期被拒但有效行已写 → 只记被拒日期缺口。

    目标日（today）本来就要等明天才发布；一笔旧行被单位守卫拒绝不能把「今天缺数据」
    写进缺口表，否则每天都会凭空多一条目标日 gap。但被拒日期自己的缺口必须可见
    （混合场景旧实现整条 detail 都被吞掉）。
    """
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    written = [date(2026, 11, 28), date(2026, 12, 1)]  # T+1：今天的数据明天才有
    rejected = date(2026, 11, 27)
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(written),
            "written_dates": [d.isoformat() for d in written],
            "rejected_dates": [rejected.isoformat()],
        },
        gap=f"1 行金额数量级不像「元」，已跳过：{rejected.isoformat()}",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )
    assert result.ok is False  # 前提：partial 成功带 gap

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT
    )

    # 已写日期照常 resolve，但不 resolve 目标日（本轮目标日没有写入）
    assert set(recorder.resolved) == {(d, "margin") for d in written}
    assert (today, "margin") not in recorder.resolved
    # 有效行已写 → 不新记目标日 gap；被拒日期单独记一条结构化缺口
    assert recorder.recorded == [(rejected, "margin")]
    assert recorder.details[0]["rejected_dates"] == [rejected.isoformat()]
    assert "2026-11-27" in recorder.details[0]["gap"]


async def test_explicit_date_rejected_but_other_dates_valid_records_target_gap() -> None:
    """显式 `--date` 的目标日被单位守卫拒绝、同轮其它日期有效：目标日仍要记缺口。"""
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    older = [date(2026, 11, 30), date(2026, 12, 1)]
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(older),
            "written_dates": [d.isoformat() for d in older],
            "rejected_dates": [today.isoformat()],
        },
        gap="1 行金额数量级不像「元」，已跳过：2026-12-02",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT
    )

    assert set(recorder.resolved) == {(d, "margin") for d in older}
    assert recorder.recorded == [(today, "margin")]
    assert recorder.details[0]["rejected_dates"] == [today.isoformat()]


async def test_rejected_date_with_existing_rows_does_not_create_gap() -> None:
    """混合场景：被拒日期库内已有有效行 → 不新建缺口，并把既有未解决缺口 resolve。

    单位守卫拒的是上游脏行，库内本来就有可用的旧行；这种日期永远等不到一次成功
    resolve，旧实现每天都会重复写一条未解决缺口，形成 warn 噪音。既然数据已在，
    该日期此前留下的未解决缺口本轮就应合上（`resolve` 本身对无缺口日期是 no-op）。
    """
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    written = [date(2026, 11, 28), date(2026, 12, 1)]
    rejected = date(2026, 11, 27)
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(written),
            "written_dates": [d.isoformat() for d in written],
            "rejected_dates": [rejected.isoformat()],
        },
        gap=f"1 行金额数量级不像「元」，已跳过：{rejected.isoformat()}",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )
    calls: list[tuple[str, date]] = []

    async def has_data(data_point: str, day: date) -> bool:
        calls.append((data_point, day))
        return day == rejected

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT, has_data=has_data
    )

    assert calls == [("margin", rejected)]
    assert recorder.recorded == []  # 库内已有有效行，不新建未解决缺口
    # 已写日期 + 库内已有数据的被拒日期都要 resolve（后者是本轮修的：数据已在）。
    assert set(recorder.resolved) == {
        *((d, "margin") for d in written),
        (rejected, "margin"),
    }


async def test_rejected_date_without_rows_still_records_gap() -> None:
    """被拒日期库内没有数据 → 照常记缺口（缺口可见性不能因新逻辑丢失）。"""
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    written = [date(2026, 12, 1)]
    rejected = date(2026, 11, 27)
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(written),
            "written_dates": [d.isoformat() for d in written],
            "rejected_dates": [rejected.isoformat()],
        },
        gap=f"1 行金额数量级不像「元」，已跳过：{rejected.isoformat()}",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )

    async def has_data(data_point: str, day: date) -> bool:
        return False

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT, has_data=has_data
    )

    assert recorder.recorded == [(rejected, "margin")]
    assert recorder.details[0]["rejected_dates"] == [rejected.isoformat()]


async def test_has_existing_rows_query_failure_is_treated_as_no_data(caplog) -> None:
    """存在性查询抛错时按「没有数据」处理：缺口照记，并留 warning。

    缺口是可见性兜底——`has_trade_data` 只是用来避免噪音，它自己失败时不能把
    本应可见的缺口藏起来（`_has_existing_rows` 的容错分支）。
    """
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    rejected = date(2026, 11, 27)
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": 1,
            "written_dates": [date(2026, 12, 1).isoformat()],
            "rejected_dates": [rejected.isoformat()],
        },
        gap=f"1 行金额数量级不像「元」，已跳过：{rejected.isoformat()}",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )

    async def has_data(data_point: str, day: date) -> bool:
        raise RuntimeError("存在性查询挂了")

    with caplog.at_level(
        logging.WARNING, logger="app.marketdata.application.sync_runner"
    ):
        await sync_runner._record_gaps(
            container,
            [("margin", result)],
            today,
            PROBE_MOMENT,
            has_data=has_data,
        )

    assert recorder.recorded == [(rejected, "margin")]
    assert "检查库内是否已有数据失败" in caplog.text


async def test_target_day_rejected_keeps_gap_even_if_row_exists() -> None:
    """目标日被拒按既有语义记缺口：即使库内有旧行，本轮目标日确实没写入。"""
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    older = [date(2026, 11, 30), date(2026, 12, 1)]
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": len(older),
            "written_dates": [d.isoformat() for d in older],
            "rejected_dates": [today.isoformat()],
        },
        gap="1 行金额数量级不像「元」，已跳过：2026-12-02",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )
    calls: list[tuple[str, date]] = []

    async def has_data(data_point: str, day: date) -> bool:
        calls.append((data_point, day))
        return True  # 即使库里有旧行，目标日仍要记

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT, has_data=has_data
    )

    assert calls == []  # 目标日不走存在性检查
    assert recorder.recorded == [(today, "margin")]


async def test_margin_rejected_dates_written_into_gap_detail() -> None:
    """`rejected_dates` 是机器可读的结构化缺口：文本 gap 之外要落进 detail。"""
    from app.shared.kernel.result import ToolResult

    recorder = _RecordingRecorder()
    container = type("C", (), {"gap_recorder": recorder})()

    today = date(2026, 12, 2)
    rejected = [date(2026, 11, 27), today]
    result = ToolResult(
        fact={
            "trade_date": today.isoformat(),
            "written": 0,
            "written_dates": [],
            "rejected_dates": [d.isoformat() for d in rejected],
        },
        gap="2 行金额数量级不像「元」，已跳过：2026-11-27, 2026-12-02",
        evidence="东财 datacenter RPTA_RZRQ_LSHJ",
        as_of=PROBE_MOMENT,
    )
    assert result.ok is False  # 前提：全被拒 → 目标日没写入 → 记缺口

    await sync_runner._record_gaps(
        container, [("margin", result)], today, PROBE_MOMENT
    )

    assert recorder.recorded == [(today, "margin")]
    assert recorder.details[0]["rejected_dates"] == [
        "2026-11-27",
        "2026-12-02",
    ]
    # 单位守卫拒收是结构化缺口，不能冒充「全源失败」（数据健康会判 fail）
    assert recorder.error_types == ["unit_mismatch"]
    # 文本 gap 仍然保留，供人读
    assert "金额数量级" in recorder.details[0]["gap"]
