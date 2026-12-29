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

from datetime import date

import pytest
from sqlalchemy import text

from app.shared.infra.db import get_engine

module_loop = pytest.mark.asyncio(loop_scope="session")
#: 依赖真库行情数据；CI 空库时由 tests/conftest.py 统一 skip。
env_data = pytest.mark.env_data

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
@env_data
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
@env_data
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
@env_data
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
@env_data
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
@env_data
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


# ---------------------------------------------------------------- item 146 补齐


async def _expected_sector_codes(kind: str, trade_date: str) -> set[str]:
    # 独立从目录和同日快照取全集，不能用接口自己报的 total 作为期待值。
    async with get_engine().connect() as conn:
        rows = await conn.execute(text("""
            SELECT board_code FROM sector_meta WHERE kind=:kind
            UNION
            SELECT board_code FROM sector_daily WHERE kind=:kind AND trade_date=:day
        """), {"kind": kind, "day": date.fromisoformat(str(trade_date))})
        return set(rows.scalars())


@module_loop
@env_data
async def test_sector_board_total_covers_catalog_beyond_old_500_cap(api_client) -> None:
    """板块数量随目录变化；逐页结果须等于数据库全集，不能把历史 500 截断写死为契约。"""
    for kind in ("industry", "concept"):
        first = _fact(await api_client.get("/api/v1/market/sector-board", params={"kind": kind, "page_size": 200}))
        expected = await _expected_sector_codes(kind, first["trade_date"])
        assert len(expected) > 200, "需要跨页数据验证截断契约"
        _assert_envelope(first, alias="boards", page=1, page_size=200, total=len(expected))
        actual = [row["board_code"] for row in first["items"]]
        for page in range(2, first["pagination"]["total_pages"] + 1):
            payload = _fact(await api_client.get("/api/v1/market/sector-board", params={"kind": kind, "page": page, "page_size": 200}))
            _assert_envelope(payload, alias="boards", page=page, page_size=200, total=len(expected))
            actual.extend(row["board_code"] for row in payload["items"])
        assert len(actual) == len(set(actual)) == len(expected)
        assert set(actual) == expected


@module_loop
@env_data
async def test_sector_board_clamps_out_of_range_page(api_client) -> None:
    """页码越界收敛到最后一页，不能返回空页让调用方以为板块没了。"""
    fact = _fact(
        await api_client.get(
            "/api/v1/market/sector-board", params={"page": 999, "page_size": 50}
        )
    )
    assert fact["pagination"]["page"] == fact["pagination"]["total_pages"]
    assert len(fact["items"]) > 0
    assert fact["count"] == fact["pagination"]["total"] == len(await _expected_sector_codes("industry", fact["trade_date"]))


@module_loop
@env_data
async def test_lhb_seats_and_profiles_return_all(api_client) -> None:
    """活跃席位 / 画像都是小表：默认一次取全，不再被 limit=50 切掉。

    席位总数随 LHB 快照漂移（item 390 重新导出后是 183，旧断言写死 184），所以总数从
    响应里取，不写死；断的是「默认页把整表一次给全、信封与翻页自洽」这个契约。
    """
    seats = _fact(await api_client.get("/api/v1/market/lhb/seats"))
    profiles = _fact(await api_client.get("/api/v1/market/lhb/profiles"))
    seat_total = seats["pagination"]["total"]
    profile_total = profiles["pagination"]["total"]
    # 场景前置：两张表都要超过旧的 limit=50（否则测不出截断），且装得进默认页（一次取全）。
    assert profile_total > 50, f"画像表只有 {profile_total} 条，测不出旧的 limit=50 截断"
    assert 100 < seat_total <= 200, (
        f"席位表 {seat_total} 条：需 >100 才能测第二页，需 ≤200 才能被默认页一次取全"
    )
    _assert_envelope(seats, alias="seats", page=1, page_size=200, total=seat_total)
    _assert_envelope(
        profiles, alias="profiles", page=1, page_size=200, total=profile_total
    )

    page2 = _fact(
        await api_client.get(
            "/api/v1/market/lhb/seats", params={"page": 2, "page_size": 100}
        )
    )
    assert len(page2["items"]) == seat_total - 100
    _assert_envelope(page2, alias="seats", page=2, page_size=100, total=seat_total)


@module_loop
@env_data
async def test_lhb_dates_total_is_history_not_page(api_client) -> None:
    """龙虎榜日期条：total 是全部历史天数，不是本页条数（旧 limit=12 只给 12 个且不说总量）。

    条数不写死：每个交易日收盘后多一条（1239 → 1240 就会误报），断的是「total 覆盖全量、
    默认页只截 200 条」这个契约，与 `test_limit_up_dates_marks_complete_not_truncated` 同口径。
    """
    default = _fact(await api_client.get("/api/v1/market/lhb/dates"))
    total = default["pagination"]["total"]
    assert default["count"] == total > 200
    assert len(default["items"]) == 200  # 默认页大小 MAX_PAGE_SIZE
    assert default["truncated"] is True and default["complete"] is False
    assert "本页" in default["page_note"]

    legacy = _fact(await api_client.get("/api/v1/market/lhb/dates", params={"limit": 12}))
    assert len(legacy["items"]) == 12
    assert legacy["pagination"]["total"] == total
    assert legacy["truncated"] is True


@module_loop
@env_data
async def test_limit_up_dates_marks_complete_not_truncated(api_client) -> None:
    """日期列表是全量返回（emotion ∩ zt_pool），要标 complete 避免瞎猜。

    条数不写死：每天收盘后多一个交易日（27 → 28 就会误报），断的是「全量返回」这个契约。
    """
    fact = _fact(await api_client.get("/api/v1/market/limit-up/dates"))
    total = fact["pagination"]["total"]
    assert total > 0
    assert fact["total"] == total
    assert fact["count"] == len(fact["items"]) == total
    assert fact["complete"] is True and fact["truncated"] is False


