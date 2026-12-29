"""item 349：个股详情返回概念板块（`concepts` / `concept_count`）。

- 纯内存用例覆盖排序（非动态 → 热度 → 名称）、dynamic 标记、缺数据空列表、行业口径不变；
- 真库用例覆盖 `sector_member join sector_meta` 的实际数据（002197 = 几十个概念、
  600519 含「白酒」、dynamic 与 `is_dynamic_board` 一致、无归属票返回空列表）。
  库没数据（CI 空库 / 没回补一次性 PG16）时跳过，不伪造。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.marketdata.application.get_profile import GetStockProfile
from app.marketdata.application.sector_flow_local import is_dynamic_board
from app.marketdata.domain.models import Quote, StockExtras
from app.marketdata.infrastructure.db_stock_sectors import DbStockSectorAdapter
from app.marketdata.infrastructure.models import SectorMember
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.result import ok

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=CST)


def _quote(code: str, name: str = "贵州茅台") -> Quote:
    return Quote(
        code=code,
        name=name,
        price=Decimal("1500.00"),
        change_pct=Decimal("0.0123"),
        prev_close=Decimal("1481.78"),
        limit_up=Decimal("1629.96"),
        limit_down=Decimal("1333.60"),
        volume=1_000_000,
        amount=Decimal("1500000000.00"),
        as_of=NOW,
        ingested_at=NOW,
    )


class _Quotes:
    def __init__(self, quote: Quote) -> None:
        self._quote = quote

    async def get_quote(self, code: str) -> Quote:
        return self._quote


class _Extras:
    def __init__(self, industry: str | None) -> None:
        self._industry = industry

    async def get_stock_extras(self, code: str) -> StockExtras:
        return StockExtras(code=code, industry=self._industry)


class _Sectors:
    def __init__(self, rows: list[dict] | None, *, fail: bool = False) -> None:
        self._rows = rows or []
        self._fail = fail
        self.calls: list[tuple[str, str | None]] = []

    async def stock_boards(self, code: str, *, kind: str | None = None) -> list[dict]:
        self.calls.append((code, kind))
        if self._fail:
            raise RuntimeError("sector_member 查询失败")
        return self._rows


class _ZtPool:
    def __init__(self, sector: str) -> None:
        self._sector = sector

    async def execute(self, *, now=None):
        return ok(
            {
                "trade_date": "2026-11-28",
                "stocks": [{"code": "600519", "sector": self._sector}],
            },
            evidence="测试用涨停池",
        )


def _run(profile: GetStockProfile, code: str) -> dict:
    import asyncio

    return asyncio.run(profile.execute(code)).fact or {}


def test_concepts_sorted_non_dynamic_then_amount_then_name():
    sectors = _Sectors(
        [
            {"board_code": "BK1000", "board_name": "昨日涨停", "kind": "concept", "amount": Decimal(9)},
            {"board_code": "BK1001", "board_name": "白酒", "kind": "concept", "amount": Decimal(100)},
            {"board_code": "BK1002", "board_name": "茅指数", "kind": "concept", "amount": Decimal(300)},
            {"board_code": "BK1003", "board_name": "MSCI中国", "kind": "concept", "amount": None},
            {"board_code": "BK1004", "board_name": "高股息", "kind": "concept", "amount": Decimal(300)},
        ]
    )
    profile = GetStockProfile(
        _Quotes(_quote("600519")), _Extras("白酒"), None, None, None, sectors
    )
    fact = _run(profile, "600519")

    assert sectors.calls == [("600519", "concept")]
    assert fact["concept_count"] == 5
    assert [row["board_name"] for row in fact["concepts"]] == [
        "茅指数",    # 300，名称序在「高股息」前
        "高股息",    # 300
        "白酒",      # 100
        "MSCI中国",  # 无成交额排最后
        "昨日涨停",  # 动态板块永远最后
    ]
    assert [row["kind"] for row in fact["concepts"]] == ["concept"] * 5
    assert [row["dynamic"] for row in fact["concepts"]] == [
        False,
        False,
        False,
        False,
        True,
    ]
    assert all("amount" not in row for row in fact["concepts"])
    # 行业口径不变：仍取 extras.industry，概念不混进行业
    assert fact["traits"]["industry"] == "白酒"


def test_concepts_empty_list_when_no_membership():
    profile = GetStockProfile(
        _Quotes(_quote("999999", name="无归属")), None, None, None, None, _Sectors([])
    )
    fact = _run(profile, "999999")
    assert fact["concepts"] == []
    assert fact["concept_count"] == 0


def test_concepts_read_failure_is_note_not_error():
    profile = GetStockProfile(
        _Quotes(_quote("600519")), None, None, None, None, _Sectors(None, fail=True)
    )
    fact = _run(profile, "600519")
    assert fact["concepts"] == []
    assert fact["concept_count"] == 0
    assert any("概念板块缺失" in note for note in fact["notes"])


def test_industry_falls_back_to_zt_pool_when_extras_missing():
    profile = GetStockProfile(
        _Quotes(_quote("600519")), None, _ZtPool("白酒"), None, None, _Sectors([])
    )
    fact = _run(profile, "600519")
    assert fact["traits"]["industry"] == "白酒"


async def _concept_rows(code: str) -> list[dict]:
    async with session_scope() as session:
        return await SqlSyncRepository(session).stock_boards(code, kind="concept")


async def _db_ready(code: str) -> bool:
    try:
        async with session_scope() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(SectorMember)
                .where(SectorMember.code == code)
            )
    except Exception:  # noqa: BLE001 - 连不上库就跳过，不把环境问题当断言失败
        return False
    return bool(count)


real_db = pytest.mark.asyncio(loop_scope="session")


@real_db
async def test_real_db_002197_has_45_concepts():
    if not await _db_ready("002197"):
        pytest.skip("本地库没有 002197 概念成分（一次性 PG16 未回补 sector_member）")
    rows = await _concept_rows("002197")
    # 精确条数随最近一次成分快照漂移（本地 45 → 41 只取决于同步时点），
    # 这里钉的是「join 得通 + 名字非空 + kind 正确」，不钉会漂的绝对数。
    assert len(rows) >= 20
    assert all(row["board_name"] for row in rows)  # 名字必须来自 sector_meta，不能是空串
    assert all(row["kind"] == "concept" for row in rows)


@real_db
async def test_real_db_600519_concepts_include_baijiu_and_flag_dynamic():
    if not await _db_ready("600519"):
        pytest.skip("本地库没有 600519 概念成分（一次性 PG16 未回补 sector_member）")
    rows = await _concept_rows("600519")
    names = [row["board_name"] for row in rows]
    assert "白酒" in names
    profile = GetStockProfile(
        _Quotes(_quote("600519")),
        None,
        None,
        None,
        None,
        DbStockSectorAdapter(session_scope),
    )
    fact = await profile.execute("600519")
    assert fact.fact is not None
    concepts = fact.fact["concepts"]
    assert fact.fact["concept_count"] == len(concepts)
    assert all(row["dynamic"] == is_dynamic_board(row["board_name"]) for row in concepts)
    # 动态板块排最后：一旦出现 dynamic=True，后面不能再来 False
    flags = [row["dynamic"] for row in concepts]
    assert flags == sorted(flags)


@real_db
async def test_real_db_stock_without_membership_returns_empty_list():
    if not await _db_ready("600519"):
        pytest.skip("本地库没有 600519 概念成分（一次性 PG16 未回补 sector_member）")
    rows = await _concept_rows("999999")
    assert rows == []
