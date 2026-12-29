"""每日数据健康巡检：运维探针判定 + 日报落盘 + 只在 fail 时发按日去重的事件。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from app.shared.kernel.time import CN_TZ
from app.system.application.daily_data_health import RunDailyDataHealth
from app.system.domain.daily_health import (
    LongTransactions,
    OpenGaps,
    OpsSnapshot,
    TaskRunFailure,
    WakeBacklog,
    ops_anomalies,
)
from app.system.domain.data_health import Anomaly, DataHealthReport, TableFreshness

_TRADE_DATE = date(2026, 12, 4)
_NOW = datetime(2026, 12, 4, 20, 30, tzinfo=CN_TZ)


def _report(*anomalies: Anomaly, tables: tuple[TableFreshness, ...] = ()) -> DataHealthReport:
    return DataHealthReport(
        as_of=_NOW,
        latest_trade_date=_TRADE_DATE,
        tables=tables,
        orphans={},
        anomalies=tuple(anomalies),
    )


class _Health:
    def __init__(self, report: DataHealthReport) -> None:
        self._report = report

    async def execute(self) -> DataHealthReport:
        return self._report


class _Probe:
    def __init__(self, snapshot: OpsSnapshot | None = None) -> None:
        self._snapshot = snapshot or OpsSnapshot()

    async def snapshot(self) -> OpsSnapshot:
        return self._snapshot


class _Publisher:
    def __init__(self) -> None:
        self.events = []
        self.wake_flags = []

    async def execute(self, event, *, commit: bool = True, wake_agents: bool = True):
        self.events.append(event)
        self.wake_flags.append(wake_agents)
        return event


def _run(use_case: RunDailyDataHealth) -> dict:
    import asyncio

    return asyncio.run(use_case.execute())


# ---------------------------------------------------------------- 运维探针判定


def test_clean_snapshot_has_no_anomalies() -> None:
    assert ops_anomalies(OpsSnapshot(), now=_NOW) == ()


def test_task_failures_escalate_by_count() -> None:
    warn = ops_anomalies(
        OpsSnapshot(task_failures=(TaskRunFailure("kline-daily", 2, last_error="boom"),)),
        now=_NOW,
    )
    fail = ops_anomalies(
        OpsSnapshot(task_failures=(TaskRunFailure("matcher", 7, last_error="fk"),)),
        now=_NOW,
    )
    assert [item.severity for item in warn] == ["warn"]
    assert [item.severity for item in fail] == ["fail"]
    assert "kline-daily" in warn[0].message


def test_long_transaction_thresholds() -> None:
    warn = ops_anomalies(
        OpsSnapshot(long_transactions=LongTransactions(count=1, max_seconds=90)),
        now=_NOW,
    )
    fail = ops_anomalies(
        OpsSnapshot(long_transactions=LongTransactions(count=2, max_seconds=660)),
        now=_NOW,
    )
    assert [item.severity for item in warn] == ["warn"]
    assert [item.severity for item in fail] == ["fail"]
    assert "idle in transaction" in fail[0].message


def test_wake_backlog_and_dead_wakes() -> None:
    anomalies = ops_anomalies(
        OpsSnapshot(wake_backlog=WakeBacklog(queued=12, queued_stale=12, dead=3)),
        now=_NOW,
    )
    severities = sorted(item.severity for item in anomalies)
    assert severities == ["fail", "warn"]
    assert any("判死" in item.message for item in anomalies)


def test_open_gaps_fail_only_when_stale() -> None:
    fresh = ops_anomalies(
        OpsSnapshot(
            open_gaps=OpenGaps(
                total=4,
                all_sources_failed=2,
                oldest_first_seen=_NOW - timedelta(hours=3),
            )
        ),
        now=_NOW,
    )
    stale = ops_anomalies(
        OpsSnapshot(
            open_gaps=OpenGaps(
                total=4,
                all_sources_failed=2,
                oldest_first_seen=_NOW - timedelta(days=2),
            )
        ),
        now=_NOW,
    )
    assert [item.severity for item in fresh] == ["warn"]
    assert [item.severity for item in stale] == ["fail"]


# ---------------------------------------------------------------- 用例编排


def test_ok_run_writes_report_and_stays_silent(tmp_path: Path) -> None:
    publisher = _Publisher()
    use_case = RunDailyDataHealth(
        _Health(_report()), _Probe(), publisher, report_dir=tmp_path
    )

    payload = _run(use_case)

    assert payload["severity"] == "ok"
    assert publisher.events == []
    report_file = tmp_path / "2026-12-04.md"
    assert report_file.exists()
    text = report_file.read_text(encoding="utf-8")
    assert "数据健康日报 · 2026-12-04" in text
    assert "**ok**" in text


def test_warn_run_reports_but_does_not_publish(tmp_path: Path) -> None:
    publisher = _Publisher()
    probe = _Probe(OpsSnapshot(long_transactions=LongTransactions(1, 120, "select 1")))
    use_case = RunDailyDataHealth(
        _Health(_report()), probe, publisher, report_dir=tmp_path
    )

    payload = _run(use_case)

    assert payload["severity"] == "warn"
    assert payload["anomaly_count"] == 1
    assert publisher.events == []
    assert "idle in transaction" in (tmp_path / "2026-12-04.md").read_text(encoding="utf-8")


def test_fail_run_publishes_daily_deduped_event(tmp_path: Path) -> None:
    publisher = _Publisher()
    probe = _Probe(
        OpsSnapshot(
            long_transactions=LongTransactions(3, 900, "select kline"),
            task_failures=(TaskRunFailure("matcher", 9, last_error="fk"),),
        )
    )
    use_case = RunDailyDataHealth(
        _Health(_report()), probe, publisher, report_dir=tmp_path
    )

    payload = _run(use_case)

    assert payload["severity"] == "fail"
    assert len(publisher.events) == 1
    event = publisher.events[0]
    assert event.type == "system.data_gap"
    assert event.dedupe_key == "daily_health:2026-12-04"
    assert event.payload["scope"] == "daily_health"
    assert event.payload["fail_count"] == 2
    assert publisher.wake_flags == [False]
    assert payload["report_path"].endswith("2026-12-04.md")


def test_table_fail_lifts_overall_severity(tmp_path: Path) -> None:
    table = TableFreshness(
        table="kline_daily",
        date_column="trade_date",
        rows=0,
        latest=_TRADE_DATE - timedelta(days=2),
        expected=_TRADE_DATE,
        lag_days=2,
        status="empty",  # empty → severity fail
    )
    publisher = _Publisher()
    use_case = RunDailyDataHealth(
        _Health(_report(tables=(table,))), _Probe(), publisher, report_dir=tmp_path
    )

    payload = _run(use_case)

    assert payload["severity"] == "fail"
    assert payload["table_summary"] == {"ok": 0, "warn": 0, "fail": 1}
    assert len(publisher.events) == 1
    # 表级 fail 没有 Anomaly 时 first_failure 允许为 None，但事件仍要发
    assert publisher.events[0].payload["first_failure"] is None
