"""集合竞价翻页完整性（C 路线评审 F3）：适配器元数据 + 用例 partial 收口。

旧口径「宁可少几只」把后续页失败静默吞掉、残欠缺列照按成功落库；窗口关后
`_auction_stored` 又因「当天已有任一行」判定已采 → 覆盖假绿。现在：
- `EastmoneyAuctionAdapter.fetch_auction_batch` / `SinaAuctionAdapter.fetch_auction_batch`
  返回 `AuctionFetch(ticks, failed_pages, truncated)`；
- `CollectAuction`：partial 轮写数据但不满足 stored 语义，fact 带
  `skipped="fetch_failed"`（调度器窗口内续跑）并记 `market_data_gap`
  （data_point=auction, code=partial）；完整轮 resolve；窗口关后仍有未收口
  partial → 终态 failure（不可回填，必须可见）。

注入「把元数据丢掉」（适配器退回 list / 用例忽略 partial）时，本文件的
「partial 轮 skipped/gaps/缺口记录」与「窗口关后 partial 终态」两条必红。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.marketdata.application.collect_auction import AUCTION_DATA_POINT, CollectAuction
from app.marketdata.domain.gap import PARTIAL_GAP_CODE
from app.marketdata.domain.models import AuctionFetch, AuctionTick
from app.marketdata.infrastructure import auction_source as em_auction
from app.marketdata.infrastructure.auction_source import (
    MAX_PAGES,
    PAGE_SIZE,
    EastmoneyAuctionAdapter,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ
from app.system.application.scheduler import _needs_another_round, _terminal_failure

IN_WINDOW = datetime(2026, 11, 20, 9, 26, 0, tzinfo=CN_TZ)  # 周五窗口内
AFTER_WINDOW = datetime(2026, 11, 20, 9, 32, 0, tzinfo=CN_TZ)  # 窗口已关
TRADE_DATE = IN_WINDOW.date()


def _tick(code: str = "600000", *, price: str = "11.00") -> AuctionTick:
    return AuctionTick(
        code=code,
        auction_price=Decimal(price),
        prev_close=Decimal("10.00"),
        change_pct=Decimal("0.10"),
        auction_volume=100000,
        auction_amount=Decimal(1100000),
        limit_up=Decimal("11.00"),
        is_limit=True,
    )


def _raw(code: str) -> dict[str, Any]:
    return {
        "f12": code,
        "f14": f"股{code}",
        "f2": 11.0,
        "f3": 10.0,
        "f5": 1000,
        "f6": 11000,
        "f18": 10.0,
    }


# ------------------------------------------------------------------ 适配器层


def _stub_adapter(
    monkeypatch: pytest.MonkeyPatch, pages: dict[int, tuple[int, list[dict] | None]]
) -> tuple[EastmoneyAuctionAdapter, list[int]]:
    """`_fetch_page` 桩：`pages[页码] = (total, rows | None)`，None 表示该页抛错。"""
    monkeypatch.setattr(em_auction, "_SLEEP", 0.0)
    adapter = EastmoneyAuctionAdapter(httpx.AsyncClient())
    requested: list[int] = []

    async def fake(page: int) -> tuple[int, list[dict]]:
        requested.append(page)
        total, rows = pages[page]
        if rows is None:
            raise DataUnavailable(f"stub page {page}")
        return total, rows

    adapter._fetch_page = fake  # type: ignore[method-assign]
    return adapter, requested


async def test_adapter_all_pages_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, requested = _stub_adapter(
        monkeypatch,
        {
            1: (150, [_raw(f"60{i:04d}") for i in range(PAGE_SIZE)]),
            2: (150, [_raw(f"61{i:04d}") for i in range(50)]),
        },
    )
    batch = await adapter.fetch_auction_batch()
    assert batch.complete
    assert len(batch.ticks) == 150
    assert requested == [1, 2]  # 按 total 只要求两页，不多打上游


async def test_adapter_second_page_failure_counts_failed_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, requested = _stub_adapter(
        monkeypatch,
        {
            1: (300, [_raw(f"60{i:04d}") for i in range(PAGE_SIZE)]),
            2: (300, None),
            3: (300, [_raw(f"61{i:04d}") for i in range(PAGE_SIZE)]),
        },
    )
    batch = await adapter.fetch_auction_batch()
    assert batch.failed_pages == 1
    assert not batch.complete
    assert len(batch.ticks) == 2 * PAGE_SIZE
    assert requested == [1, 2, 3]  # 失败页不中断后续页


async def test_adapter_silent_shortfall_marks_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """total 说有 300 行、第 2 页却给空行：静默少也要标 truncated（不静默放行）。"""
    monkeypatch.setattr(em_auction, "_SLEEP", 0.0)
    adapter = EastmoneyAuctionAdapter(httpx.AsyncClient())

    async def fake(page: int) -> tuple[int, list[dict]]:
        if page == 1:
            return 300, [_raw(f"60{i:04d}") for i in range(PAGE_SIZE)]
        return 300, []

    adapter._fetch_page = fake  # type: ignore[method-assign]
    batch = await adapter.fetch_auction_batch()
    assert batch.truncated
    assert not batch.complete


async def test_adapter_page_cap_marks_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(em_auction, "_SLEEP", 0.0)
    total = (MAX_PAGES + 1) * PAGE_SIZE
    requested: list[int] = []
    adapter = EastmoneyAuctionAdapter(httpx.AsyncClient())

    async def fake(page: int) -> tuple[int, list[dict]]:
        requested.append(page)
        return total, [_raw(f"{(page * 1000 + i) % 1000000:06d}") for i in range(PAGE_SIZE)]

    adapter._fetch_page = fake  # type: ignore[method-assign]
    batch = await adapter.fetch_auction_batch()
    assert batch.truncated
    assert MAX_PAGES in requested
    assert MAX_PAGES + 1 not in requested  # 有界：不越上限空转


async def test_adapter_fetch_auction_still_returns_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：列表入口（探活/对拍）形状不变。"""
    monkeypatch.setattr(em_auction, "_SLEEP", 0.0)
    adapter = EastmoneyAuctionAdapter(httpx.AsyncClient())

    async def fake(page: int) -> tuple[int, list[dict]]:
        return 1, [_raw("600000")]

    adapter._fetch_page = fake  # type: ignore[method-assign]
    rows = await adapter.fetch_auction()
    assert isinstance(rows, list)
    assert rows[0].code == "600000"


