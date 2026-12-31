"""选股查询用例：执行计划、分页、空结果分类、explain、字段目录（S3）。"""
from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient

from app.analysis.application.screen_query import (
    ScreenMarketPort,
    ScreenQuery,
    ScreenUniverse,
    SectorScope,
    fields_catalog,
)
from app.shared.kernel.errors import InvalidArgument

DAY = date(2026, 12, 8)
PREV_DAY = date(2026, 12, 5)


def _row(
    code: str,
    *,
    name: str = "示例股份",
    board: str = "main",
    is_st: bool = False,
    close: float | None = 10.0,
    change_pct_1d: float | None = 0.01,
    volume_ratio: float | None = 2.0,
    list_days: int | None = 3000,
    concept: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "board": board,
        "is_st": is_st,
        "close": close,
        "change_pct_1d": change_pct_1d,
        "volume_ratio": volume_ratio,
        "list_days": list_days,
        "concept": concept if concept is not None else [],
        "industry": "银行",
        "turnover_rate": 0.02,
        "pe_ttm": 8.5,
        "float_cap": 1.0e11,
        **extra,
    }


class FakeMarket(ScreenMarketPort):
    """可编程的读适配器：显式给出日期解析与可用性，不碰数据库。"""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        resolved: date | None = DAY,
        availability: dict[str, bool] | None = None,
        sector_fallback: bool = False,
        lhb_gap_windows: frozenset[int] = frozenset(),
    ) -> None:
        self.rows = rows
        self.resolved = resolved
        self.sector_fallback = sector_fallback
        self.lhb_gap_windows = lhb_gap_windows
        self.availability = availability or {
            "kline_daily": True,
            "stock_flow": True,
            "fact_valuation": True,
            "zt_pool": True,
            "securities": True,
            "sector_member": True,
            "sector_flow_daily": True,
            "sector_daily": True,
        }
        self.loaded: list[tuple[date, bool]] = []
        self.sectors: list[SectorScope | None] = []
        self.box_days_caps: list[dict[str, float] | None] = []

    async def resolve_trade_date(self, requested: date | None) -> date | None:
        return self.resolved

    async def load(
        self,
        trade_date: date,
        *,
        is_exact_date: bool,
        sector: SectorScope | None = None,
        box_days_caps: dict[str, float] | None = None,
    ) -> ScreenUniverse | None:
        self.loaded.append((trade_date, is_exact_date))
        self.sectors.append(sector)
        self.box_days_caps.append(box_days_caps)
        if self.resolved is None:
            return None
        return ScreenUniverse(
            trade_date=trade_date,
            is_exact_date=is_exact_date,
            rows=list(self.rows),
            availability=dict(self.availability),
            data_version="abc123",
            sector_membership_fallback=self.sector_fallback,
            lhb_gap_windows=self.lhb_gap_windows,
        )


async def _execute(market: ScreenMarketPort, payload: dict[str, Any]) -> dict[str, Any]:
    result = await ScreenQuery(market).execute(payload)
    return result.to_dict()["fact"]


async def _explain(market: ScreenMarketPort, payload: dict[str, Any]) -> dict[str, Any]:
    result = await ScreenQuery(market).explain(payload)
    return result.to_dict()["fact"]


# ---------------------------------------------------------------------------
# 查询与空值
# ---------------------------------------------------------------------------


async def test_query_filters_and_reports_missing() -> None:
    market = FakeMarket(
        [
            _row("600001", volume_ratio=2.5),
            _row("600002", volume_ratio=None),  # 当日估值没采到：不能当 0
            _row("600003", volume_ratio=1.2),
        ]
    )
    fact = await _execute(market, {"where": {"field": "volume_ratio", "op": ">=", "value": 2}})
    assert fact["trade_date"] == DAY.isoformat()
    assert fact["universe_count"] == 3
    assert fact["matched_count"] == 1
    assert [item["code"] for item in fact["items"]] == ["600001"]
    assert fact["items"][0]["missing"] == []
    assert fact["empty_reason"] is None


