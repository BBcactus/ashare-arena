"""选股条件 `limit_up_seal_60d`：与买入前复核共用同一评估口径。

钉住：
1. 过滤发生在全局排序/分页之前（不能先截前 N 再筛）；
2. `unknown` 不写 0、不被 `= hit` / `= complete_no_hit` 命中，证据挂在 `items[].limit_up_history`；
3. 一次查询只批量读一次事实，与逐票调用 `EvaluateLimitUpHistory` 结果一致；
4. 未注入历史涨停端口时明确报 `screen.field_unavailable`，不静默当无命中。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryFacts,
    LimitUpHistoryRequest,
    trading_days_before,
)
from app.analysis.application.screen_query import ScreenQuery, fields_catalog
from app.analysis.domain.limit_up_history import DayFact
from app.analysis.domain.screen_fields import FIELD_BY_NAME
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ
from tests.test_screen_query import FakeMarket, _row

DAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 16, 0, tzinfo=CN_TZ)
WINDOW = trading_days_before(DAY, 60)
LISTED_OLD = date(2020, 1, 2)


class FakeHistoryPort:
    def __init__(
        self,
        *,
        sealed: dict[str, date | None] | None = None,
        missing: dict[str, date | None] | None = None,
        listed: dict[str, date | None] | None = None,
    ) -> None:
        self.sealed = sealed or {}
        self.missing = missing or {}
        self.listed = listed or {}
        self.calls: list[tuple[tuple[str, ...], tuple[date, ...]]] = []

    async def load(self, codes, dates) -> LimitUpHistoryFacts:
        code_list = tuple(codes)
        date_list = tuple(dates)
        self.calls.append((code_list, date_list))
        facts: dict[str, dict[date, DayFact]] = {}
        listed_dates: dict[str, date | None] = {}
        for code in code_list:
            listed_dates[code] = self.listed.get(code, LISTED_OLD)
            by_day: dict[date, DayFact] = {}
            for day in date_list:
                if self.missing.get(code) == day:
                    by_day[day] = DayFact(day, missing=True, gap="测试缺日")
                else:
                    by_day[day] = DayFact(day, has_bar=True, sealed=self.sealed.get(code) == day)
            facts[code] = by_day
        return LimitUpHistoryFacts(facts=facts, listed_dates=listed_dates)


def _market(rows: list[dict[str, Any]], **kwargs: Any) -> FakeMarket:
    return FakeMarket(rows, resolved=DAY, **kwargs)


async def test_filter_runs_before_sort_and_pagination() -> None:
    hit_day = WINDOW[0]  # 第 60 个已结束交易日（窗口最左端）命中
    port = FakeHistoryPort(sealed={"600001": hit_day})
    rows = [
        _row("600001", amount=1000.0),
        _row("600002", amount=2000.0),
        _row("600003", amount=3000.0),
        _row("600004", amount=4000.0),
    ]
    # 600003 缺一天 → unknown；600004 上市不足 60 日 → unknown
    port.missing["600003"] = WINDOW[10]
    port.listed["600004"] = WINDOW[-5]
    market = _market(rows)
    result = await ScreenQuery(
        market, limit_up_history=port, now=lambda: NOW
    ).execute(
        {
            "where": {"field": "limit_up_seal_60d", "op": "=", "value": "complete_no_hit"},
            "order_by": [{"field": "amount", "dir": "asc"}],
            "limit": 1,
        }
    )
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == ["600002"]
    assert fact["matched_count"] == 1
    # 批量：只调一次端口，代码是整个 universe，不是分页后的 1 只
    assert len(port.calls) == 1
    codes, dates = port.calls[0]
    assert codes == ("600001", "600002", "600003", "600004")
    assert dates == WINDOW
    assert fact["limit_up_history"]["field"] == "limit_up_seal_60d"
    assert fact["limit_up_history"]["window"]["days"] == 60


async def test_hit_condition_returns_evidence_and_excludes_unknown() -> None:
    hit_day = WINDOW[7]
    port = FakeHistoryPort(
        sealed={"600001": hit_day},
        missing={"600003": WINDOW[3]},
        listed={"600004": WINDOW[-1]},
    )
    rows = [_row("600001"), _row("600002"), _row("600003"), _row("600004")]
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW
    ).execute(
        {
            "where": {"field": "limit_up_seal_60d", "op": "=", "value": "hit"},
            "include": ["limit_up_seal_60d"],
        }
    )
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == ["600001"]
    evidence = fact["items"][0]["limit_up_history"]
    assert evidence["status"] == "hit"
    assert evidence["hit_dates"] == [hit_day.isoformat()]
    assert evidence["window_start"] == WINDOW[0].isoformat()
    assert evidence["window_end"] == WINDOW[-1].isoformat()
    assert evidence["as_of"] == DAY.isoformat()  # 扫描日 T；窗口只到 T-1
    assert evidence["source"] == "zt_pool"


async def test_unknown_is_not_treated_as_no_hit() -> None:
    port = FakeHistoryPort(
        missing={"600003": WINDOW[3]},
        listed={"600004": WINDOW[-1]},
    )
    rows = [_row("600002"), _row("600003"), _row("600004")]
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW
    ).execute(
        {
            "where": {
                "or": [
                    {"field": "limit_up_seal_60d", "op": "=", "value": "hit"},
                    {"field": "limit_up_seal_60d", "op": "=", "value": "complete_no_hit"},
                ]
            },
            "include": ["limit_up_seal_60d"],
            "limit": 10,
        }
    )
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == ["600002"]
    # 直接查 unknown 才看得到缺资料的两只，且 missing 标明原因而不是补 0
    unknown = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW
    ).execute(
        {
            "where": {"field": "limit_up_seal_60d", "op": "=", "value": "unknown"},
            "include": ["limit_up_seal_60d"],
            "limit": 10,
        }
    )
    unknown_fact = unknown.to_dict()["fact"]
    assert sorted(item["code"] for item in unknown_fact["items"]) == ["600003", "600004"]
    for item in unknown_fact["items"]:
        assert "limit_up_seal_60d.unknown" in item["missing"]
        assert item["limit_up_history"]["status"] == "unknown"
        assert item["limit_up_history"]["gap"]


async def test_screen_matches_single_stock_evaluator() -> None:
    hit_day = WINDOW[0]
    port = FakeHistoryPort(
        sealed={"600001": hit_day},
        missing={"600003": WINDOW[5]},
        listed={"600004": WINDOW[-2]},
    )
    rows = [_row("600001"), _row("600002"), _row("600003"), _row("600004")]
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW
    ).execute({"include": ["limit_up_seal_60d"]})
    fact = result.to_dict()["fact"]
    by_code = {item["code"]: item["limit_up_history"] for item in fact["items"]}
    for code in ("600001", "600002", "600003", "600004"):
        single = await EvaluateLimitUpHistory(port, now=lambda: NOW).execute(
            LimitUpHistoryRequest(codes=(code,), as_of=DAY, window_days=60)
        )
        item = single.fact["items"][0]
        assert by_code[code]["status"] == item["status"], code
        assert by_code[code]["hit_dates"] == item["hit_dates"], code
        assert by_code[code]["gap"] == item["gap"], code
        assert by_code[code]["unknown_days"] == item["unknown_days"], code


async def test_explain_uses_same_window_and_reports_meta() -> None:
    port = FakeHistoryPort(sealed={"600001": WINDOW[1]})
    rows = [_row("600001"), _row("600002")]
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW
    ).explain(
        {"where": {"field": "limit_up_seal_60d", "op": "=", "value": "complete_no_hit"}}
    )
    fact = result.to_dict()["fact"]
    assert fact["limit_up_history"]["window"]["days"] == 60
    assert fact["limit_up_history"]["counts"]["hit"] == 1
    assert fact["limit_up_history"]["counts"]["complete_no_hit"] == 1


async def test_missing_port_is_explicit_field_unavailable() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        await ScreenQuery(_market([_row("600001")])).execute(
            {"where": {"field": "limit_up_seal_60d", "op": "=", "value": "hit"}}
        )
    assert excinfo.value.code == "screen.field_unavailable"


async def test_field_catalog_exposes_p1_limit_up_field() -> None:
    catalog = fields_catalog(category=None, phase="P1")
    names = {item["name"] for item in catalog.fact["fields"]}
    assert "limit_up_seal_60d" in names
    spec = FIELD_BY_NAME["limit_up_seal_60d"]
    assert spec.enum == ("hit", "complete_no_hit", "unknown")
    assert spec.window == 60
    # 默认 P0 目录不混入 P1 字段
    p0 = {item["name"] for item in fields_catalog(category=None, phase=None).fact["fields"]}
    assert "limit_up_seal_60d" not in p0