# -------------------------------------------------------------------- 用例层


class _BatchSource:
    def __init__(
        self,
        ticks: list[AuctionTick],
        *,
        failed_pages: int = 0,
        truncated: bool = False,
    ) -> None:
        self._batch = AuctionFetch(
            ticks=tuple(ticks), failed_pages=failed_pages, truncated=truncated
        )

    async def fetch_auction_batch(self) -> AuctionFetch:
        return self._batch


class _ListOnlySource:
    """旧契约源：只有列表入口（探活兼容路径），给不出完整性。"""

    def __init__(self, ticks: list[AuctionTick]) -> None:
        self.ticks = ticks

    async def fetch_auction(self) -> list[AuctionTick]:
        return self.ticks


class _Repo:
    def __init__(self, *, stored: bool = False) -> None:
        self.rows: list[AuctionTick] = []
        self.stored = stored

    async def upsert_auction(
        self, rows, *, trade_date, captured_at, ingested_at, source=None
    ) -> int:
        self.rows.extend(rows)
        return len(rows)

    async def has_auction(self, *, trade_date: date) -> bool:
        return self.stored or bool(self.rows)


class _Recorder:
    def __init__(self, *, open_partial: bool = False, raise_on_probe: bool = False) -> None:
        self.open = open_partial
        self.raise_on_probe = raise_on_probe
        self.records: list[dict[str, Any]] = []
        self.resolves: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> bool:
        self.records.append(kwargs)
        self.open = True
        return True

    async def resolve(self, **kwargs: Any) -> int:
        self.resolves.append(kwargs)
        self.open = False
        return 1

    async def has_open(self, **kwargs: Any) -> bool:
        if self.raise_on_probe:
            raise RuntimeError("probe down")
        return self.open