async def test_null_condition_is_not_a_match_and_listed_in_missing() -> None:
    market = FakeMarket([_row("600002", volume_ratio=None, is_st=False)])
    # is_st 命中、volume_ratio 为 null → 三值 AND = 未知 → 不命中
    fact = await _execute(
        market,
        {
            "where": {
                "and": [
                    {"field": "is_st", "op": "=", "value": False},
                    {"field": "volume_ratio", "op": ">", "value": 0},
                ]
            }
        },
    )
    assert fact["matched_count"] == 0
    assert fact["empty_reason"] == "filter.too_strict"


async def test_missing_fields_are_listed_on_matched_items() -> None:
    market = FakeMarket([_row("600002", volume_ratio=None, is_st=False)])
    fact = await _execute(
        market,
        {
            "where": {
                "or": [
                    {"field": "is_st", "op": "=", "value": False},
                    {"field": "volume_ratio", "op": ">", "value": 2},
                ]
            }
        },
    )
    assert fact["matched_count"] == 1
    assert fact["items"][0]["missing"] == ["volume_ratio.null"]


async def test_all_null_field_reports_data_not_ready() -> None:
    market = FakeMarket([_row("600001", volume_ratio=None)])
    fact = await _execute(market, {"where": {"field": "volume_ratio", "op": ">", "value": 0}})
    assert fact["empty_reason"] == "data.not_ready"


async def test_lhb_window_fields_report_not_collected_gap() -> None:
    """窗口含未采集日：字段 null，并显式标记 lhb.not_collected。"""
    market = FakeMarket(
        [
            _row(
                "600001",
                lhb_net_amt_5d=120_000_000.0,
                lhb_net_amt_20d=None,
                lhb_on_board_days_5=2,
            )
        ],
        availability={
            "securities": True,
            "kline_daily": True,
            "lhb_record": True,
            "lhb_stock_stat": True,
            "lhb_seat": True,
        },
        lhb_gap_windows=frozenset({20}),
    )
    fact = await _execute(
        market,
        {
            "include": [
                "lhb_net_amt_5d",
                "lhb_net_amt_20d",
                "lhb_on_board_days_5",
            ]
        },
    )
    item = fact["items"][0]
    assert item["indicators"]["lhb_net_amt_5d"]["value"] == pytest.approx(120_000_000.0)
    assert item["indicators"]["lhb_on_board_days_5"]["value"] == 2
    assert item["lhb_net_amt_20d"] is None
    assert "lhb.not_collected" in item["missing"]
    # 不是缺口窗口的 null 不误标。
    assert item["lhb_net_amt_5d"] == pytest.approx(120_000_000.0)


async def test_lhb_field_requires_source_table() -> None:
    market = FakeMarket(
        [_row("600001", lhb_net_amt_5d=1.0)],
        availability={
            "securities": True,
            "kline_daily": True,
            "stock_flow": True,
            "fact_valuation": True,
            "zt_pool": True,
            "sector_member": True,
            "lhb_record": False,
        },
    )
    with pytest.raises(InvalidArgument) as caught:
        await _execute(
            market,
            {
                "where": {"field": "lhb_net_amt_5d", "op": ">", "value": 0},
                "include": ["lhb_net_amt_5d"],
            },
        )
    assert caught.value.code == "screen.field_unavailable"


async def test_near_miss_rows_do_not_count_as_matches() -> None:
    market = FakeMarket([_row("600001", volume_ratio=2.5), _row("600002", volume_ratio=1.0)])
    fact = await _execute(market, {"where": {"field": "volume_ratio", "op": ">=", "value": 2}})
    assert fact["matched_count"] == 1


# ---------------------------------------------------------------------------
# 排序、分页、分组
# ---------------------------------------------------------------------------


async def test_sort_is_stable_and_nulls_last() -> None:
    market = FakeMarket(
        [
            _row("600003", volume_ratio=2.0),
            _row("600001", volume_ratio=2.0),
            _row("600002", volume_ratio=None),
            _row("600004", volume_ratio=9.0),
        ]
    )
    fact = await _execute(
        market, {"order_by": [{"field": "volume_ratio", "dir": "desc"}], "limit": 50}
    )
    assert [item["code"] for item in fact["items"]] == ["600004", "600001", "600003", "600002"]


