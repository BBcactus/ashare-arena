"""东财三池（涨停/炸板/跌停）翻页取数（item 265）。

背景：`getTopic{ZT,ZB,DT}Pool` 接受 `pagesize` 但按页截断。2026-11-27 实测
`pagesize=300` 时上游 `tc=419` 只回 300 条，采集落库后页面「涨停 300 家」，
而当天实际 400+。这类上游「安静少给」不会报错，只能靠 `tc` 自校验。

这里用桩替掉 `_get_json`，断言四件事：
1. 多页拼起来 == 上游 `tc`（不被单页条数截断）；
2. 按代码去重（盘中列表变动会产生跨页重复）；
3. `pool` 少于页大小时提前结束，不空转打上游；
4. 首页 `data=null` 仍照旧抛 `DataUnavailable`（非交易日口径不能变）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest

from app.marketdata.infrastructure.eastmoney import POOL_PAGE_SIZE, EastmoneyAdapter
from app.shared.kernel.errors import DataUnavailable

TRADE_DATE = date(2026, 11, 27)


def _row(code: str) -> dict[str, Any]:
    return {"c": code, "n": f"股票{code}"}


def _stub_adapter(pages: list[list[dict[str, Any]] | None], calls: list[str], total: int | None = None) -> EastmoneyAdapter:
    """构造一个 `_get_json` 按 `Pageindex` 返回预设页的适配器。"""
    adapter = EastmoneyAdapter(httpx.AsyncClient(), install_edge=False)

    async def fake_get_json(url: str, params: dict[str, Any], *, endpoint: str) -> dict[str, Any]:
        page_index = int(params["Pageindex"])
        calls.append(params["Pageindex"])
        page = pages[page_index] if page_index < len(pages) else []
        if page is None:
            return {"data": None}
        return {"data": {"tc": total if total is not None else sum(len(p) for p in pages if p), "pool": page}}

    adapter._get_json = fake_get_json  # type: ignore[method-assign]
    return adapter


async def test_collects_all_pages_beyond_single_page_size() -> None:
    total = POOL_PAGE_SIZE + 23
    pages = [
        [_row(f"{600000 + i}") for i in range(POOL_PAGE_SIZE)],
        [_row(f"{700000 + i}") for i in range(23)],
    ]
    calls: list[str] = []
    adapter = _stub_adapter(pages, calls)

    items = await adapter._fetch_pool_items("zt", TRADE_DATE)

    assert len(items) == total
    assert [call for call in calls] == ["0", "1"]


async def test_dedupes_codes_across_pages() -> None:
    # 盘中新封板把列表整体后移：第 1 页尾与第 2 页头会出现同一只。
    pages = [
        [_row(f"{600000 + i}") for i in range(POOL_PAGE_SIZE)],
        [_row(f"{600000 + POOL_PAGE_SIZE - 1}"), _row("600999")],
    ]
    adapter = _stub_adapter(pages, [], total=POOL_PAGE_SIZE + 1)

    items = await adapter._fetch_pool_items("zt", TRADE_DATE)

    codes = [item["c"] for item in items]
    assert len(codes) == len(set(codes))
    assert "600999" in codes


async def test_stops_when_page_shorter_than_page_size() -> None:
    pages = [[_row(f"{600000 + i}") for i in range(10)]]
    calls: list[str] = []
    adapter = _stub_adapter(pages, calls)

    items = await adapter._fetch_pool_items("zb", TRADE_DATE)

    assert len(items) == 10
    assert calls == ["0"]


async def test_incomplete_pool_is_reported_as_missing() -> None:
    adapter = _stub_adapter([[_row(str(i)) for i in range(300)], []], [], total=420)
    with pytest.raises(DataUnavailable, match="300/420"):
        await adapter._fetch_pool_items("zt", TRADE_DATE)


async def test_first_page_null_raises_data_unavailable() -> None:
    adapter = _stub_adapter([None], [])

    with pytest.raises(DataUnavailable):
        await adapter._fetch_pool_items("dt", TRADE_DATE)
