"""采集消费侧脏代码防御单测：假端口 + 假仓储，不连库。

2026-11-30 事故：自选表里有一条合法的「全市场涨跌家数」目标 `code='market'`，
分钟线同步把它当个股代码打给上游，`normalize_code("market")` 抛 `InvalidArgument`，
异常从 `asyncio.gather` 逃出，整批附加采集（含封单/板块）中断。

这里锁两件事：
1. 非个股目标（指数短键 / `market`）在下发上游前被剥掉，不算失败；
2. 真正非法的代码只跳过自己并记 WARNING，其余条目照常落库、整批不中断。
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.marketdata.application.sync_extras import (
    SyncMinuteBars,
    SyncStockFlows,
    SyncStockThemes,
    stock_only_codes,
)
from app.marketdata.application.sync_runner import _holder_codes
from app.marketdata.domain.models import StockFlowRow, StockThemeRow
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

TARGET = date(2026, 11, 19)
DIRTY = ["market", "hs300", "BAD!"]


def _bar() -> SimpleNamespace:
    return SimpleNamespace(bar_time=datetime(2026, 11, 19, 9, 35, tzinfo=CN_TZ))


class _MinutePort:
    def __init__(self, *, invalid: set[str] | None = None) -> None:
        self._invalid = invalid or set()
        self.requested: list[str] = []

    async def get_minute_bars(self, code, *, klt=5, count=120):
        assert klt == 5
        self.requested.append(code)
        if code in self._invalid:
            raise InvalidArgument(f"非法证券代码: {code!r}")
        return [_bar()]


class _MinuteRepo:
    def __init__(self) -> None:
        self.codes: list[str] = []
        self.commits = 0

    async def replace_kline_minute(self, code, trade_date, bars, *, ingested_at):
        assert trade_date == TARGET
        self.codes.append(code)
        return len(bars)

    async def commit(self) -> None:
        self.commits += 1


def test_stock_only_codes_keeps_stocks_in_order_and_reports_drops() -> None:
    kept, dropped = stock_only_codes(
        ["600000", "market", "sh600519", "600000", " 000001 ", "", "hs300"]
    )

    assert kept == ["600000", "sh600519", "000001"]
    assert dropped == ["market", "hs300"]


class _FakeResult:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return SimpleNamespace(all=lambda: self._rows)


class _FakeSession:
    """`_holder_codes` 只发两条 select（自选、持仓），按顺序返回。"""

    def __init__(self, watched, held) -> None:
        self._results = [_FakeResult(watched), _FakeResult(held)]
        self.calls = 0

    async def execute(self, _stmt):
        self.calls += 1
        return self._results.pop(0)


@pytest.mark.asyncio
async def test_holder_codes_drops_index_and_breadth_targets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """自选可以是 `market` / 指数短键（合法目标），但池子 union 只收个股代码。"""
    session = _FakeSession(["market", "600000", "hs300"], ["000001"])

    with caplog.at_level(logging.INFO):
        codes = await _holder_codes(session)

    assert codes == ["600000", "000001"]
    assert session.calls == 2
    message = " ".join(record.getMessage() for record in caplog.records)
    assert "market" in message and "hs300" in message


@pytest.mark.asyncio
async def test_minute_skips_non_stock_and_invalid_codes_without_aborting_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    port = _MinutePort(invalid={"000001"})
    repo = _MinuteRepo()

    with caplog.at_level(logging.WARNING):
        result = await SyncMinuteBars(port, repo).execute(
            ["600000", *DIRTY, "000001", "600519"], trade_date=TARGET
        )

    # 非个股目标根本没下发；非法代码下发后抛错，只跳过自己
    assert port.requested == ["600000", "000001", "600519"]
    assert repo.codes == ["600000", "600519"]
    assert repo.commits == 1
    assert result.fact["written"] == 2
    assert result.fact["failed"] == 0
    assert result.fact["skipped"] == 4
    assert "000001" in result.gap
    assert any("000001" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_minute_with_only_non_stock_targets_is_gap_not_exception() -> None:
    port = _MinutePort()
    repo = _MinuteRepo()

    result = await SyncMinuteBars(port, repo).execute(DIRTY, trade_date=TARGET)

    assert not result.ok
    assert "非个股目标" in result.gap
    assert port.requested == []
    assert repo.commits == 0


class _FlowPort:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self._raises = raises
        self.requested: list[str] = []

    async def get_stock_flows(self, codes):
        self.requested = list(codes)
        if self._raises is not None:
            raise self._raises
        return {code: StockFlowRow(code=code) for code in codes}


class _FlowRepo:
    def __init__(self) -> None:
        self.rows: list[StockFlowRow] = []

    async def upsert_stock_flows(self, trade_date, rows, *, ingested_at):
        self.rows = list(rows)
        return len(self.rows)

    async def commit(self) -> None:
        pass


@pytest.mark.asyncio
async def test_flows_filters_non_stock_codes_before_upstream() -> None:
    port = _FlowPort()
    result = await SyncStockFlows(port, _FlowRepo()).execute(
        ["600000", "market", "600519"], trade_date=TARGET
    )

    assert port.requested == ["600000", "600519"]
    assert result.fact["requested"] == 2
    assert result.fact["skipped"] == 1
    assert not result.ok  # 跳过目标要显式报 gap，不能静默


@pytest.mark.asyncio
async def test_flows_invalid_argument_is_gap_not_exception() -> None:
    port = _FlowPort(raises=InvalidArgument("非法证券代码: 'BAD!'"))

    result = await SyncStockFlows(port, _FlowRepo()).execute(["600000"], trade_date=TARGET)

    assert not result.ok
    assert "资金流取数失败" in result.gap


class _ThemePort:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self._raises = raises
        self.requested: list[str] = []

    async def get_stock_themes(self, codes, *, concurrency=4):
        self.requested = list(codes)
        if self._raises is not None:
            raise self._raises
        return {code: StockThemeRow(code=code) for code in codes}


class _ThemeRepo:
    def __init__(self, *, reasons: int = 0) -> None:
        self._reasons = reasons
        self.from_reasons: list[tuple[date, object]] = []
        self.rebuilt: list[date] = []
        self.commits = 0

    async def upsert_stock_themes(self, trade_date, rows, *, ingested_at):
        return len(rows)

    async def rebuild_theme_daily(self, trade_date, *, ingested_at):
        self.rebuilt.append(trade_date)
        return 1

    async def rebuild_stock_themes_from_reasons(self, trade_date, *, ingested_at):
        self.from_reasons.append((trade_date, ingested_at))
        return self._reasons

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_themes_filters_non_stock_codes_before_upstream() -> None:
    port = _ThemePort()
    result = await SyncStockThemes(port, _ThemeRepo()).execute(
        ["600000", "market"], trade_date=TARGET
    )

    assert port.requested == ["600000"]
    assert result.fact["skipped"] == 1
    assert result.ok


@pytest.mark.asyncio
async def test_themes_invalid_argument_is_gap_not_exception() -> None:
    port = _ThemePort(raises=InvalidArgument("非法证券代码: 'BAD!'"))

    result = await SyncStockThemes(port, _ThemeRepo()).execute(["600000"], trade_date=TARGET)

    assert not result.ok
    assert "题材标签取数失败" in result.gap


@pytest.mark.asyncio
async def test_themes_falls_back_to_local_limit_up_reasons() -> None:
    """东财题材不可用但有本地涨停原因时必须兜底重建题材榜（2026-11 封禁期整页空白）。"""
    from app.shared.kernel.errors import DataUnavailable

    port = _ThemePort(raises=DataUnavailable("eastmoney 冷却中"))
    repo = _ThemeRepo(reasons=37)

    result = await SyncStockThemes(port, repo).execute(["600000"], trade_date=TARGET)

    assert result.ok
    assert result.fact["fallback"] == "ths_reason"
    assert result.fact["written"] == 37
    assert repo.from_reasons and repo.from_reasons[0][0] == TARGET
    assert repo.rebuilt == [TARGET]
    assert repo.commits == 1
    assert "同花顺涨停原因" in result.evidence


@pytest.mark.asyncio
async def test_themes_fallback_without_reasons_stays_gap() -> None:
    """本地也没有涨停原因（盘前/未采）时不假装成功。"""
    from app.shared.kernel.errors import DataUnavailable

    port = _ThemePort(raises=DataUnavailable("eastmoney 冷却中"))
    repo = _ThemeRepo(reasons=0)

    result = await SyncStockThemes(port, repo).execute(["600000"], trade_date=TARGET)

    assert not result.ok
    assert "题材标签取数失败" in result.gap
    assert repo.rebuilt == []
    assert repo.commits == 0