async def test_pagination_metadata() -> None:
    market = FakeMarket([ _row("600001"), _row("600002"), _row("600003") ])
    fact = await _execute(market, {"limit": 1, "offset": 1})
    assert fact["pagination"] == {
        "page": 2,
        "page_size": 1,
        "total": 3,
        "total_pages": 3,
    }
    assert len(fact["items"]) == 1


async def test_group_by_buckets() -> None:
    market = FakeMarket(
        [
            _row("600001", board="main"),
            _row("600002", board="main"),
            _row("300001", board="gem"),
        ]
    )
    fact = await _execute(market, {"group_by": ["board"]})
    assert fact["groups"][0]["field"] == "board"
    buckets = {b["value"]: b["count"] for b in fact["groups"][0]["buckets"]}
    assert buckets == {"main": 2, "gem": 1}


# ---------------------------------------------------------------------------
# 空结果分类与不可用字段
# ---------------------------------------------------------------------------


async def test_empty_universe_reason() -> None:
    fact = await _execute(FakeMarket([]), {})
    assert fact["matched_count"] == 0
    assert fact["empty_reason"] == "universe.empty"


async def test_filter_too_strict_reason() -> None:
    market = FakeMarket([_row("600001", change_pct_1d=0.01)])
    fact = await _execute(
        market, {"where": {"field": "change_pct_1d", "op": ">", "value": 0.09}}
    )
    assert fact["empty_reason"] == "filter.too_strict"


async def test_unavailable_field_raises_field_unavailable() -> None:
    market = FakeMarket([_row("600001")], availability={"kline_daily": True, "fact_valuation": False})
    with pytest.raises(InvalidArgument) as excinfo:
        await _execute(market, {"where": {"field": "volume_ratio", "op": ">", "value": 1}})
    assert excinfo.value.code == "screen.field_unavailable"


async def test_no_trade_date_raises_not_trading() -> None:
    market = FakeMarket([], resolved=None)
    with pytest.raises(InvalidArgument) as excinfo:
        await _execute(market, {})
    assert excinfo.value.code == "screen.trade_date.not_trading"


async def test_requested_non_trading_day_marks_not_exact() -> None:
    market = FakeMarket([_row("600001")])
    fact = await _execute(market, {"trade_date": PREV_DAY.isoformat()})
    assert fact["is_exact_date"] is False
    assert market.loaded[-1] == (DAY, False)


# ---------------------------------------------------------------------------
# explain
# ---------------------------------------------------------------------------


async def test_explain_counts_and_near_miss() -> None:
    market = FakeMarket(
        [
            _row("600001", volume_ratio=2.5, change_pct_1d=0.02),
            _row("600002", volume_ratio=3.0, change_pct_1d=0.09),  # 只差涨幅这一条
            _row("600003", volume_ratio=1.0, change_pct_1d=0.01),  # 差两条
        ]
    )
    fact = await _explain(
        market,
        {
            "where": {
                "and": [
                    {"field": "volume_ratio", "op": ">=", "value": 2},
                    {"field": "change_pct_1d", "op": "<", "value": 0.05},
                ]
            }
        },
    )
    assert fact["matched_count"] == 1
    assert [row["passed"] for row in fact["per_condition"]] == [2, 2]
    near_miss = {row["code"]: row for row in fact["near_miss"]}
    assert sorted(near_miss) == ["600002", "600003"]
    assert near_miss["600002"]["failed_condition"] == 1  # 只差涨幅
    assert near_miss["600003"]["failed_condition"] == 0  # 只差量比
    assert fact["suggested_relaxations"]


# ---------------------------------------------------------------------------
# 字段对字段比较（expr）与箱体振幅上限（amp_cap）
# ---------------------------------------------------------------------------


