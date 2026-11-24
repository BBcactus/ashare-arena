"""真库：涨停池分页必须给真实 `total` 并自报截断（item 145）。

背景：`GET /api/v1/market/limit-up-pool` 曾默认 `page_size=50`，2026-11-23 实际
147 只涨停却只回 50 只，响应里没有截断标记——agent 把 `len(items)` 当涨停家数，
情绪、板块强度全跟着错。这里用真库断言三件事：
1. 不传分页参数时 `pagination.total` 等于库里当日真实总量，且 `truncated` 正确；
2. `page_size=200` 能覆盖单日常态全量；
3. 翻页按 code 集合无重复、无遗漏；`page_size` 超上限是 422（不静默夹紧）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from sqlalchemy import func, select

from app.marketdata.infrastructure.models import ZtPool
from app.shared.infra.db import session_scope
from app.shared.kernel.pagination import MAX_PAGE_SIZE

pytestmark = pytest.mark.asyncio(loop_scope="session")

POOL_URL = "/api/v1/market/limit-up-pool"


async def _db_count(day: date) -> int:
    async with session_scope() as session:
        value = await session.scalar(
            select(func.count()).select_from(ZtPool).where(ZtPool.trade_date == day)
        )
    return int(value or 0)


async def _db_codes(day: date) -> set[str]:
    async with session_scope() as session:
        rows = await session.scalars(select(ZtPool.code).where(ZtPool.trade_date == day))
        return set(rows)


async def _busiest_day() -> date:
    """取涨停家数最多的一天：翻页用例需要 >50 条的真实数据，不能依赖「今天是哪天」。"""
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ZtPool.trade_date, func.count().label("n"))
                .group_by(ZtPool.trade_date)
                .order_by(func.count().desc())
                .limit(1)
            )
        ).first()
    if row is None:
        pytest.skip("真库 zt_pool 没有数据")
    return row[0]


async def _get(client: Any, **params: Any) -> dict[str, Any]:
    response = await client.get(POOL_URL, params=params)
    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact, "涨停池返回了 gap，无法验证分页"
    return fact


@pytest.mark.env_data
async def test_default_request_reports_true_total(api_client: Any) -> None:
    """不传参数：默认页就应当覆盖单日常态全量，并给出真实 total 与 truncated。"""
    fact = await _get(api_client)
    day = date.fromisoformat(fact["trade_date"])
    total = await _db_count(day)
    if total == 0:
        pytest.skip(f"{day} 涨停池为空")

    assert fact["pagination"]["total"] == total
    assert fact["count"] == total
    assert len(fact["items"]) == min(total, MAX_PAGE_SIZE)
    assert fact["truncated"] is (total > MAX_PAGE_SIZE)
    assert f"共 {total} 条" in fact["page_note"]


async def test_page_size_200_covers_full_day(api_client: Any) -> None:
    day = await _busiest_day()
    total = await _db_count(day)
    fact = await _get(api_client, date=day.isoformat(), page_size=MAX_PAGE_SIZE)

    assert fact["pagination"]["total"] == total
    assert len(fact["items"]) == min(total, MAX_PAGE_SIZE)
    assert fact["truncated"] is (total > MAX_PAGE_SIZE)
    if total <= MAX_PAGE_SIZE:
        assert {item["code"] for item in fact["items"]} == await _db_codes(day)


async def test_page_two_has_no_duplicates_and_pages_cover_everything(
    api_client: Any,
) -> None:
    day = await _busiest_day()
    total = await _db_count(day)
    if total <= 50:
        pytest.skip(f"{day} 只有 {total} 只涨停，翻页用例需要 >50 条")

    first = await _get(api_client, date=day.isoformat(), page=1, page_size=50)
    second = await _get(api_client, date=day.isoformat(), page=2, page_size=50)
    first_codes = [item["code"] for item in first["items"]]
    second_codes = [item["code"] for item in second["items"]]

    assert len(first_codes) == 50
    assert len(second_codes) == min(50, total - 50)
    assert set(first_codes).isdisjoint(second_codes)

    # 逐页收齐，用 id 集合断言「无重复、无遗漏」。
    seen: list[str] = []
    page = 1
    while True:
        body = await _get(api_client, date=day.isoformat(), page=page, page_size=50)
        seen.extend(item["code"] for item in body["items"])
        if body["pagination"]["page"] >= body["pagination"]["total_pages"]:
            break
        page += 1

    assert len(seen) == len(set(seen)) == total
    assert set(seen) == await _db_codes(day)


async def test_page_size_over_limit_is_structured_422(api_client: Any) -> None:
    response = await api_client.get(POOL_URL, params={"page_size": MAX_PAGE_SIZE + 1})
    assert response.status_code == 422
    assert response.json()["detail"]
