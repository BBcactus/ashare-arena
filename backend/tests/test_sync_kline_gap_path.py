"""`--what kline` 的 gap 分支回归：payload 自带 as_of，不能再显式传同名关键字。

2026-12-02：gaps 非空且 inserted==0（重复跑 / 周末 / 上游挂）时会走到
`missing(gap, ..., as_of=collected.as_of, **payload)`，而 `to_payload()` 里已有
`"as_of"`，触发 `TypeError: got multiple values for keyword argument 'as_of'`。
137 热修过，本用例钉住 develop 上的正式改法（`{**payload, "as_of": collected.as_of}`）。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any

import pytest

from app.marketdata.application import sync_runner
from app.marketdata.application.collect_daily_kline import DailyKlineCollectResult
from app.shared.kernel.time import to_cn

TRADE_DATE = date(2026, 12, 1)
AS_OF = datetime(2026, 12, 2, 15, 30)


class _LocalRepo:
    async def rebuild_sector_daily_local(self, start, end, *, ingested_at, apply=True):
        return {"rows": 0, "gaps": []}

    async def commit(self):
        pass


class _GapSpy:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.resolves: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)

    async def resolve(self, **kwargs: Any) -> None:
        self.resolves.append(kwargs)


class _FakeCollector:
    def __init__(self, result: DailyKlineCollectResult) -> None:
        self._result = result
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> DailyKlineCollectResult:
        self.calls.append(kwargs)
        return self._result


class _FakeContainer:
    """run_sync 在 `what=["kline"]` 下需要的容器面。"""

    def __init__(self, collected: DailyKlineCollectResult) -> None:
        self.collect_daily_kline = _FakeCollector(collected)
        self.gap_recorder = _GapSpy()
        self.routed = False
        self.health_store = None
        self.eastmoney = None


def _run(container: _FakeContainer) -> dict[str, dict]:
    @asynccontextmanager
    async def scope():
        yield object()

    return asyncio.run(
        sync_runner.run_sync(
            container,  # type: ignore[arg-type]
            ["kline"],
            trade_date=TRADE_DATE,
            universe=[],
            session_scope=scope,
            now=AS_OF,
        )
    )


def _collected(*, gaps: tuple[str, ...], inserted: int) -> DailyKlineCollectResult:
    return DailyKlineCollectResult(
        beg=TRADE_DATE,
        end=TRADE_DATE,
        codes=2,
        fetched=2,
        inserted=inserted,
        skipped=0,
        gaps=gaps,
        as_of=AS_OF,
    )


def test_kline_gap_path_does_not_raise_and_records_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gaps 非空 + inserted==0：走 missing，payload 的 as_of 被 collected.as_of 覆盖。"""
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: _LocalRepo())
    collected = _collected(gaps=("kline_daily:600000:empty", "kline_daily:000001:empty"), inserted=0)
    container = _FakeContainer(collected)

    results = _run(container)

    kline = results["kline"]
    assert kline["gap"] == "kline_daily:600000:empty；kline_daily:000001:empty"
    # as_of 来自 collected.as_of（datetime），to_dict 后为北京时间 ISO 串
    assert kline["as_of"] == to_cn(AS_OF).isoformat()
    # 其余 payload 字段仍完整展开，不因去重关键字被吞
    assert kline["inserted"] == 0
    assert kline["gaps"] == ["kline_daily:600000:empty", "kline_daily:000001:empty"]
    assert kline["codes"] == 2

    assert container.gap_recorder.resolves == []
    assert len(container.gap_recorder.records) == 1
    record = container.gap_recorder.records[0]
    assert record["data_point"] == "kline"
    assert record["trade_date"] == TRADE_DATE
    assert record["detail"]["served_from"] == "scheduled_sync"


def test_kline_ok_path_still_uses_payload_as_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对照：inserted>0 时走 ok，fact 仍是 to_payload() 的 dict（as_of 字符串在 fact 内）。"""
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: _LocalRepo())
    collected = _collected(gaps=(), inserted=5)
    container = _FakeContainer(collected)

    results = _run(container)

    kline = results["kline"]
    assert kline["gap"] is None
    assert kline["fact"]["inserted"] == 5
    assert kline["fact"]["as_of"] == to_cn(AS_OF).isoformat()
    assert kline["as_of"] == to_cn(AS_OF).isoformat()
    assert container.gap_recorder.records == []
    assert len(container.gap_recorder.resolves) == 1