async def test_field_against_field_filters_and_reports_operands() -> None:
    market = FakeMarket(
        [
            _row("600001", close=10.5, ma5=10.0, volume=600.0, vol_ma5=1000.0),
            _row("600002", close=9.9, ma5=10.0, volume=700.0, vol_ma5=1000.0),
            _row("600003", close=10.0, ma5=None, volume=500.0, vol_ma5=1000.0),
        ]
    )
    fact = await _execute(
        market,
        {
            "where": {
                "and": [
                    {"field": "close", "op": ">=", "expr": "ma5"},
                    {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6},
                ]
            }
        },
    )
    assert [item["code"] for item in fact["items"]] == ["600001"]
    matched = fact["items"][0]["matched"]
    assert [(row["expected"], row["actual"]) for row in matched] == [(10.0, 10.5), (600.0, 600.0)]

    # 右值缺失：不命中但进 missing（不是静默当 False）
    explained = await _explain(
        market,
        {
            "where": {
                "and": [
                    {"field": "close", "op": ">=", "expr": "ma5"},
                    {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6},
                ]
            }
        },
    )
    assert explained["universe_count"] == 3
    # 600003 的 ma5 是 null：不计通过，也不进 near_miss（有缺失的条件不算「只差一条」）
    assert [row["passed"] for row in explained["per_condition"]] == [1, 2]
    assert explained["near_miss"] == []


async def test_box_days_amp_cap_is_forwarded_to_loader() -> None:
    market = FakeMarket([_row("600001", **{"box_days_20#amp_cap=0.12": 4})])
    fact = await _execute(
        market,
        {"where": {"field": "box_days_20", "op": ">=", "value": 3, "amp_cap": 0.12}},
    )
    assert market.box_days_caps == [{"box_days_20": 0.12}]
    assert [item["code"] for item in fact["items"]] == ["600001"]
    # 默认口径不传 cap：仍用物化值
    market = FakeMarket([_row("600001", box_days_20=2)])
    await _execute(market, {"where": {"field": "box_days_20", "op": ">=", "value": 3}})
    assert market.box_days_caps == [None]


# ---------------------------------------------------------------------------
# 字段目录
# ---------------------------------------------------------------------------


def test_fields_catalog_exposes_all_categories() -> None:
    fact = fields_catalog(category=None, phase=None).to_dict()["fact"]
    assert fact["count"] == 46
    assert {field["category"] for field in fact["fields"]} == {
        "quote",
        "fund",
        "valuation",
        "sector",
        "profile",
    }
    assert fact["value_notes"]["ratio"].startswith("小数")


def test_fields_catalog_filters_by_category() -> None:
    fact = fields_catalog(category="valuation", phase="P0").to_dict()["fact"]
    names = {field["name"] for field in fact["fields"]}
    assert names == {"pe_ttm", "pb", "total_cap", "float_cap", "float_share"}
    assert all(field["category"] == "valuation" for field in fact["fields"])


def test_fields_catalog_exposes_planned_p2_unavailable() -> None:
    fact = fields_catalog(category=None, phase="P2").to_dict()["fact"]
    assert fact["phase"] == "P2"
    assert fact["available"] is False
    assert fact["count"] == 29
    names = {field["name"] for field in fact["fields"]}
    assert {"macd_dif", "chip_profit_ratio", "north_net", "lhb_seat_alias", "delist_date"} <= names
    assert all(field["available"] is False for field in fact["fields"])
    assert all(field["queryable"] is False and field["sortable"] is False for field in fact["fields"])
    assert all(field["unavailable_reason"] for field in fact["fields"])


def test_fields_catalog_p0_reports_available() -> None:
    fact = fields_catalog(category=None, phase="P0").to_dict()["fact"]
    assert fact["available"] is True
    assert all(field["available"] is True for field in fact["fields"])


def test_fields_catalog_rejects_unknown_category() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        fields_catalog(category="industry", phase=None)
    assert excinfo.value.code == "screen.invalid_field"


# ---------------------------------------------------------------------------
# REST 契约（不依赖行情数据：校验与目录都在读库之前）
# ---------------------------------------------------------------------------


