"""`SyncStockFlows`（日频个股资金流）的覆盖度口径单测：假端口 + 假仓储，不连库。

为什么单独测这一条：universe 从「三池 ∪ 持仓」改成「当日 `kline_daily` 全体代码」后，
`written/requested` 会天然小于 1（退市/停牌代码上游 `ulist` 不返回）。这里锁住的是
「少量正常缺失不当缺口说，整批断连要当缺口说」——否则采集断了也没人看得见。
"""
from __future__ import annotations

from datetime import date

import pytest

from app.marketdata.application.sync_extras import SyncStockFlows
from app.marketdata.domain.models import StockFlowRow
from app.shared.kernel.errors import DataUnavailable

TARGET = date(2026, 11, 19)


def _row(code: str) -> StockFlowRow:
    return StockFlowRow(code=code)


class _FlowPort:
    def __init__(self, returns: int, *, fail: bool = False) -> None:
        self._returns = returns
        self._fail = fail
        self.requested: list[str] = []

    async def get_stock_flows(self, codes):
        self.requested = list(codes)
        if self._fail:
            raise DataUnavailable("个股资金流整批缺失")
        return {code: _row(code) for code in codes[: self._returns]}


class _Repo:
    def __init__(self) -> None:
        self.rows: list[StockFlowRow] = []
        self.commits = 0

    async def upsert_stock_flows(self, trade_date, rows, *, ingested_at):
        assert trade_date == TARGET
        self.rows = list(rows)
        return len(self.rows)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_full_coverage_reports_no_gap() -> None:
    repo = _Repo()
    result = await SyncStockFlows(_FlowPort(10), repo).execute(
        [f"60000{i}" for i in range(10)], trade_date=TARGET
    )

    assert result.ok
    assert result.fact["requested"] == 10
    assert result.fact["written"] == 10
    assert result.fact["coverage"] == 1.0
    assert not result.gap
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_partial_coverage_is_reported_as_gap() -> None:
    """三池口径复发（199/5570 ≈ 3.6%）必须当缺口说出来，不能被当成「正常少量缺」。"""
    repo = _Repo()
    result = await SyncStockFlows(_FlowPort(3), repo).execute(
        [f"60000{i}" for i in range(10)], trade_date=TARGET
    )

    assert result.fact["coverage"] == 0.3
    assert "只覆盖 3/10" in result.gap
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_upstream_failure_is_gap_not_exception() -> None:
    repo = _Repo()
    result = await SyncStockFlows(_FlowPort(0, fail=True), repo).execute(
        ["600519"], trade_date=TARGET
    )

    assert not result.ok
    assert "资金流取数失败" in result.gap
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_duplicate_codes_are_deduped_before_requesting() -> None:
    port = _FlowPort(2)
    result = await SyncStockFlows(port, _Repo()).execute(
        ["600519", "600519", " 000001 "], trade_date=TARGET
    )

    assert port.requested == ["600519", "000001"]
    assert result.fact["requested"] == 2
