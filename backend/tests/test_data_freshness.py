"""盘后数据新鲜度守卫：把健康报告里非 ok 的表折成告警，并保证 fail 排在 warn 前面。"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.shared.kernel.time import CN_TZ
from app.system.application.data_freshness import CheckDataFreshness
from app.system.domain.data_health import DataHealthReport, TableFreshness

_EXPECTED = date(2026, 11, 23)


class _Health:
    def __init__(self, report: DataHealthReport) -> None:
        self._report = report

    async def execute(self) -> DataHealthReport:
        return self._report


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
