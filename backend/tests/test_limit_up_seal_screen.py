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


# ---------------------------------------------------------------- 账户必要条件与分批


from uuid import UUID

from app.analysis.application.screen_query import LimitUpConstraint

ACCOUNT_ID = UUID("00000000-0000-0000-0000-000000000011")
AGENT_ID = UUID("00000000-0000-0000-0000-000000000022")


def _constraint(**overrides: Any) -> LimitUpConstraint:
    base: dict[str, Any] = {
        "rule_id": 7,
        "days": 60,
        "min_times": 1,
        "account_id": ACCOUNT_ID,
        "agent_id": AGENT_ID,
        "source": "owner",
        "note": "股性好才买",
    }
    base.update(overrides)
    return LimitUpConstraint(**base)


async def test_full_market_over_500_codes_batches_before_global_sort_and_pagination() -> None:
    """评审 P1：全市场 1001 只不能一次塞给评估器；按 500 分批后全局过滤、再排序分页。"""
    total = 1001
    rows = [_row(f"{i:06d}", amount=float(i)) for i in range(total)]
    hit_late = "000005"  # amount 最小，排序在前
    hit_early = "000900"  # amount 较大，仍应被全局筛选保留
    port = FakeHistoryPort(
        sealed={hit_late: WINDOW[5], hit_early: WINDOW[0]},
        missing={"000500": WINDOW[2]},
    )
    constraint = _constraint()
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW, constraints=[constraint]
    ).execute({"order_by": [{"field": "amount", "dir": "asc"}], "limit": 2})
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == [hit_late, hit_early]
    assert fact["matched_count"] == 2
    # 3 批（500+500+1），每批不超过 MAX_CODES，合计覆盖全市场，不是按分页/单票查
    assert len(port.calls) == 3
    assert all(len(codes) <= 500 for codes, _ in port.calls)
    flattened = tuple(code for codes, _ in port.calls for code in codes)
    assert flattened == tuple(sorted(f"{i:06d}" for i in range(total)))
    assert all(dates == WINDOW for _, dates in port.calls)
    meta = fact["account_constraints"]
    assert meta["applied"] == 1 and meta["excluded_count"] == total - 2
    summary = meta["constraints"][0]
    assert summary["rule_id"] == 7
    assert summary["window"]["start"] == WINDOW[0].isoformat()
    assert summary["window"]["end"] == WINDOW[-1].isoformat()
    assert summary["scanned"] == total and summary["batches"] == 3
    assert summary["hit"] == 2 and summary["complete_no_hit"] == total - 3
    assert summary["unknown"] == 1
    assert "account_context" not in fact  # 由路由层补账户上下文；领域层只给约束元信息
    # 同时选字段也不重复取数：同一 (days, min_times) 复用已取事实
    port2 = FakeHistoryPort(sealed={hit_late: WINDOW[5]})
    fresh_rows = [_row(f"{i:06d}", amount=float(i)) for i in range(total)]
    field_result = await ScreenQuery(
        _market(fresh_rows), limit_up_history=port2, now=lambda: NOW, constraints=[constraint]
    ).execute({"include": ["limit_up_seal_60d"], "limit": 1})
    assert len(port2.calls) == 3
    item = field_result.to_dict()["fact"]["items"][0]
    assert item["code"] == hit_late
    assert item["limit_up_seal_60d"] == "hit"
    assert item["account_constraints"][0]["passed"] is True
    assert item["account_constraints"][0]["rule_id"] == 7