def _auction(source: Any, repo: Any, recorder: Any) -> CollectAuction:
    return CollectAuction(source, repo, gap_recorder=recorder)


async def test_partial_round_writes_but_claims_not_done() -> None:
    repo, recorder = _Repo(), _Recorder()
    source = _BatchSource([_tick("600000"), _tick("600001")], failed_pages=2)

    result = await _auction(source, repo, recorder).execute(now=IN_WINDOW)
    payload = result.to_payload()

    assert result.ran is True and result.written == 2  # 已落库部分保留
    assert result.skipped == "fetch_failed"  # 但不满足「采完」语义
    assert result.failed_pages == 2
    assert "auction:pages_failed:2" in result.gaps
    assert _needs_another_round(payload) is True  # 窗口内下一轮继续补
    assert recorder.records and recorder.records[0]["code"] == PARTIAL_GAP_CODE
    assert recorder.records[0]["data_point"] == AUCTION_DATA_POINT


async def test_complete_round_after_partial_resolves_gap() -> None:
    repo, recorder = _Repo(), _Recorder(open_partial=True)
    source = _BatchSource([_tick("600000")])

    result = await _auction(source, repo, recorder).execute(now=IN_WINDOW)

    assert result.skipped is None and result.ran is True
    assert recorder.resolves and recorder.resolves[0]["code"] == PARTIAL_GAP_CODE
    assert recorder.open is False


async def test_window_close_with_open_partial_is_terminal_failure() -> None:
    repo, recorder = _Repo(stored=True), _Recorder(open_partial=True)
    source = _BatchSource([_tick()])

    result = await _auction(source, repo, recorder).execute(now=AFTER_WINDOW)
    payload = result.to_payload()

    assert result.skipped == "window_missed"
    assert result.failure and "partial" in result.failure
    assert _needs_another_round(payload) is False  # 窗口关不再续跑
    assert _terminal_failure(payload)  # task_run 记 error，覆盖假绿不再可能


async def test_window_close_complete_day_skips_quietly() -> None:
    repo, recorder = _Repo(stored=True), _Recorder(open_partial=False)
    result = await _auction(_BatchSource([_tick()]), repo, recorder).execute(
        now=AFTER_WINDOW
    )
    assert result.skipped == "outside_auction_window"
    assert result.failure is None


async def test_window_close_probe_error_is_conservative() -> None:
    """缺口探测抛错：不能静默放行「已采齐」，按不完整报终态。"""
    repo, recorder = _Repo(stored=True), _Recorder(raise_on_probe=True)
    result = await _auction(_BatchSource([_tick()]), repo, recorder).execute(
        now=AFTER_WINDOW
    )
    assert result.skipped == "window_missed" and result.failure


async def test_list_only_source_falls_back_compatibility() -> None:
    """未实现批次契约的源：warning 点名后按取到即完整（兼容旧替身/旧插件）。"""
    repo, recorder = _Repo(), _Recorder()
    result = await _auction(_ListOnlySource([_tick()]), repo, recorder).execute(
        now=IN_WINDOW
    )
    assert result.ran is True and result.skipped is None
    assert result.written == 1


async def test_invalid_rows_with_partial_keeps_retryable_and_gap() -> None:
    """全批脏行 + 页失败：invalid_rows 本身可重试，partial 缺口也要记上。"""
    repo, recorder = _Repo(), _Recorder()
    source = _BatchSource([_tick(price="0")], failed_pages=1)

    result = await _auction(source, repo, recorder).execute(now=IN_WINDOW)

    assert result.skipped == "invalid_rows"
    assert "auction:pages_failed:1" in result.gaps
    assert recorder.records and recorder.records[0]["code"] == PARTIAL_GAP_CODE