async def test_rest_fields_endpoint(api_client: AsyncClient) -> None:
    response = await api_client.get("/api/v1/analysis/screen/fields", params={"category": "quote"})
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["fact"]["count"] == 14
    assert body["data"]["gap"] is None and body["data"]["evidence"]


async def test_rest_query_validates_before_touching_db(api_client: AsyncClient) -> None:
    response = await api_client.post(
        "/api/v1/analysis/screen/query",
        json={"where": {"field": "not_a_field", "op": ">", "value": 1}},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["data"]["code"] == "screen.invalid_field"
    assert body["data"]["detail"]["expected"]


# ---------------------------------------------------------------------------
# 板块聚合（S9）：查询级参数、锁定板块、动态标记、缺数据不补 0
# ---------------------------------------------------------------------------


async def test_sector_scope_is_parsed_and_forwarded_to_loader() -> None:
    market = FakeMarket([_row("600001", sector_change_pct=0.02)])
    await _execute(
        market,
        {
            "sector_kind": "industry",
            "sector_name": "银行",
            "where": {"field": "sector_change_pct", "op": ">=", "value": 0.01},
        },
    )
    assert market.sectors[-1] == SectorScope(kind="industry", name="银行")


async def test_sector_fields_do_not_load_sector_data_when_unused() -> None:
    market = FakeMarket([_row("600001")])
    await _execute(market, {"where": {"field": "is_st", "op": "=", "value": False}})
    assert market.sectors[-1] is None


async def test_sector_kind_must_be_concept_or_industry() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        await _execute(FakeMarket([_row("600001")]), {"sector_kind": "theme"})
    assert excinfo.value.code == "screen.type_mismatch"


async def test_sector_fields_render_picked_board_and_dynamic_flag() -> None:
    market = FakeMarket(
        [
            _row(
                "600001",
                sector_change_pct=0.014,
                sector_zt_count=3,
                sector_main_net=1.2e8,
                sector_crowd=1.4,
                sector_rank=5,
                _sector_kind="concept",
                _sector_name="昨日涨停",
                _sector_dynamic=True,
            )
        ]
    )
    fact = await _execute(
        market,
        {
            "include": [
                "sector_change_pct",
                "sector_zt_count",
                "sector_main_net",
                "sector_crowd",
                "sector_rank",
            ]
        },
    )
    item = fact["items"][0]
    assert item["sector_change_pct"] == pytest.approx(0.014)
    assert item["sector_rank"] == 5
    meta = item["indicators"]["sector_change_pct"]
    assert meta["value"] == pytest.approx(0.014)
    assert meta["window"] is None
    assert meta["as_of"].startswith(DAY.isoformat())
    assert meta["sector_kind"] == "concept"
    assert meta["sector_name"] == "昨日涨停"
    assert meta["dynamic"] is True


async def test_null_sector_value_is_missing_not_zero() -> None:
    market = FakeMarket([_row("600001", sector_change_pct=None)])
    fact = await _execute(
        market,
        {
            "where": {"field": "sector_change_pct", "op": ">=", "value": 0},
            "include": ["sector_change_pct"],
        },
    )
    assert fact["matched_count"] == 0
    assert fact["items"] == []
    assert fact["empty_reason"] == "data.not_ready"


async def test_sector_fallback_marks_membership_as_of_today() -> None:
    market = FakeMarket([_row("600001", sector_change_pct=0.02)], sector_fallback=True)
    fact = await _execute(
        market,
        {
            "include": ["sector_change_pct"],
            "where": {"field": "sector_change_pct", "op": ">=", "value": 0.01},
        },
    )
    assert "sector.membership_as_of_today" in fact["items"][0]["missing"]


async def test_fallback_marker_not_added_without_sector_fields() -> None:
    market = FakeMarket([_row("600001")], sector_fallback=True)
    fact = await _execute(market, {"where": {"field": "is_st", "op": "=", "value": False}})
    assert fact["items"][0]["missing"] == []