async def test_constraints_distinguish_not_met_and_unverified_with_evidence() -> None:
    rows = [_row("600001"), _row("600002"), _row("600003"), _row("600004")]
    port = FakeHistoryPort(
        sealed={"600001": WINDOW[7]},
        missing={"600003": WINDOW[3]},
        listed={"600004": WINDOW[-1]},
    )
    query = {"include": ["limit_up_seal_60d"], "order_by": [{"field": "amount", "dir": "asc"}]}
    result = await ScreenQuery(
        _market(rows), limit_up_history=port, now=lambda: NOW, constraints=[_constraint()]
    ).execute(query)
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == ["600001"]
    assert fact["empty_reason"] is None
    evidence = fact["items"][0]["account_constraints"][0]
    assert evidence["passed"] is True and evidence["status"] == "hit"
    assert evidence["hit_dates"] == [WINDOW[7].isoformat()]
    assert evidence["window_start"] == WINDOW[0].isoformat()
    assert evidence["window_end"] == WINDOW[-1].isoformat()
    assert fact["account_constraints"]["excluded_count"] == 3

    explained = await ScreenQuery(
        _market([_row("600001"), _row("600002"), _row("600003"), _row("600004")]),
        limit_up_history=port,
        now=lambda: NOW,
        constraints=[_constraint()],
    ).explain(query)
    expl = explained.to_dict()["fact"]
    excluded = {item["code"]: item for item in expl["excluded_by_account_constraints"]}
    assert set(excluded) == {"600002", "600003", "600004"}
    assert excluded["600002"]["failure_reason"] == "not_met"
    assert excluded["600002"]["status"] == "complete_no_hit"
    assert excluded["600002"]["window_start"] == WINDOW[0].isoformat()
    assert excluded["600002"]["window_end"] == WINDOW[-1].isoformat()
    assert excluded["600003"]["failure_reason"] == "unverified"
    assert excluded["600003"]["status"] == "unknown" and excluded["600003"]["gap"]
    assert excluded["600004"]["failure_reason"] == "unverified"
    assert excluded["600004"]["days"] == 60 and excluded["600004"]["rule_id"] == 7
    account_cond = [c for c in expl["per_condition"] if c.get("kind") == "account_constraint"]
    assert len(account_cond) == 1
    assert account_cond[0]["field"] == "limit_up_seal_60d"
    assert account_cond[0]["passed"] == 1 and account_cond[0]["not_met"] == 1
    assert account_cond[0]["missing"] == 2
    assert set(expl["account_constraints"]) >= {"applied", "constraints", "excluded_count"}

    # 全部被必要条件排除时，空结果原因明确是 account_constraint.excluded
    no_hit_rows = [_row("600002"), _row("600003")]
    empty = await ScreenQuery(
        _market(no_hit_rows), limit_up_history=port, now=lambda: NOW, constraints=[_constraint()]
    ).execute({})
    empty_fact = empty.to_dict()["fact"]
    assert empty_fact["matched_count"] == 0
    assert empty_fact["empty_reason"] == "account_constraint.excluded"


async def test_multiple_constraints_and_min_times_threshold() -> None:
    rows = [_row("600001"), _row("600002"), _row("600003")]
    last20 = trading_days_before(DAY, 20)
    # 600001: 60 日内 2 次（其中 1 次在近 20 日）；600002: 60 日内 1 次（窗口最左）；600003: 无
    port = FakeHistoryPort(
        sealed={
            "600001": WINDOW[0],
            "600002": WINDOW[2],
        }
    )

    class TwoDayPort(FakeHistoryPort):
        async def load(self, codes, dates):
            facts = await super().load(codes, dates)
            for code, by_day in facts.facts.items():
                if code == "600001" and last20[0] in by_day:
                    by_day[last20[0]] = DayFact(last20[0], has_bar=True, sealed=True)
            return facts

    two = TwoDayPort(sealed={**port.sealed})
    loose = _constraint(rule_id=1, days=60, min_times=1)
    strict = _constraint(rule_id=2, days=20, min_times=1)
    result = await ScreenQuery(
        _market(rows), limit_up_history=two, now=lambda: NOW, constraints=[loose, strict]
    ).execute({})
    fact = result.to_dict()["fact"]
    # 600001 两条都过；600002 近 20 日无封板被 rule 2 排除；600003 两条都不符合
    assert [item["code"] for item in fact["items"]] == ["600001"]
    assert len(fact["items"][0]["account_constraints"]) == 2
    assert all(c["passed"] for c in fact["items"][0]["account_constraints"])
    assert fact["account_constraints"]["excluded_count"] == 2  # 600002 与 600003 两只被排除
    # 不同窗口分别取数各 1 批；同一窗口多规则共用
    assert len(two.calls) == 2
    assert len(two.calls[0][1]) == 60 and len(two.calls[1][1]) == 20

    # 相同 (days, min_times) 的两条规则只取一次事实
    port3 = FakeHistoryPort(sealed={"600001": WINDOW[5]})
    fresh_rows = [_row("600001"), _row("600002"), _row("600003")]
    dup = await ScreenQuery(
        _market(fresh_rows),
        limit_up_history=port3,
        now=lambda: NOW,
        constraints=[_constraint(rule_id=11), _constraint(rule_id=12)],
    ).execute({})
    assert len(port3.calls) == 1
    dup_fact = dup.to_dict()["fact"]
    assert [item["code"] for item in dup_fact["items"]] == ["600001"]
    assert {c["rule_id"] for c in dup_fact["items"][0]["account_constraints"]} == {11, 12}


async def test_invalid_constraint_rejected() -> None:
    for bad in (
        {"days": 0},
        {"days": 251},
        {"days": 1, "min_times": 2},
        {"days": 60, "min_times": 0},
        {"days": 60, "min_times": 21},
        {"days": 21, "min_times": 21},
    ):
        with pytest.raises(InvalidArgument) as excinfo:
            ScreenQuery(_market([_row("600001")]), constraints=[_constraint(**bad)])
        assert excinfo.value.code == "screen.invalid_constraint"
