"""龙虎榜席位 payload 带 `grade`/`tags`（item 350 / 方案 S4）。

口径（`docs/design/concept-sectors.md` §4 S4）：
- `grade`/`tags` 来自 `lhb_seat_stats` 最新一版，按席位批量查（分块 `IN`），不在
  domain 层逐席位查库；
- 没有画像的席位是「未知」：`grade=null, tags=[]`，不能推断成「非游资」；
- 一次 `/lhb/detail` 请求只对统计表发一条 SELECT（外加一次 `lhb_seat_alias`，
  不算统计表）。
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import event, func, select

from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.infrastructure.models import LhbSeat, LhbSeatStats
from app.shared.infra.db import get_engine, session_scope

env_data = pytest.mark.env_data
session_loop = pytest.mark.asyncio(loop_scope="session")


def _row(**kw):
    base = {
        "code": "600000",
        "name": "浦发银行",
        "net_buy": "1000",
        "buy_inst": "600",
        "sell_inst": "100",
        "accum_amount": "10000",
        "seats_buy": [
            {
                "name": "机构专用",
                "side": "buy",
                "buy": "600",
                "sell": "0",
                "net": "600",
                "seat_type": "inst",
                "seat_code": "I1",
            },
            {
                "name": "某游资",
                "side": "buy",
                "buy": "500",
                "sell": "0",
                "net": "500",
                "seat_type": "normal",
                "seat_code": "A1",
            },
        ],
        "seats_sell": [
            {
                "name": "某券商",
                "side": "sell",
                "buy": "0",
                "sell": "200",
                "net": "-200",
                "seat_type": "normal",
                "seat_code": "S1",
            },
        ],
    }
    base.update(kw)
    return base


def test_enrich_merges_profile_and_marks_unknown_seats():
    [row] = enrich_lhb_rows(
        [_row()], profiles={"A1": {"grade": "S", "tags": ["打板", "高胜率"]}}
    )
    assert row["seats_buy"][1]["grade"] == "S"
    assert row["seats_buy"][1]["tags"] == ["打板", "高胜率"]
    # 无画像 = 未知，不是「非游资」
    assert row["seats_buy"][0]["grade"] is None
    assert row["seats_buy"][0]["tags"] == []
    assert row["seats_sell"][0]["grade"] is None
    assert row["seats_sell"][0]["tags"] == []


def test_enrich_top_seat_carries_profile():
    [row] = enrich_lhb_rows(
        [_row()], profiles={"A1": {"grade": "A", "tags": ["出货型"]}}
    )
    assert row["top_buy"]["seat_code"] == "I1"
    assert row["top_buy"]["grade"] is None
    assert row["top_sell"]["seat_code"] == "S1"
    assert row["top_sell"]["grade"] is None


async def _latest_lhb_date() -> date | None:
    async with session_scope() as session:
        return (await session.execute(select(func.max(LhbSeat.trade_date)))).scalar()


async def _latest_profiles() -> dict[str, dict]:
    async with session_scope() as session:
        latest = (
            await session.execute(select(func.max(LhbSeatStats.as_of_date)))
        ).scalar()
        if latest is None:
            return {}
        rows = (
            await session.execute(
                select(
                    LhbSeatStats.seat_code, LhbSeatStats.grade, LhbSeatStats.tags
                ).where(LhbSeatStats.as_of_date == latest)
            )
        ).all()
    return {code: {"grade": grade, "tags": list(tags or [])} for code, grade, tags in rows}


@env_data
@session_loop
async def test_lhb_detail_seats_carry_profile_or_null(api_client) -> None:
    trade_date = await _latest_lhb_date()
    profiles = await _latest_profiles()
    if trade_date is None or not profiles:
        pytest.skip("真库没有龙虎榜或席位画像数据（需先回补历史，见 docs/data-bootstrap.md）")

    resp = await api_client.get(
        "/api/v1/market/lhb/detail", params={"trade_date": trade_date.isoformat()}
    )
    assert resp.status_code == 200
    stocks = resp.json()["data"]["fact"]["stocks"]
    seats = [
        seat
        for stock in stocks
        for side in ("seats_buy", "seats_sell")
        for seat in (stock.get(side) or [])
    ]
    assert seats, "最新榜单没有席位明细"

    matched = [seat for seat in seats if seat.get("seat_code") in profiles]
    unknown = [seat for seat in seats if seat.get("seat_code") not in profiles]
    assert matched, f"{trade_date} 的席位与最新画像完全对不上"
    assert unknown, "应当存在没有画像的席位（46% 覆盖率），用例数据不真实"

    for seat in matched:
        profile = profiles[seat["seat_code"]]
        assert seat["grade"] == profile["grade"]
        assert seat["tags"] == profile["tags"]
    assert any(seat["grade"] for seat in matched), "有画像席位的 grade 全是 null"
    assert any(seat["tags"] for seat in matched), "有画像席位的 tags 全是空"

    for seat in unknown:
        assert seat["grade"] is None
        assert seat["tags"] == []

    # 买一/卖一也是席位，同样带画像字段
    for stock in stocks:
        for key in ("top_buy", "top_sell"):
            top = stock.get(key)
            if not top:
                continue
            assert "grade" in top and "tags" in top


@env_data
@session_loop
async def test_lhb_detail_queries_seat_stats_once(api_client) -> None:
    trade_date = await _latest_lhb_date()
    if trade_date is None:
        pytest.skip("真库没有龙虎榜数据（需先回补历史，见 docs/data-bootstrap.md）")

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        if "lhb_seat_stats" in statement:
            statements.append(statement)

    sync_engine = get_engine().sync_engine
    event.listen(sync_engine, "before_cursor_execute", _record)
    try:
        resp = await api_client.get(
            "/api/v1/market/lhb/detail", params={"trade_date": trade_date.isoformat()}
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record)

    assert resp.status_code == 200
    # 单日约 938 个席位，chunk_size=1000 → 一条；逐席位查会变成几百条。
    assert len(statements) == 1, f"统计表查询 {len(statements)} 次，期望 1 次"
    assert "grade" in statements[0]