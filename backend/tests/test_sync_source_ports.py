"""同步链路不许自举 + 指数快照 stale + 日线回补预算。

三条都指向同一个事故（2026-11-23）：盘后指数停在 11-20。

- `run_sync` 若把「读优先库」的 `LockedFirst*` 端口交给 `Sync*`，同步就是
  「从本库读旧行 → 再写回本库」，跑一百次也学不到新的一天；
- 前端要能看出「截至 MM-DD」，靠的是快照里每个指数的 `stale`；
- `kline-daily` 一轮 1.5 小时、没有预算，`task_run` 永远停在 running。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from app.core.config import Settings, settings
from app.marketdata.application import sync_runner
from app.marketdata.application.collect_daily_kline import (
    KLINE_TASK_BUDGET_SECONDS,
    CollectDailyKline,
)
from app.marketdata.application.search import INDEX_LABELS, GetIndexSnapshot
from app.marketdata.application.sync import SyncIndexKline
from app.marketdata.domain.models import Kline
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.db_snapshot import LockedFirstKline
from app.shared.kernel.result import ok
from app.shared.kernel.time import CN_TZ, now_cn, now_utc
from app.system.application.scheduler import DataScheduler

OLD_DAY = date(2026, 11, 20)
TODAY = date(2026, 11, 23)


class _KlineSource:
    """假源站：只认上游，返回给定的日线。"""

    def __init__(self, bars: list[Kline]) -> None:
        self.bars = bars
        self.calls: list[str] = []

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]:
        self.calls.append(index)
        return self.bars


class _BombKlinePort:
    """读优先端口：同步用例碰到它就是自举，直接炸。"""

    def get_index_kline_all(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("同步用例拿到了读优先端口（LockedFirstKline），会自举")


class _FakeContainer:
    def __init__(self) -> None:
        self.source_kline_port = _KlineSource([])
        self.kline_port = _BombKlinePort()


class _IndexRepo:
    """假库：初始只有旧数据，写入追加进 `rows` 供断言。"""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = list(rows or [])
        self.meta: list = []
        self.commits = 0

    async def upsert_index_meta(self, rows, *, ingested_at: datetime) -> int:
        self.meta.extend(rows)
        return len(rows)

    async def upsert_index_kline(self, index: str, bars: list[Kline], *, ingested_at: datetime) -> int:
        for bar in bars:
            self.rows = [
                row
                for row in self.rows
                if not (row["code"] == index and row["trade_date"] == bar.trade_date)
            ]
            self.rows.append(
                {"code": index, "trade_date": bar.trade_date, "close": bar.close}
            )
        return len(bars)

    async def commit(self) -> None:
        self.commits += 1


def _bar(day: date, close: str) -> Kline:
    value = Decimal(close)
    return Kline(
        code="sh",
        trade_date=day,
        open=value,
        high=value,
        low=value,
        close=value,
        volume=1,
        amount=Decimal(1),
        as_of=datetime.combine(day, time(15, 0), tzinfo=CN_TZ),
        ingested_at=now_utc(),
    )


def test_run_sync_hands_source_kline_port_to_sync_index_kline(monkeypatch) -> None:
    """`run_sync` 构造 `SyncIndexKline` 用的必须是 container.source_kline_port。"""
    captured: dict[str, Any] = {}

    class _SpySyncIndexKline:
        def __init__(self, port: Any, repo: Any) -> None:
            captured["port"] = port
            captured["repo"] = repo

        async def execute(self, index: str, **kwargs: Any):
            return ok({"index": index}, evidence="spy", as_of=now_cn())

    monkeypatch.setattr(sync_runner, "SyncIndexKline", _SpySyncIndexKline)
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: object())

    container = _FakeContainer()

    @asynccontextmanager
    async def scope():
        yield object()

    results = asyncio.run(
        sync_runner.run_sync(container, ["index"], session_scope=scope, indexes=("sh", "hs300"))  # type: ignore[arg-type]
    )

    assert set(results) == {"index:sh", "index:hs300"}
    assert captured["port"] is container.source_kline_port
    assert captured["port"] is not container.kline_port


async def test_container_exposes_unwrapped_source_ports() -> None:
    """读优先端口还在（读接口用），但每个都有一个不读本库的源端口配对。

    **必须是 async（会话循环）**：`container.start()` 里 `_load_health()` 会经
    `session_scope()` 读源健康快照与目录启用状态，用的是全局 engine 的连接池。
    同步 `asyncio.run(...)` 在临时循环里建连，循环关掉后连接退回池中，后面的真库
    用例把它取出就炸 `RuntimeError: Event loop is closed`（实测本文件跑完 →
    `test_token_budget_admin_db.py` 首个用例 setup ERROR）。与 pyproject 的
    「测试统一会话循环」约定保持一致。
    """
    container = MarketDataContainer(
        Settings(source_routing_mode="legacy", em_edge_enabled=False)
    )
    await container.start()
    try:
        assert isinstance(container.kline_port, LockedFirstKline)
        assert not isinstance(container.source_kline_port, LockedFirstKline)
        # 源端口统一套 SwitchablePort（后台可切源）：legacy 侧仍是裸主源同对象
        assert container.source_snapshot_port._legacy is container.primary
        # P5.5 批量专用端口：legacy 下同样是裸主源，由 sync_runner 交用例前补记源代理
        assert container.source_minute_port._legacy is container.primary
        assert container.source_overseas_port._legacy is container.primary
        assert container.source_emotion is not container.get_emotion
    finally:
        await container.stop()


def test_sync_index_kline_writes_todays_bar_even_when_db_only_has_old_ones() -> None:
    """库里只有 11-20、源站有 11-23：同步必须把 11-23 写进去（钉住自举 bug）。"""
    repo = _IndexRepo([{"code": "sh", "trade_date": OLD_DAY, "close": Decimal(3400)}])
    source = _KlineSource([_bar(OLD_DAY, "3400"), _bar(TODAY, "3538.95")])

    result = asyncio.run(SyncIndexKline(source, repo).execute("sh"))  # type: ignore[arg-type]

    assert result.fact is not None
    assert result.fact["end"] == TODAY.isoformat()
    assert [row["trade_date"] for row in repo.rows] == [OLD_DAY, TODAY]
    assert repo.commits == 1
    assert source.calls == ["sh"]


class _SnapshotRepo:
    def __init__(self, trade_date: date, *, with_ohlc: bool = True) -> None:
        self._trade_date = trade_date
        self._with_ohlc = with_ohlc

    async def latest_index_bars(self, codes: list[str]) -> dict[str, list[dict]]:
        rows: dict[str, list[dict]] = {}
        for code in codes:
            bar = {
                "code": code,
                "trade_date": self._trade_date,
                "close": Decimal("3538.95"),
                "change_pct": Decimal("0.0015"),
            }
            if self._with_ohlc:
                bar |= {
                    "open": Decimal("3520.11"),
                    "high": Decimal("3555.66"),
                    "low": Decimal("3510.01"),
                }
            rows[code] = [bar]
        return rows

    async def latest_overseas(self) -> list[dict]:
        return []


def _snapshot(trade_date: date, *, with_ohlc: bool = True) -> dict:
    @asynccontextmanager
    async def scope():
        yield _SnapshotRepo(trade_date, with_ohlc=with_ohlc)

    result = asyncio.run(GetIndexSnapshot(scope).execute())
    assert result.fact is not None
    return result.fact


def test_index_snapshot_marks_stale_when_latest_bar_is_not_today() -> None:
    fact = _snapshot(OLD_DAY)
    assert len(fact["indexes"]) == len(INDEX_LABELS)
    assert {item["as_of"] for item in fact["indexes"]} == {OLD_DAY.isoformat()}
    assert all(item["stale"] is True for item in fact["indexes"])


def test_index_snapshot_is_not_stale_with_todays_bar() -> None:
    fact = _snapshot(now_cn().date())
    assert all(item["stale"] is False for item in fact["indexes"])


def test_index_snapshot_carries_open_high_low_from_same_bar() -> None:
    """item 238：开高低与 price 同一根日线，agent 报「开/高/低」不必再去 quote_get 抓个股 OHLC。"""
    fact = _snapshot(now_cn().date())
    for item in fact["indexes"]:
        assert (item["open"], item["high"], item["low"]) == (3520.11, 3555.66, 3510.01)
        assert item["price"] == 3538.95


def test_index_snapshot_missing_ohlc_is_null_not_zero() -> None:
    """开高低取不到就是 None——填 0 会被 agent 当成真实开盘价（item 238）。"""
    fact = _snapshot(now_cn().date(), with_ohlc=False)
    for item in fact["indexes"]:
        assert item["open"] is None
        assert item["high"] is None
        assert item["low"] is None


class _SpyCalendar:
    async def get_calendar(self):
        class _Cal:
            def is_trading_day(self, day: date) -> bool:
                return True

        return _Cal()


class _Market:
    calendar = _SpyCalendar()


class _DailyRepo:
    def __init__(self, codes: list[str], latest: dict[str, date] | None = None) -> None:
        self._codes = codes
        self._latest = latest or {}
        self.written: list[Kline] = []
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1

    async def active_security_codes(self) -> list[str]:
        return list(self._codes)

    async def kline_latest_dates(self, codes: list[str]) -> dict[str, date]:
        return {code: self._latest[code] for code in codes if code in self._latest}

    async def upsert_kline_daily(self, bars: list[Kline], *, ingested_at: datetime) -> int:
        self.written.extend(bars)
        return len(bars)


class _DailySource:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_daily_kline(self, code: str, beg: date, end: date) -> list[Kline]:
        self.calls.append(code)
        return [_bar(end, "10")]


class _History:
    def __init__(self) -> None:
        self.started_calls: list[tuple[str, str]] = []
        self.finished_calls: list[dict[str, Any]] = []

    async def started(self, task_name: str, *, trigger: str, started_at: datetime) -> int:
        self.started_calls.append((task_name, trigger))
        return 1

    async def finished(self, run_id: int | None, **kwargs: Any) -> None:
        self.finished_calls.append({"run_id": run_id, **kwargs})

    async def abandon_running(self, **kwargs: Any) -> int:
        return 0

    async def successful_results_since(self, *, since: datetime) -> dict[str, Any]:
        return {}

    async def successful_result_variants(self, *, since, task_names):
        return {name: [] for name in task_names}

    async def attempt_times_since(self, *, since, task_names):
        return {name: [] for name in task_names}


def test_daily_kline_budget_stops_and_task_run_finishes_ok() -> None:
    """预算耗尽：任务正常结束（task_run 记 ok），已拉到的落库，result.stopped="budget"。"""
    codes = [f"{index:06d}" for index in range(50)]
    source = _DailySource()
    repo = _DailyRepo(codes)

    @asynccontextmanager
    async def scope():
        yield repo

    collector = CollectDailyKline(source, scope, throttle=0)

    async def run_kline() -> dict:
        day = now_cn().date()
        return (
            await collector.execute(
                beg=day,
                end=day,
                budget_seconds=0,  # 第一只检查就超预算
            )
        ).to_payload()

    history = _History()
    scheduler = DataScheduler(settings, _Market(), history=history)  # type: ignore[arg-type]
    scheduler._jobs = []  # type: ignore[attr-defined]
    from app.system.application.scheduler import Job

    scheduler._jobs = [Job("kline-daily", time(15, 10), run_kline)]  # type: ignore[attr-defined]

    result = asyncio.run(scheduler.run_now("kline-daily"))

    assert result["ok"] is True
    assert result["result"]["stopped"] == "budget"
    assert result["result"]["pending"] == len(codes)
    assert history.started_calls == [("kline-daily", "manual")]
    assert history.finished_calls[-1]["ok"] is True
    assert history.finished_calls[-1]["result"]["stopped"] == "budget"
    # 预算在第一次取数前就用尽：一只都没拉
    assert source.calls == []
    assert KLINE_TASK_BUDGET_SECONDS > 0


class _GapSpy:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.resolved: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> bool:
        self.records.append(kwargs)
        return True

    async def resolve(self, **kwargs: Any) -> int:
        self.resolved.append(kwargs)
        return 1


def _run_sync_with_gap(monkeypatch, result) -> _GapSpy:
    class _SpySyncIndexKline:
        def __init__(self, port: Any, repo: Any) -> None:
            pass

        async def execute(self, index: str, **kwargs: Any):
            return result

    monkeypatch.setattr(sync_runner, "SyncIndexKline", _SpySyncIndexKline)
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: object())
    container = _FakeContainer()
    container.gap_recorder = _GapSpy()

    @asynccontextmanager
    async def scope():
        yield object()

    asyncio.run(
        sync_runner.run_sync(
            container, ["index"], session_scope=scope, indexes=("sh",)
        )
    )
    return container.gap_recorder


def test_run_sync_records_gap_for_failed_task(monkeypatch) -> None:
    from app.shared.kernel.result import missing

    # 纯超时文案（不含「所有源均失败」）：分类顺序改后，canonical 全源失败文案优先于
    # timeout marker，混写「请求超时：所有源均失败」会归 all_sources_failed（见
    # test_gap_domain）。这里只验证 run_sync 把单源超时写成 timeout 缺口。
    spy = _run_sync_with_gap(
        monkeypatch,
        missing("请求超时 timeout", evidence="spy", as_of=now_cn()),
    )

    assert len(spy.records) == 1
    record = spy.records[0]
    assert record["data_point"] == "index:sh"
    assert record["error_type"] == "timeout"
    assert spy.resolved == []


def test_run_sync_resolves_gap_for_successful_task(monkeypatch) -> None:
    spy = _run_sync_with_gap(
        monkeypatch,
        ok({"index": "sh"}, evidence="spy", as_of=now_cn()),
    )

    assert spy.records == []
    assert spy.resolved[0]["data_point"] == "index:sh"
