"""S1-fix：盘中选股快照批量取数从 `ulist.np/get` 换成 `clist/get` 全市场分页。

只测适配器的取数/翻页/失败语义（离线，monkeypatch `_get_json`）：
- 按 `fid=f12` 升序翻页到底，全市场不重不漏；
- 只返回 `requested` 里的代码，上游没返回的进 `empty_codes`；
- 页级失败进 `failed_batches`，整批拿不到才抛 `DataUnavailable`；
- 首轮全挂时提前收手，不把每页的退避全等一遍。
"""
from __future__ import annotations

import httpx
import pytest

from app.marketdata.infrastructure.eastmoney import (
    ALL_A_SHARE_FS,
    EastmoneyAdapter,
)
from app.shared.kernel.errors import DataUnavailable


def _row(code: str, *, price: object = 10.0) -> dict[str, object]:
    return {
        "f2": price,
        "f3": 1.0,
        "f5": 100,
        "f6": 1_000_000.0,
        "f10": 1.5,
        "f12": code,
        "f14": f"股票{code}",
        "f18": 9.9,
        "f124": 1767225600,
    }


def _market_codes(total: int) -> list[str]:
    return [f"{index:06d}" for index in range(total)]


def _fake_clist(
    total: int,
    *,
    fail_pages: set[int] | None = None,
    fail_once: set[int] | None = None,
    short_pages: set[int] | None = None,
):
    """模拟 clist 分页；`fail_*` 抛 DataUnavailable，`short_pages` 返回空 diff。"""
    calls: list[tuple[int, dict[str, str], str]] = []
    once = set(fail_once or ())
    failing = set(fail_pages or ())
    short = set(short_pages or ())

    async def fake(url: str, params: dict[str, str], *, endpoint: str):
        pn = int(params["pn"])
        calls.append((pn, dict(params), endpoint))
        if pn in once:
            once.discard(pn)
            raise DataUnavailable("模拟断连")
        if pn in failing:
            raise DataUnavailable("模拟断连")
        diff: list[dict[str, object]] = []
        if pn not in short:
            start = (pn - 1) * 100
            diff = [_row(code) for code in _market_codes(total)[start : start + 100]]
        return {"data": {"total": total, "diff": diff}}

    return fake, calls


def _adapter(client: httpx.AsyncClient) -> EastmoneyAdapter:
    return EastmoneyAdapter(client, install_edge=False)


async def test_pages_whole_market_once_and_only_returns_requested():
    total = 250
    fake, calls = _fake_clist(total)
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(
            _market_codes(total), retry_delays=()
        )

    assert batch.requested == total
    assert batch.failed_batches == 0
    assert batch.empty_codes == ()
    assert len(batch.rows) == total
    assert {row.code for row in batch.rows} == set(_market_codes(total))
    # 三页各取一次：首页确定 total，其余页并发补齐。
    assert sorted(pn for pn, _, _ in calls) == [1, 2, 3]
    params = calls[0][1]
    assert params["fid"] == "f12"  # 按代码升序，盘中跨页不漂移
    assert params["fs"] == ALL_A_SHARE_FS
    assert params["pz"] == "100"
    assert calls[0][2] == "clist/get/live-screen"


async def test_filters_rows_to_requested_universe():
    total = 250
    fake, _ = _fake_clist(total)
    wanted = ["000005", "000150"]
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(wanted, retry_delays=())

    assert [row.code for row in batch.rows] == wanted
    assert batch.requested == 2


async def test_page_failure_counts_failed_batch_without_mislabelling_empty_codes():
    total = 250
    fake, _ = _fake_clist(total, fail_pages={2})
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(
            _market_codes(total), retry_delays=()
        )

    assert batch.requested == total
    assert batch.failed_batches == 1
    # 第 2 页失败且没有重试：第 1 页 100 + 第 3 页 50。
    assert len(batch.rows) == 150
    # 失败页上的代码不是「上游确实没返回」，不能记 empty_codes。
    assert batch.empty_codes == ()


async def test_retries_failed_page_and_recovers():
    total = 250
    fake, calls = _fake_clist(total, fail_once={2})
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(
            _market_codes(total), retry_delays=(0,)
        )

    assert batch.failed_batches == 0
    assert len(batch.rows) == total
    assert sum(1 for pn, _, _ in calls if pn == 2) == 2  # 首轮失败 + 重试成功


async def test_whole_batch_unavailable_raises():
    fake, _ = _fake_clist(250, fail_pages={1})
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        with pytest.raises(DataUnavailable, match="整批缺失"):
            await adapter.get_live_screen_quotes(
                _market_codes(250), retry_delays=()
            )


async def test_early_stop_when_retry_round_has_zero_success():
    total = 1000
    fake, calls = _fake_clist(total, fail_pages=set(range(2, 11)))
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(
            _market_codes(total), retry_delays=(0, 0)
        )

    assert len(batch.rows) == 100
    assert batch.failed_batches == 9
    # 9 页 × 首轮 + 9 页 × 一轮重试（零成功即收手），不再等第二、三轮退避。
    assert sum(1 for pn, _, _ in calls if pn > 1) == 18


async def test_missing_rows_vs_total_raises_incomplete_pagination():
    total = 250
    fake, _ = _fake_clist(total, short_pages={3})
    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        with pytest.raises(DataUnavailable, match="分页不完整"):
            await adapter.get_live_screen_quotes(
                _market_codes(total), retry_delays=()
            )


async def test_missing_total_raises_instead_of_silently_returning_one_page():
    async def fake(url: str, params: dict[str, str], *, endpoint: str):
        return {"data": {"diff": [_row("000001")]}}

    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        with pytest.raises(DataUnavailable, match="缺少 total"):
            await adapter.get_live_screen_quotes(["000001"], retry_delays=())


async def test_suspended_row_goes_to_empty_codes():
    total = 3
    codes = _market_codes(total)

    async def fake(url: str, params: dict[str, str], *, endpoint: str):
        return {
            "data": {
                "total": total,
                "diff": [_row(codes[0]), _row(codes[1], price="-"), _row(codes[2])],
            }
        }

    async with httpx.AsyncClient() as client:
        adapter = _adapter(client)
        adapter._get_json = fake  # type: ignore[method-assign]
        batch = await adapter.get_live_screen_quotes(codes, retry_delays=())

    assert [row.code for row in batch.rows] == [codes[0], codes[2]]
    assert batch.empty_codes == (codes[1],)
