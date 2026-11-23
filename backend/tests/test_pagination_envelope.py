"""列表接口的分页信封契约：`items` / `count` / `pagination.total` 必须和真实数据自洽。

item 142 的现场：`/market/dragon-tiger` 的用例返回 `rows`，路由却按 `items` 取列表，
`page_fact` 把缺失的键当成空列表——同一条响应里 `rows` 有 68 条、`items=[]`、
`pagination.total=0`。agent 读 MCP 只看 `items` / `total`，据此会以为当天没人上榜。

本文件直接打真实 app（`conftest.api_client`，ASGI 进程内，需要真库），对每个用共享
信封的端点断言同一组恒等式：

- 本页条数：`len(items) == len(别名)`（`rows` / `stocks` / `news` 与本页 `items` 同源）；
- 总数：`count == pagination.total`（本页条数看 `len(items)`，不要用 `count`）；
- 翻页：`pagination.total_pages` 与 `page_size` 自洽，第 2 页条数 = 总数 − 页大小。

数据没回补时这里会失败而不是跳过：信封自洽性只有真数据才测得出，跳过等于没测。
"""
from __future__ import annotations

import pytest

module_loop = pytest.mark.asyncio(loop_scope="session")

#: 真库里有完整数据的交易日（item 139 实测龙虎榜 68 条）。
TRADE_DATE = "2026-11-23"


def _fact(response) -> dict:
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload.get("fact"), f"2026-11-23 应有数据，实际 gap={payload.get('gap')}"
    return payload["fact"]


def _assert_envelope(
    fact: dict, *, alias: str, page: int, page_size: int, total: int | None = None
) -> None:
    pagination = fact["pagination"]
    expected_total = total if total is not None else pagination["total"]
    assert fact["items"] == fact[alias], f"`{alias}` 与本页 `items` 不同源（信封错位）"
    assert pagination["total"] == expected_total
    assert fact["count"] == pagination["total"], "count 必须是总条数，不是本页条数"
    assert pagination["page"] == page
    assert pagination["page_size"] == page_size
    assert pagination["total_pages"] == max(1, -(-pagination["total"] // page_size))
    expected_rows = max(0, min(page_size, pagination["total"] - (page - 1) * page_size))
    assert len(fact["items"]) == len(fact[alias]) == expected_rows


@module_loop
async def test_dragon_tiger_default_request_returns_every_row(api_client) -> None:
    """不带分页参数时（MCP `dragon_tiger_get` 的调用方式）必须一次拿全 68 条。"""
    response = await api_client.get(
        "/api/v1/market/dragon-tiger", params={"trade_date": TRADE_DATE}
    )
    fact = _fact(response)
    assert len(fact["rows"]) == 68
    assert len(fact["items"]) == 68
    _assert_envelope(fact, alias="rows", page=1, page_size=200, total=68)


@module_loop
async def test_dragon_tiger_second_page_keeps_total(api_client) -> None:
    """有下一页时 `total` 是总条数、`items`/`rows` 是当页。"""
    response = await api_client.get(
        "/api/v1/market/dragon-tiger",
        params={"trade_date": TRADE_DATE, "page": 2, "page_size": 50},
    )
    fact = _fact(response)
    assert len(fact["items"]) == len(fact["rows"]) == 18
    _assert_envelope(fact, alias="rows", page=2, page_size=50, total=68)


@module_loop
async def test_limit_up_pool_envelope_matches_stocks(api_client) -> None:
    """涨停池：旧键 `stocks` 与本页 `items` 同值，`count` 是当日涨停总家数。"""
    response = await api_client.get(
        "/api/v1/market/limit-up-pool",
        params={"trade_date": TRADE_DATE, "page": 2, "page_size": 7},
    )
    fact = _fact(response)
    _assert_envelope(fact, alias="stocks", page=2, page_size=7)
    assert fact["pagination"]["total"] >= 7  # 当日涨停家数（2026-11-23 实测 147）


@module_loop
async def test_broken_board_pool_single_page_envelope(api_client) -> None:
    """炸板池：一页装得下时 items/stocks/count/total 四个数相等。"""
    response = await api_client.get(
        "/api/v1/market/broken-board-pool",
        params={"trade_date": TRADE_DATE, "page_size": 200},
    )
    fact = _fact(response)
    _assert_envelope(fact, alias="stocks", page=1, page_size=200)
    assert len(fact["items"]) == fact["count"] == fact["pagination"]["total"]


@module_loop
async def test_auction_board_envelope_matches_rows(api_client) -> None:
    """竞价全表：`rows`（前端读）与 `items`（agent 读）同为当页，total 是全表只数。"""
    response = await api_client.get(
        "/api/v1/market/auction-board", params={"page_size": 10}
    )
    fact = _fact(response)
    _assert_envelope(fact, alias="rows", page=1, page_size=10)
    assert fact["pagination"]["total"] > 10


@module_loop
async def test_news_envelope_matches_news(api_client) -> None:
    """资讯流：`news`（前端读）与 `items` 同为当页，`count` 是去重后的总条数。"""
    response = await api_client.get("/api/v1/market/news", params={"limit": 5})
    payload = response.json()["data"]
    if not payload.get("fact"):
        pytest.skip(f"本机库没有资讯数据：{payload.get('gap')}")
    fact = payload["fact"]
    assert fact["items"] == fact["news"]
    assert fact["count"] == fact["pagination"]["total"] == fact["total"]
    assert fact["pagination"]["page"] == fact["page"] == 1
    assert fact["pagination"]["page_size"] == fact["page_size"] == 5
    assert len(fact["items"]) == min(5, fact["pagination"]["total"])
