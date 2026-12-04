"""盘后数据新鲜度守卫：把健康报告里非 ok 的表折成告警，并保证 fail 排在 warn 前面。"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import EventRecord, NewEvent
from app.shared.kernel.time import CN_TZ
from app.system.application.data_freshness import CheckDataFreshness
from app.system.domain.data_health import (
    DataHealthReport,
    DayDropGap,
    ScheduleCheck,
    SourceGap,
    TableFreshness,
    evaluate_day_drop,
    should_check_day_drop,
    source_gap_anomalies,
)

_EXPECTED = date(2026, 11, 23)


class _Health:
    def __init__(self, report: DataHealthReport) -> None:
        self._report = report

    async def execute(self) -> DataHealthReport:
        return self._report


class _DedupeStore:
    """最小事件仓储：按 dedupe_key 幂等，并记录 wake_policy 是否被读过。"""

    def __init__(self) -> None:
        self.session = None
        self.events: list[EventRecord] = []
        self.policy_calls = 0
        self.committed = False

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        for record in self.events:
            if record.dedupe_key is not None and record.dedupe_key == event.dedupe_key:
                return record, False
        record = EventRecord(
            id=len(self.events) + 1,
            type=event.type,
            severity=int(event.severity or 0),
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=event.payload,
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
            created_at=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        )
        self.events.append(record)
        return record, True

    async def list_policies(self) -> list:
        self.policy_calls += 1
        return []

    async def commit(self) -> None:
        self.committed = True


def _table(
    name: str,
    *,
    status: str = "ok",
    latest: date | None = _EXPECTED,
    lag_days: int | None = 0,
    date_column: str = "trade_date",
) -> TableFreshness:
    return TableFreshness(
        table=name,
        date_column=date_column,
        rows=10,
        latest=latest,
        expected=_EXPECTED,
        lag_days=lag_days,
        status=status,  # type: ignore[arg-type]
    )


def _report(*tables: TableFreshness) -> DataHealthReport:
    return DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=tables,
        orphans={},
        anomalies=(),
    )


@pytest.mark.asyncio
async def test_stale_table_is_reported_and_blocks_ok():
    report = _report(
        _table("kline_daily"),
        _table("sector_flow_daily", status="stale", latest=date(2026, 11, 20), lag_days=1),
    )
    result = await CheckDataFreshness(_Health(report)).execute()
    assert result["ok"] is False
    assert result["alert_count"] == 1
    assert result["latest_trade_date"] == "2026-11-23"
    alert = result["alerts"][0]
    assert alert["table"] == "sector_flow_daily"
    assert alert["status"] == "stale"
    assert alert["latest"] == "2026-11-20"
    assert alert["lag_days"] == 1
    assert "停在 2026-11-20" in alert["message"]


@pytest.mark.asyncio
async def test_all_fresh_passes_without_alerts():
    result = await CheckDataFreshness(
        _Health(_report(_table("kline_daily"), _table("sector_daily")))
    ).execute()
    assert result["ok"] is True
    assert result["alert_count"] == 0
    assert result["alerts"] == []


@pytest.mark.asyncio
async def test_fail_alerts_sort_before_warn():
    report = _report(
        _table("sector_flow_daily", status="stale", latest=date(2026, 11, 20), lag_days=1),
        _table("zt_pool", status="empty", latest=None, lag_days=None),
    )
    result = await CheckDataFreshness(_Health(report)).execute()
    assert [alert["table"] for alert in result["alerts"]] == ["zt_pool", "sector_flow_daily"]
    assert result["summary"]["fail"] == 1
    assert result["summary"]["warn"] == 1


@pytest.mark.asyncio
async def test_ingested_at_table_uses_wording_that_matches_its_date_column():
    report = _report(
        _table(
            "news",
            status="stale",
            latest=date(2026, 11, 19),
            lag_days=2,
            date_column="ingested_at",
        )
    )
    alert = (await CheckDataFreshness(_Health(report)).execute())["alerts"][0]
    assert "最后入库 2026-11-19" in alert["message"]


@pytest.mark.asyncio
async def test_time_point_schedule_failure_is_reported_alongside_tables():
    """108 片的到点检查不能因为 16:30 守卫而丢：任务跑了但 0 行也算告警。"""
    schedule = ScheduleCheck(
        task_name="auction-snapshot",
        due_at=time(9, 25, 5),
        description="09:25 定开盘价后采集集合竞价快照",
        status="empty",
        last_started_at=datetime(2026, 11, 23, 9, 26, tzinfo=CN_TZ),
        last_status="ok",
        rows=0,
        message="auction-snapshot 今日执行成功，但 auction_daily 当天 0 行",
    )
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily"),),
        orphans={},
        anomalies=(),
        schedule=(schedule,),
    )
    result = await CheckDataFreshness(_Health(report)).execute()
    assert result["ok"] is False
    alert = result["alerts"][0]
    assert alert["kind"] == "schedule"
    assert alert["table"] == "auction-snapshot"
    assert alert["status"] == "empty"
    assert alert["severity"] == "fail"
    assert "auction_daily 当天 0 行" in alert["message"]


@pytest.mark.asyncio
async def test_source_gap_all_sources_failed_is_a_fail_alert():
    gap = SourceGap(
        trade_date=_EXPECTED,
        data_point="index",
        code="sh",
        source="",
        error_type="all_sources_failed",
        attempts=3,
        first_seen_at=datetime(2026, 11, 23, 15, 5, tzinfo=CN_TZ),
        last_seen_at=datetime(2026, 11, 23, 15, 10, tzinfo=CN_TZ),
    )
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily"),),
        orphans={},
        anomalies=(),
        source_gaps=(gap,),
    )
    result = await CheckDataFreshness(_Health(report)).execute()
    assert result["ok"] is False
    alert = result["alerts"][0]
    assert alert["kind"] == "source_gap"
    assert alert["severity"] == "fail"
    assert "index:sh" in alert["message"] and "all_sources_failed" in alert["message"]
    assert result["source_gaps"][0]["error_type"] == "all_sources_failed"


@pytest.mark.asyncio
async def test_margin_source_gap_is_same_day_fail_alert():
    """两融当日失败不能等到次日：缺口行当天（16:30 守卫）就要折成 fail 告警。"""
    gap = SourceGap(
        trade_date=_EXPECTED,
        data_point="margin",
        code="",
        source="",
        error_type="all_sources_failed",
        attempts=1,
        first_seen_at=datetime(2026, 11, 23, 16, 25, tzinfo=CN_TZ),
        last_seen_at=datetime(2026, 11, 23, 16, 25, tzinfo=CN_TZ),
    )
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily"),),
        orphans={},
        anomalies=(),
        source_gaps=(gap,),
    )

    result = await CheckDataFreshness(_Health(report)).execute()

    assert result["ok"] is False
    alert = result["alerts"][0]
    assert alert["kind"] == "source_gap"
    assert alert["table"] == "margin"
    assert alert["severity"] == "fail"
    assert alert["expected"] == "2026-11-23"


def test_margin_schedule_check_due_before_the_guard():
    """不可补的两融表按任务自身截止时点（16:25）检查，守卫 16:30 跑时已能判定。"""
    from app.system.domain.data_health import SCHEDULE_CHECKS

    spec = next(item for item in SCHEDULE_CHECKS if item.task_name == "margin")
    assert spec.due_at == time(16, 25)
    assert spec.due_at < time(16, 30)
# -- P5.6：fail 发布汇总事件（只通知人，不唤醒 agent） -------------------------


@pytest.mark.asyncio
async def test_fail_publishes_one_daily_summary_without_waking_agents():
    """有 fail → 发 1 条 `freshness:{trade_date}`；同日重复跑不新增；不读 wake_policy。"""
    report = _report(_table("zt_pool", status="empty", latest=None, lag_days=None))
    store = _DedupeStore()
    checker = CheckDataFreshness(_Health(report), PublishEvent(store))  # type: ignore[arg-type]

    await checker.execute()
    await checker.execute()

    assert len(store.events) == 1
    event = store.events[0]
    assert event.type == "system.data_gap"
    assert event.subject_type == "system" and event.subject_id == "data-freshness"
    assert event.dedupe_key == "freshness:2026-11-23"
    assert event.payload["scope"] == "freshness"
    assert event.payload["trade_date"] == "2026-11-23"
    assert event.payload["alert_count"] == 1
    assert event.payload["fail_count"] == 1
    assert event.payload["tables"] == ["zt_pool"]
    assert event.payload["first_alert"]["table"] == "zt_pool"
    assert event.payload["first_alert"]["severity"] == "fail"
    # 关键：`wake_agents=False` 时 PublishEvent 不读 wake_policy，agent 不会被 system.* 叫醒
    assert store.policy_calls == 0


@pytest.mark.asyncio
async def test_warn_only_alerts_stay_in_dashboard_without_event():
    report = _report(
        _table("sector_flow_daily", status="stale", latest=date(2026, 11, 20), lag_days=1)
    )
    store = _DedupeStore()
    result = await CheckDataFreshness(_Health(report), PublishEvent(store)).execute()  # type: ignore[arg-type]

    assert result["summary"]["warn"] == 1
    assert result["summary"]["fail"] == 0
    assert store.events == []


@pytest.mark.asyncio
async def test_no_alerts_publish_nothing():
    store = _DedupeStore()
    result = await CheckDataFreshness(
        _Health(_report(_table("kline_daily"))), PublishEvent(store)  # type: ignore[arg-type]
    ).execute()
    assert result["ok"] is True
    assert store.events == []


@pytest.mark.asyncio
async def test_unit_mismatch_source_gap_is_warn_not_fail():
    """单位守卫拒收写的是结构化缺口（unit_mismatch）：可见但不冒充全源失败。"""
    gap = SourceGap(
        trade_date=_EXPECTED,
        data_point="margin",
        code="",
        source="",
        error_type="unit_mismatch",
        attempts=1,
        first_seen_at=datetime(2026, 11, 23, 16, 25, tzinfo=CN_TZ),
        last_seen_at=datetime(2026, 11, 23, 16, 25, tzinfo=CN_TZ),
    )
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily"),),
        orphans={},
        anomalies=(),
        source_gaps=(gap,),
    )

    result = await CheckDataFreshness(_Health(report)).execute()

    alert = result["alerts"][0]
    assert alert["kind"] == "source_gap"
    assert alert["severity"] == "warn"
    assert alert["status"] == "unit_mismatch"

    anomalies = source_gap_anomalies((gap,))
    assert anomalies[0].severity == "warn"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["timeout", "http_5xx", "rate_limited", "blocked"])
async def test_transient_source_gaps_keep_warn_severity(error_type: str):
    """单源瞬时失败维持原语义（warn）：只有 all_sources_failed 才升 fail。

    分类顺序调整后（结构化类型 → 全源失败 → 单位守卫 → 文本 marker），
    timeout/http_5xx 仍要各自归类、仍只发 warn。
    """
    gap = SourceGap(
        trade_date=_EXPECTED,
        data_point="lhb",
        code="",
        source="eastmoney",
        error_type=error_type,
        attempts=2,
        first_seen_at=datetime(2026, 11, 23, 17, 0, tzinfo=CN_TZ),
        last_seen_at=datetime(2026, 11, 23, 17, 5, tzinfo=CN_TZ),
    )
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily"),),
        orphans={},
        anomalies=(),
        source_gaps=(gap,),
    )

    result = await CheckDataFreshness(_Health(report)).execute()

    alert = result["alerts"][0]
    assert alert["status"] == error_type
    assert alert["severity"] == "warn"
    assert source_gap_anomalies((gap,))[0].severity == "warn"


# -- 第 5 条：当日 kline 入库腰斩 ---------------------------------------------


def _day_drop(*, rows: int = 0, previous_rows: int = 5200, threshold: float = 0.9) -> DayDropGap:
    gap = evaluate_day_drop(
        "kline_daily",
        trade_date=_EXPECTED,
        previous_trade_date=date(2026, 11, 20),
        rows=rows,
        previous_rows=previous_rows,
        threshold=threshold,
    )
    assert gap is not None
    return gap


@pytest.mark.asyncio
async def test_kline_day_drop_is_fail_alert_and_publishes_summary():
    """12-03 事故口径：当日 0 行 → kind=day_drop 的 fail 告警，并进 16:30 汇总事件。"""
    report = DataHealthReport(
        as_of=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ),
        latest_trade_date=_EXPECTED,
        tables=(_table("kline_daily", status="stale", latest=date(2026, 11, 20), lag_days=1),),
        orphans={},
        anomalies=(),
        day_drops=(_day_drop(),),
    )
    store = _DedupeStore()

    result = await CheckDataFreshness(_Health(report), PublishEvent(store)).execute()  # type: ignore[arg-type]

    day_alert = next(alert for alert in result["alerts"] if alert["kind"] == "day_drop")
    assert day_alert["severity"] == "fail"
    assert day_alert["table"] == "kline_daily"
    assert day_alert["latest"] == "2026-11-23"
    assert day_alert["expected"] == "2026-11-20"
    assert "只入库 0 行" in day_alert["message"]
    assert "不足前一交易日 2026-11-20 5200 行的 90%" in day_alert["message"]
    # fail 排第一，事件按交易日去重，表名带上 kline_daily
    assert result["alerts"][0]["kind"] == "day_drop"
    assert store.events[0].payload["tables"] == ["kline_daily"]
    assert store.events[0].dedupe_key == "freshness:2026-11-23"


def test_day_drop_threshold_is_a_ratio_not_a_rounding_rule():
    """恰好 90% 不算腰斩；跌破才算；前一日无数据时没有可比基线（不误报）。"""
    assert (
        evaluate_day_drop(
            "kline_daily",
            trade_date=_EXPECTED,
            previous_trade_date=date(2026, 11, 20),
            rows=4500,
            previous_rows=5000,
            threshold=0.9,
        )
        is None
    )
    gap = evaluate_day_drop(
        "kline_daily",
        trade_date=_EXPECTED,
        previous_trade_date=date(2026, 11, 20),
        rows=4499,
        previous_rows=5000,
        threshold=0.9,
    )
    assert gap is not None
    assert gap.ratio == pytest.approx(0.8998)
    assert gap.to_payload()["threshold"] == 0.9
    assert (
        evaluate_day_drop(
            "kline_daily",
            trade_date=_EXPECTED,
            previous_trade_date=date(2026, 11, 20),
            rows=0,
            previous_rows=0,
            threshold=0.9,
        )
        is None
    )


def test_day_drop_waits_until_after_close_collection():
    """kline-daily 15:10 才跑：白天不判腰斩，16:00 后或次日才判。"""
    expected = date(2026, 11, 23)
    assert not should_check_day_drop(
        expected=expected, now=datetime(2026, 11, 23, 10, 0, tzinfo=CN_TZ)
    )
    assert should_check_day_drop(
        expected=expected, now=datetime(2026, 11, 23, 16, 0, tzinfo=CN_TZ)
    )
    assert should_check_day_drop(
        expected=expected, now=datetime(2026, 11, 23, 16, 30, tzinfo=CN_TZ)
    )
    # 次日仍在缺：必须继续报，不能因为过了零点就放行
    assert should_check_day_drop(
        expected=date(2026, 11, 20), now=datetime(2026, 11, 23, 10, 0, tzinfo=CN_TZ)
    )