async def _auction_sample_date(min_rows: int = 1000) -> tuple[str, int]:
    """从真库挑一个「集合竞价数据足够满」的交易日，避免把某一天写死。"""
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(
                text(
                    """
                    SELECT trade_date::text AS d, count(*) AS n
                    FROM auction_daily
                    GROUP BY trade_date
                    HAVING count(*) >= :min_rows
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """
                ),
                {"min_rows": min_rows},
            )
        ).first()
    assert row is not None, "真库没有足够满的集合竞价日（需要先跑一次竞价采集）"
    return row.d, int(row.n)


@module_loop
@env_data
async def test_auction_pages_through_all_quotes(api_client) -> None:
    """集合竞价：整日一次给全（旧 limit=50/200 只给头部且没有 total）。"""
    trade_date, total = await _auction_sample_date()
    first = _fact(
        await api_client.get(
            "/api/v1/market/auction", params={"trade_date": trade_date}
        )
    )
    assert first["pagination"]["total"] == total
    _assert_envelope(
        first, alias="rows", page=1, page_size=50, total=total
    )

    second = _fact(
        await api_client.get(
            "/api/v1/market/auction",
            params={"trade_date": trade_date, "page": 2, "page_size": 100},
        )
    )
    assert len(second["items"]) == 100
    _assert_envelope(second, alias="rows", page=2, page_size=100, total=total)

    # 页码越界收敛到末页（不是「当日没数据」的 gap）
    last = _fact(
        await api_client.get(
            "/api/v1/market/auction",
            params={"trade_date": trade_date, "page": 999, "page_size": 50},
        )
    )
    expected_pages = max(1, -(-total // 50))
    expected_tail = total - (expected_pages - 1) * 50
    assert last["pagination"]["page"] == last["pagination"]["total_pages"] == expected_pages
    assert len(last["items"]) == expected_tail

    # 没有竞价数据的日子是 gap（数据没到），不是「截断成 0 条」
    empty = await api_client.get(
        "/api/v1/market/auction", params={"trade_date": "2026-11-23"}
    )
    payload = empty.json()["data"]
    assert payload.get("fact") is None
    assert payload.get("gap")


@module_loop
@env_data
async def test_sprint_pool_is_complete_by_default(api_client) -> None:
    """强势股池：真库当日全量（上游上限 300），默认 200 一页即全量。

    条数不写死：池子每天随行情变化（56 → 72 → 83 都会误报），断的是「一页装得下」这个契约；
    超过 200 条时必须自报截断（`page_fact` 的 `truncated = returned < total`）。

    空池跟着口径走（2026-11-25 09:07 实测 `count=0, is_final=false`）：强势股池上游
    `getTopicQSPool` 只认当日、不能回查历史，盘前/开盘初期当日确实还没有强势股——
    那是事实不是故障。定格后（15:05 起读库）库空会整响应变 gap，`_fact` 先拦下，
    所以 fact 里出现 `count=0` 只可能是未定格快照。
    """
    fact = _fact(await api_client.get("/api/v1/market/sprint-pool"))
    total = fact["pagination"]["total"]
    _assert_envelope(fact, alias="stocks", page=1, page_size=200, total=total)
    assert fact["complete"] is (total <= 200)
    assert fact["truncated"] is (total > 200)
    if total == 0:
        assert fact["is_final"] is False
        pytest.skip(
            f"强势股池 {fact['trade_date']} 当日还没有数据（盘前/开盘初期上游当日池为空），"
            "完整性断言只在有数据时成立"
        )


@module_loop
@env_data
async def test_small_lists_clamp_out_of_range_page(api_client) -> None:
    """小列表越界页收敛到最后一页（不是空页、不是 500）。"""
    sprint = _fact(
        await api_client.get(
            "/api/v1/market/sprint-pool", params={"page": 99, "page_size": 10}
        )
    )
    p = sprint["pagination"]
    assert p["page"] == p["total_pages"] and p["page_size"] == 10
    assert len(sprint["items"]) == p["total"] - (p["total_pages"] - 1) * 10

    # 龙虎榜日期：页码本身有效时按页切，越界收敛到末页（条数不写死，随交易日增长）
    dates = _fact(
        await api_client.get(
            "/api/v1/market/lhb/dates", params={"page": 999, "page_size": 200}
        )
    )
    p = dates["pagination"]
    assert p["page"] == p["total_pages"]
    assert dates["count"] == p["total"]
    assert len(dates["items"]) == p["total"] - (p["total_pages"] - 1) * 200


@module_loop
async def test_news_pages_and_clamps(api_client) -> None:
    """资讯流也要能翻页：第 2 页与末页都要保持同一 total。"""
    page2 = await api_client.get(
        "/api/v1/market/news", params={"limit": 5, "page": 2}
    )
    payload = page2.json()["data"]
    if not payload.get("fact"):
        pytest.skip(f"本机库没有资讯数据：{payload.get('gap')}")
    fact = payload["fact"]
    assert fact["pagination"]["page"] == 2
    assert fact["count"] == fact["pagination"]["total"]
    assert len(fact["items"]) == min(5, max(0, fact["count"] - 5))

    last = await api_client.get(
        "/api/v1/market/news", params={"limit": 5, "page": 99999}
    )
    tail = last.json()["data"]["fact"]
    assert tail["pagination"]["page"] == tail["pagination"]["total_pages"]
    assert tail["pagination"]["total"] == fact["count"]
