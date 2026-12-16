"""选股查询用例：字段目录 → DSL → 横截面求值 → 排序分页 → 四段返回。

前端 REST 与 agent MCP 共用这一份用例（双访问层）：MCP 只把请求转给 REST，
两条链路最终都落到这里，字段口径、空值语义、排序规则不可能分叉。

分层：
- 本文件（application）负责执行计划与求值；
- `screen_repository` 负责按 `source` 批量读库；
- `screen_dsl` 负责校验与三值求值；`screen_fields` 是唯一字段目录。
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any, Protocol

from app.analysis.application.limit_up_history_query import (
    MAX_CODES,
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.analysis.domain.indicators import MATERIALIZED_TYPES
from app.analysis.domain.screen_dsl import (
    Condition,
    ParsedQuery,
    Values,
    evaluate,
    match_condition,
    parse,
    resolve_operands,
    sort_items,
)
from app.analysis.domain.screen_fields import (
    DEFAULT_DISPLAY,
    FIELD_BY_NAME,
    FIELD_SPECS,
    IDENTITY_FIELDS,
    LHB_FIELD_NAMES,
    LIMIT_UP_HISTORY_FIELD_NAME,
    LIMIT_UP_HISTORY_WINDOW_DAYS,
    WINDOW_FIELD_NAMES,
    FieldSpec,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import KLINE_READY, now_cn, snapshot_as_of

EVIDENCE = (
    "选股引擎 analysis/screen：kline_daily（不复权）+ stock_flow + fact_valuation + "
    "fact_indicator_daily（P1 指标物化，截面排名查询时算） + "
    "lhb_record/lhb_seat/lhb_seat_stats（P1 龙虎榜 N 日聚合，查询时算） + "
    "zt/zb/dt_pool + securities/dim_stock_status_history + sector_member/sector_member_snapshot/sector_meta + "
    "sector_flow_daily（板块涨幅/主力净额）+ sector_daily（占比水位）+ zt_pool；"
    "板块字段默认概念、多概念取涨幅最高者，历史日期用当日及之前最近的成分快照；"
    "空值不命中、排序空值恒最后"
)
NEAR_MISS_LIMIT = 20


@dataclass(frozen=True, slots=True)
class LimitUpConstraint:
    """账户级「近 N 个已结束交易日收盘涨停」必要条件（由交易域已启用规则解析传入）。

    `ScreenQuery` 只做纯判断：它不知道规则存哪、谁授权的；作用范围、owner 归属与
    撤销/解绑的判定在调用方（交易规则用例）完成，这里只按传入的约束过滤。
    """

    rule_id: int | None
    days: int
    min_times: int = 1
    account_id: str | None = None
    agent_id: str | None = None
    source: str | None = None
    note: str = ""

    def condition_text(self) -> str:
        return (
            f"近{self.days}个已结束交易日至少{self.min_times}次收盘涨停"
            "（账户买入必要条件）"
        )


@dataclass(frozen=True, slots=True)
class SectorScope:
    """板块聚合的查询级锁定口径（不是 where 条件）。

    `kind` 缺省 concept；`name` 非空时只在这些板块内选股。名字是否存在由读适配器
    查 `sector_meta` 判定，未命中回 `indicator.sector_ambiguous`。
    """

    kind: str = "concept"
    name: str | None = None


@dataclass
class ScreenUniverse:
    """一次横截面装载的结果（日期已解析、数据已对齐到同一 trade_date）。"""

    trade_date: date
    is_exact_date: bool
    rows: list[Values]
    availability: dict[str, bool]
    data_version: str
    #: 当日 `fact_indicator_daily` 是否已物化；P1 字段依赖它（未跑 → indicator.not_ready）。
    indicators_ready: bool = True
    #: 板块成分是否退回了「今天的名单」（当日及之前没有快照）；是则标
    #: `sector.membership_as_of_today`，提示历史查询可能含未来函数。
    sector_membership_fallback: bool = False
    #: 龙虎榜窗口内「全市场当天没有任何记录」的窗口长度集合（数据未采集）。
    #: 命中窗口的字段为 null 时，item.missing 追加 `lhb.not_collected`。
    lhb_gap_windows: frozenset[int] = frozenset()


class ScreenMarketPort(Protocol):
    """读适配端口：`screen_repository` 实现，测试可用假实现。"""

    async def resolve_trade_date(self, requested: date | None) -> date | None:
        """返回 <= requested 的最近有日线的交易日；无数据返回 None。"""

    async def load(
        self,
        trade_date: date,
        *,
        is_exact_date: bool,
        sector: SectorScope | None = None,
        box_days_caps: Mapping[str, float] | None = None,
    ) -> ScreenUniverse | None:
        """装齐当日横截面；当日无任何日线时返回 None。

        `box_days_caps`：字段名 → 自定义振幅上限。带这个参数时，读适配器要按
        更长的回看窗口装载日线并在行里写 `override_key(field, cap)` 的值；
        缺省（None）仍只读物化的默认口径。
        """


@dataclass(frozen=True, slots=True)
class _Leaf:
    condition: Condition
    result: bool | None


@dataclass
class _Run:
    parsed: ParsedQuery
    universe: ScreenUniverse
    matched: list[tuple[Values, list[_Leaf]]] = field(default_factory=list)
    leaf_results: dict[str, list[_Leaf]] = field(default_factory=dict)
    #: 用到 `limit_up_seal_60d` 时：本次批量评估的窗口与计数（事实证据，不含逐票正文）。
    limit_up_history_meta: dict[str, Any] | None = None
    #: 账户级必要条件（为空时选股行为与旧版完全一致）。
    constraints: tuple[LimitUpConstraint, ...] = ()
    #: 每条约束的评估摘要与排除诊断（排序分页前的过滤结果）。
    account_constraints_meta: dict[str, Any] | None = None
    constraint_excluded: list[dict[str, Any]] = field(default_factory=list)


class ScreenQuery:
    """结构化选股用例。构造注入读适配器，执行只做计算与投影。"""

    def __init__(
        self,
        market: ScreenMarketPort,
        *,
        limit_up_history: LimitUpHistoryPort | None = None,
        now: Any = None,
        constraints: Sequence[LimitUpConstraint] = (),
    ) -> None:
        self._market = market
        #: 近 60 日收盘涨停的只读事实端口；只有查询用到该字段或存在账户约束时才批量读。
        self._limit_up_history = limit_up_history
        self._now = now or now_cn
        self._constraints = tuple(constraints)
        for item in self._constraints:
            if (
                not (1 <= item.days <= 250)
                or not (1 <= item.min_times <= 20)
                or item.min_times > item.days
            ):
                raise InvalidArgument(
                    "账户条件参数非法：要求 1<=days<=250 且 1<=min_times<=20 且 min_times<=days",
                    code="screen.invalid_constraint",
                    detail={"rule_id": item.rule_id, "days": item.days, "min_times": item.min_times},
                )

    # -- 公共入口 -----------------------------------------------------------
    async def execute(self, payload: Any) -> ToolResult:
        parsed = parse(payload)
        run = await self._run(parsed)
        items = self._items(run)
        fact: dict[str, Any] = {
            "trade_date": run.universe.trade_date,
            "is_exact_date": run.universe.is_exact_date,
            "data_version": run.universe.data_version,
            "universe_count": len(run.universe.rows),
            "matched_count": len(run.matched),
            "items": items,
            "pagination": _pagination(parsed, len(run.matched)),
            "empty_reason": _empty_reason(run),
            "conditions": [condition.text for condition in parsed.conditions],
        }
        if run.limit_up_history_meta is not None:
            fact["limit_up_history"] = run.limit_up_history_meta
        if run.account_constraints_meta is not None:
            fact["account_constraints"] = run.account_constraints_meta
        if parsed.group_by:
            fact["groups"] = _groups(run)
        return ok(
            fact,
            evidence=EVIDENCE,
            as_of=snapshot_as_of(run.universe.trade_date, KLINE_READY),
        )

    async def explain(self, payload: Any) -> ToolResult:
        parsed = parse(payload)
        run = await self._run(parsed)
        per_condition = []
        for condition in parsed.conditions:
            leaves = [leaf for leaf in run.leaf_results.get(condition.field, []) if leaf.condition is condition]
            passed = sum(1 for leaf in leaves if leaf.result is True)
            absent = sum(1 for leaf in leaves if leaf.result is None)
            per_condition.append(
                {
                    "index": condition.index,
                    "text": condition.text,
                    "field": condition.field,
                    "passed": passed,
                    "missing": absent,
                }
            )
        for summary in (run.account_constraints_meta or {}).get("constraints") or []:
            per_condition.append(
                {
                    "index": None,
                    "kind": "account_constraint",
                    "rule_id": summary.get("rule_id"),
                    "text": summary.get("text"),
                    "field": LIMIT_UP_HISTORY_FIELD_NAME,
                    "passed": summary.get("hit", 0),
                    "missing": summary.get("unknown", 0),
                    "not_met": summary.get("complete_no_hit", 0),
                }
            )
        fact: dict[str, Any] = {
            "trade_date": run.universe.trade_date,
            "is_exact_date": run.universe.is_exact_date,
            "data_version": run.universe.data_version,
            "universe_count": len(run.universe.rows),
            "matched_count": len(run.matched),
            "empty_reason": _empty_reason(run),
            "conditions": [condition.text for condition in parsed.conditions],
            "per_condition": per_condition,
            "near_miss": _near_miss(run),
            "suggested_relaxations": _relaxations(per_condition, len(run.universe.rows)),
        }
        if run.limit_up_history_meta is not None:
            fact["limit_up_history"] = run.limit_up_history_meta
        if run.account_constraints_meta is not None:
            fact["account_constraints"] = run.account_constraints_meta
            fact["excluded_by_account_constraints"] = run.constraint_excluded[:NEAR_MISS_LIMIT]
        return ok(
            fact,
            evidence=EVIDENCE,
            as_of=snapshot_as_of(run.universe.trade_date, KLINE_READY),
        )

    # -- 内部 ---------------------------------------------------------------
    async def _run(self, parsed: ParsedQuery) -> _Run:
        resolved = await self._market.resolve_trade_date(parsed.trade_date)
        if resolved is None:
            raise _no_data(parsed.trade_date)
        universe = await self._market.load(
            resolved,
            is_exact_date=parsed.trade_date is None or parsed.trade_date == resolved,
            sector=_sector_scope(parsed),
            box_days_caps=_box_days_caps(parsed),
        )
        if universe is None:
            raise _no_data(resolved)
        _ensure_fields_available(parsed, universe)
        _ensure_indicators_ready(parsed, universe)
        run = _Run(parsed=parsed, universe=universe, constraints=self._constraints)
        field_needed = LIMIT_UP_HISTORY_FIELD_NAME in _query_fields(parsed)
        if field_needed or run.constraints:
            await self._fill_limit_up_history(parsed, universe, run, field_needed=field_needed)
        for row in universe.rows:
            leaves = [
                _Leaf(condition=condition, result=match_condition(condition, row))
                for condition in parsed.conditions
            ]
            for leaf in leaves:
                run.leaf_results.setdefault(leaf.condition.field, []).append(leaf)
            if evaluate(parsed.where, row) is not True:
                continue
            if run.constraints:
                failed = _constraint_failures(row, run.constraints)
                if failed:
                    for evidence in failed:
                        run.constraint_excluded.append(
                            {
                                "code": row.get("code"),
                                "name": row.get("name"),
                                **evidence,
                            }
                        )
                    continue
            run.matched.append((row, leaves))
        if run.account_constraints_meta is not None:
            run.account_constraints_meta["excluded_count"] = len(
                {str(item.get("code")) for item in run.constraint_excluded}
            )
        return run

    async def _fill_limit_up_history(
        self,
        parsed: ParsedQuery,
        universe: ScreenUniverse,
        run: _Run,
        *,
        field_needed: bool = True,
    ) -> None:
        """分批评估全 universe 的历史收盘涨停事实（每批 <= MAX_CODES，绝不逐票查库）。

        `limit_up_seal_60d` 字段与账户级必要条件共用 `EvaluateLimitUpHistory`（同一
        as_of / 交易日历窗口 / zt_pool 封板口径），因此筛选、解释与买入前复核逐票一致。
        未知不写 0：行值是 `unknown`，证据写进 items[].limit_up_history / account_constraints。
        分批只影响读取批次，不影响全市场匹配后再排序分页的结果。
        """
        if self._limit_up_history is None:
            raise InvalidArgument(
                f"字段 {LIMIT_UP_HISTORY_FIELD_NAME} 需要历史涨停事实端口（limit_up_history）",
                code="screen.field_unavailable",
                detail={"field": LIMIT_UP_HISTORY_FIELD_NAME, "table": "zt_pool"},
            )
        port = self._limit_up_history
        codes = [str(row.get("code")) for row in universe.rows if row.get("code")]
        # 同一 (days, min_times) 只查一次库：字段评估与账户条件、以及参数相同的多条规则共用结果。
        cache: dict[tuple[int, int], dict[str, Any]] = {}

        async def evaluated_for(days: int, min_times: int) -> dict[str, Any]:
            key = (days, min_times)
            if key not in cache:
                cache[key] = await _evaluate_batched(
                    port,
                    now=self._now,
                    codes=codes,
                    as_of=universe.trade_date,
                    days=days,
                    min_times=min_times,
                )
            return cache[key]

        if field_needed:
            evaluated = await evaluated_for(LIMIT_UP_HISTORY_WINDOW_DAYS, 1)
            by_code = evaluated["by_code"]
            for row in universe.rows:
                item = by_code.get(str(row.get("code")))
                if item is None:
                    row[LIMIT_UP_HISTORY_FIELD_NAME] = None
                    row["_limit_up_history"] = None
                    continue
                row[LIMIT_UP_HISTORY_FIELD_NAME] = item.get("status")
                row["_limit_up_history"] = _item_evidence(item)
            run.limit_up_history_meta = {
                "field": LIMIT_UP_HISTORY_FIELD_NAME,
                "as_of": evaluated["as_of"],
                "window": evaluated["window"],
                "counts": evaluated["counts"],
                "gap": evaluated["gap"],
                "evidence": evaluated["evidence"],
                "scanned": len(codes),
                "batches": evaluated["batches"],
            }
        if not run.constraints:
            return
        summaries: list[dict[str, Any]] = []
        for constraint in run.constraints:
            evaluated = await evaluated_for(constraint.days, constraint.min_times)
            by_code = evaluated["by_code"]
            counts = {"hit": 0, "complete_no_hit": 0, "unknown": 0}
            for row in universe.rows:
                item = by_code.get(str(row.get("code")))
                evidence = _constraint_evidence(constraint, item)
                row.setdefault("_account_limit_up", []).append(evidence)
                if evidence["status"] in counts:
                    counts[evidence["status"]] += 1
            summaries.append(
                {
                    "rule_id": constraint.rule_id,
                    "kind": "account_constraint",
                    "text": constraint.condition_text(),
                    "days": constraint.days,
                    "min_times": constraint.min_times,
                    "account_id": constraint.account_id,
                    "agent_id": constraint.agent_id,
                    "source": constraint.source,
                    "note": constraint.note,
                    "as_of": evaluated["as_of"],
                    "window": evaluated["window"],
                    "gap": evaluated["gap"],
                    "scanned": len(codes),
                    "batches": evaluated["batches"],
                    **counts,
                }
            )
        run.account_constraints_meta = {
            "applied": len(run.constraints),
            "constraints": summaries,
            "excluded_count": len(
                {str(item.get("code")) for item in run.constraint_excluded}
            ),
        }

    def _items(self, run: _Run) -> list[dict[str, Any]]:
        parsed = run.parsed
        rows = [row for row, _ in run.matched]
        rows = sort_items(rows, parsed.order_by)
        window = rows[parsed.offset : parsed.offset + parsed.limit]
        leaves_by_code = {row["code"]: leaves for row, leaves in run.matched}
        display = _display_fields(parsed)
        p1_display = tuple(name for name in display if name in WINDOW_FIELD_NAMES)
        lhb_used = tuple(
            name
            for name in {
                *display,
                *(condition.field for condition in parsed.conditions),
                *(condition.rhs.name for condition in parsed.conditions if condition.rhs),
            }
            if name in LHB_FIELD_NAMES
        )
        snapshot = snapshot_as_of(run.universe.trade_date, KLINE_READY).isoformat()
        items: list[dict[str, Any]] = []
        for row in window:
            item = {name: _out(row.get(name)) for name in display}
            leaves = leaves_by_code.get(row["code"], [])
            missing = [
                f"{leaf.condition.field}.null" for leaf in leaves if leaf.result is None
            ]
            for name in p1_display:  # 展示字段为 null 也要进 missing（停牌/次新可见）
                key = f"{name}.null"
                if row.get(name) is None and key not in missing:
                    missing.append(key)
            # 龙虎榜窗口里有「全市场当天无数据」的日期：null 是采集缺口，不是「没上榜」。
            if any(
                FIELD_BY_NAME[name].window in run.universe.lhb_gap_windows
                and row.get(name) is None
                for name in lhb_used
            ):
                missing.append("lhb.not_collected")
            item["missing"] = missing
            if LIMIT_UP_HISTORY_FIELD_NAME in _query_fields(parsed):
                evidence = row.get("_limit_up_history")
                if evidence is not None:
                    item["limit_up_history"] = evidence
                    if evidence.get("status") == "unknown":
                        marker = f"{LIMIT_UP_HISTORY_FIELD_NAME}.unknown"
                        if marker not in missing:
                            missing.append(marker)
            if run.constraints:
                item["account_constraints"] = list(row.get("_account_limit_up") or ())
            if run.universe.sector_membership_fallback and _needs_sector(parsed):
                marker = "sector.membership_as_of_today"
                if marker not in missing:
                    missing.append(marker)
            if p1_display:
                item["indicators"] = {
                    name: _indicator_meta(name, row, snapshot) for name in p1_display
                }
            item["matched"] = [
                {
                    "text": leaf.condition.text,
                    "field": leaf.condition.field,
                    "op": leaf.condition.op,
                    "expected": _out(expected),
                    "actual": _out(actual),
                    "passed": True,
                }
                for leaf in leaves
                if leaf.result is True
                for actual, expected in [resolve_operands(leaf.condition, row)]
            ]
            items.append(item)
        return items


# ---------------------------------------------------------------------------
# 纯函数辅助
# ---------------------------------------------------------------------------


def fields_catalog(*, category: str | None, phase: str | None) -> ToolResult:
    """`screen_fields` 的实现：字段目录的唯一出口。

    `phase` 缺省只看 P0（45 项，SKILL 与 agent 提示按 P0 写）；P1 指标层
    （窗口/箱体/排名）要显式传 `phase="P1"`，避免默认返回把工具响应撑大。
    """
    if phase is not None and phase not in ("P0", "P1", "P2"):
        raise InvalidArgument(
            f"phase 只能是 P0/P1/P2，收到 {phase!r}",
            code="screen.invalid_field",
            detail={"expected": ["P0", "P1", "P2"]},
        )
    selected = phase or "P0"
    specs: list[FieldSpec] = [spec for spec in FIELD_SPECS if spec.phase == selected]
    if category is not None:
        categories = {spec.category for spec in FIELD_SPECS}
        if category not in categories:
            raise InvalidArgument(
                f"category 只能是 {'/'.join(sorted(categories))}，收到 {category!r}",
                code="screen.invalid_field",
                detail={"expected": sorted(categories)},
            )
        specs = [spec for spec in specs if spec.category == category]
    fact = {
        "phase": selected,
        "count": len(specs),
        "fields": [spec.to_dict() for spec in specs],
        "value_notes": {
            "ratio": "小数：0.05 = 5%",
            "multiple": "倍数：量比 2.34 / PE 18.5，不是百分数",
            "null": "字段为 null 时任何算子都不命中，会记进 items[].missing",
            "window": "窗口按交易日计；vol_mult/box_* 不含扫描日，ma/vol_ma 含扫描日",
            "rank": "rank_* 是当日全市场降序并列名次（1=最大），pct_rank_* 是 0..1 分位",
        },
    }
    return ok(fact, evidence="字段目录 analysis/domain/screen_fields.py（唯一事实来源）")


async def _evaluate_batched(
    port: LimitUpHistoryPort,
    *,
    now: Any,
    codes: Sequence[str],
    as_of: date,
    days: int,
    min_times: int,
) -> dict[str, Any]:
    """按 `MAX_CODES` 分批读取并合并三态结果（每批一条多条 SQL，不逐票查库）。"""
    by_code: dict[str, dict[str, Any]] = {}
    counts = {"hit": 0, "complete_no_hit": 0, "unknown": 0}
    first_fact: dict[str, Any] | None = None
    evidence: Any = None
    batches = 0
    gaps: list[str | None] = []
    for start in range(0, len(codes), MAX_CODES):
        chunk = tuple(codes[start : start + MAX_CODES])
        batches += 1
        result = await EvaluateLimitUpHistory(port, now=now).execute(
            LimitUpHistoryRequest(
                codes=chunk,
                as_of=as_of,
                window_days=days,
                min_times=min_times,
            )
        )
        fact = result.fact or {}
        if first_fact is None:
            first_fact = fact
            evidence = result.evidence
        for item in fact.get("items") or []:
            code = str(item.get("code"))
            by_code[code] = item
            status = str(item.get("status") or "unknown")
            if status in counts:
                counts[status] += 1
        gaps.append(result.gap)
    if not codes:
        # 空 universe 不触库。
        first_fact = {"as_of": as_of.isoformat(), "window": None, "counts": dict(counts)}
    total = sum(counts.values())
    if total == 0:
        gap = None
    elif counts["unknown"] == total:
        gap = gaps[0] if gaps and all(g == gaps[0] for g in gaps) else "全部标的窗口资料不足，无法核实"
    elif counts["unknown"] > 0:
        gap = f"{counts['unknown']}/{total} 个标的窗口资料不足，无法核实"
    else:
        gap = None
    return {
        "by_code": by_code,
        "counts": counts,
        "window": (first_fact or {}).get("window"),
        "as_of": (first_fact or {}).get("as_of") or as_of.isoformat(),
        "gap": gap,
        "evidence": evidence,
        "batches": batches,
    }


def _item_evidence(item: Mapping[str, Any]) -> dict[str, Any]:
    window = item.get("window") or {}
    return {
        "status": item.get("status"),
        "as_of": item.get("as_of"),
        "window_start": window.get("start"),
        "window_end": window.get("end"),
        "window_days": window.get("days"),
        "mode": item.get("mode"),
        "min_times": item.get("min_times"),
        "hit_dates": list(item.get("hit_dates") or ()),
        "suspended_days": list(item.get("suspended_days") or ()),
        "unknown_days": list(item.get("unknown_days") or ()),
        "listed_date": item.get("listed_date"),
        "insufficient_history": item.get("insufficient_history"),
        "reason": item.get("reason"),
        "gap": item.get("gap"),
        "source": "zt_pool",
    }


def _constraint_evidence(
    constraint: LimitUpConstraint, item: Mapping[str, Any] | None
) -> dict[str, Any]:
    base = {
        "rule_id": constraint.rule_id,
        "kind": "account_constraint",
        "days": constraint.days,
        "min_times": constraint.min_times,
        "account_id": constraint.account_id,
        "agent_id": constraint.agent_id,
        "source": constraint.source,
    }
    if item is None:
        return {
            **base,
            "status": "unknown",
            "passed": False,
            "reason": "评估器未返回该标的的历史涨停事实",
            "gap": "screen.no_fact",
            "as_of": None,
            "window_start": None,
            "window_end": None,
            "hit_dates": [],
            "unknown_days": None,
            "suspended_days": None,
        }
    evidence = _item_evidence(item)
    status = str(evidence.get("status") or "unknown")
    return {
        **base,
        **evidence,
        "status": status,
        "passed": status == "hit",
    }


def _constraint_failures(
    row: Values, constraints: Sequence[LimitUpConstraint]
) -> list[dict[str, Any]]:
    """未通过账户必要条件的证据：hit 才通过；complete_no_hit 与 unknown 都排除但原因不同。"""
    evidence_by_rule = {
        item.get("rule_id"): item for item in (row.get("_account_limit_up") or ())
    }
    failures: list[dict[str, Any]] = []
    for constraint in constraints:
        evidence = evidence_by_rule.get(constraint.rule_id) or _constraint_evidence(constraint, None)
        if evidence.get("status") == "hit":
            continue
        status = evidence.get("status") or "unknown"
        failures.append(
            {
                "rule_id": constraint.rule_id,
                "kind": "account_constraint",
                "status": status,
                "failure_reason": "not_met" if status == "complete_no_hit" else "unverified",
                "text": constraint.condition_text(),
                "days": constraint.days,
                "min_times": constraint.min_times,
                "as_of": evidence.get("as_of"),
                "window_start": evidence.get("window_start"),
                "window_end": evidence.get("window_end"),
                "hit_dates": evidence.get("hit_dates") or [],
                "unknown_days": evidence.get("unknown_days"),
                "suspended_days": evidence.get("suspended_days"),
                "listed_date": evidence.get("listed_date"),
                "insufficient_history": evidence.get("insufficient_history"),
                "gap": evidence.get("gap"),
                "reason": evidence.get("reason"),
            }
        )
    return failures


def _display_fields(parsed: ParsedQuery) -> tuple[str, ...]:
    fields: list[str] = list(IDENTITY_FIELDS)
    for name in (*DEFAULT_DISPLAY, *parsed.include):
        if name not in fields:
            fields.append(name)
    return tuple(fields)


def _pagination(parsed: ParsedQuery, total: int) -> dict[str, int]:
    page = parsed.offset // parsed.limit + 1
    total_pages = math.ceil(total / parsed.limit) if total else 0
    return {
        "page": page,
        "page_size": parsed.limit,
        "total": total,
        "total_pages": total_pages,
    }


def _empty_reason(run: _Run) -> str | None:
    if len(run.universe.rows) == 0:
        return "universe.empty"
    if run.matched:
        return None
    if run.constraint_excluded:
        return "account_constraint.excluded"
    leaves = [leaf for group in run.leaf_results.values() for leaf in group]
    if leaves and all(leaf.result is None for leaf in leaves):
        return "data.not_ready"
    return "filter.too_strict"


def _groups(run: _Run) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for name in run.parsed.group_by:
        buckets: dict[Any, int] = {}
        for row, _leaves in run.matched:
            value = row.get(name)
            if value is None:
                continue
            keys = value if isinstance(value, (list, tuple)) else (value,)
            for key in keys:
                buckets[key] = buckets.get(key, 0) + 1
        ordered = sorted(buckets.items(), key=lambda item: (-item[1], str(item[0])))
        result.append(
            {
                "field": name,
                "buckets": [{"value": _out(key), "count": count} for key, count in ordered],
            }
        )
    return result


def _near_miss(run: _Run) -> list[dict[str, Any]]:
    if getattr(run.parsed.where, "op", None) != "and":
        return []
    matched_codes = {row["code"] for row, _leaves in run.matched}
    rows: list[dict[str, Any]] = []
    for row in run.universe.rows:
        if row["code"] in matched_codes:
            continue
        leaves = [
            _Leaf(condition=condition, result=match_condition(condition, row))
            for condition in run.parsed.conditions
        ]
        failed = [leaf for leaf in leaves if leaf.result is False]
        uncertain = [leaf for leaf in leaves if leaf.result is None]
        if len(failed) != 1 or uncertain:
            continue
        leaf = failed[0]
        actual, _expected = resolve_operands(leaf.condition, row)
        rows.append(
            {
                "code": row.get("code"),
                "name": row.get("name"),
                "failed_condition": leaf.condition.index,
                "text": leaf.condition.text,
                "actual": _out(actual),
            }
        )
    rows.sort(key=lambda item: str(item["code"]))
    return rows[:NEAR_MISS_LIMIT]


def _relaxations(per_condition: list[dict[str, Any]], universe_count: int) -> list[str]:
    hints: list[str] = []
    for row in per_condition:
        if universe_count and row["passed"] < universe_count:
            hints.append(
                f"放宽 {row['field']}：当前 {row['text']} 只通过 "
                f"{row['passed']}/{universe_count}"
            )
    return hints[:5]


def _query_fields(parsed: ParsedQuery) -> set[str]:
    """一次查询会碰到的全部字段名（条件 / 排序 / 分组 / 展示）。"""
    return (
        set(parsed.used_fields)
        | set(parsed.include)
        | {name for name, _direction in parsed.order_by}
        | set(parsed.group_by)
    )


def _needs_sector(parsed: ParsedQuery) -> bool:
    """只要用到板块字段、或显式锁定了板块，就需要装板块聚合数据。"""
    if parsed.sector_name is not None:
        return True
    return any(
        FIELD_BY_NAME[name].source_kind == "sector_agg"
        for name in _query_fields(parsed)
        if name in FIELD_BY_NAME
    )


def _sector_scope(parsed: ParsedQuery) -> SectorScope | None:
    if not _needs_sector(parsed):
        return None
    return SectorScope(kind=parsed.sector_kind, name=parsed.sector_name)


def _box_days_caps(parsed: ParsedQuery) -> dict[str, float] | None:
    """条件里写了 amp_cap 的字段 → 自定义振幅上限（缺省不传，仍读物化值）。"""
    caps = {
        condition.field: condition.amp_cap
        for condition in parsed.conditions
        if condition.amp_cap is not None
    }
    return caps or None


def _indicator_meta(name: str, row: Values, snapshot: str) -> dict[str, Any]:
    """P1 字段的展示元数据；板块字段额外带选中板块与动态标记（S3 convention）。"""
    spec = FIELD_BY_NAME[name]
    meta: dict[str, Any] = {
        "value": _out(row.get(name)),
        "window": spec.window,
        "as_of": snapshot,
    }
    if spec.source_kind == "sector_agg":
        meta["sector_kind"] = row.get("_sector_kind")
        meta["sector_name"] = row.get("_sector_name")
        meta["dynamic"] = bool(row.get("_sector_dynamic"))
        # 涨幅/主力净额的来源：收盘定格 sector_flow_daily 或盘中现算 tick。
        if name in ("sector_change_pct", "sector_main_net", "sector_rank"):
            meta["source"] = row.get("_sector_source")
    return meta


def _ensure_fields_available(parsed: ParsedQuery, universe: ScreenUniverse) -> None:
    for name in sorted(parsed.used_fields):
        spec = FIELD_BY_NAME[name]
        tables = (
            ("sector_member", "sector_flow_daily")
            if spec.source_kind == "sector_agg"
            else (spec.source_table,)
        )
        for source_table in tables:
            if universe.availability.get(source_table, True):
                continue
            raise InvalidArgument(
                f"字段 {name} 依赖的 {source_table} 在 "
                f"{universe.trade_date.isoformat()} 没有数据（field_unavailable）",
                code="screen.field_unavailable",
                detail={"field": name, "table": source_table},
            )


def _ensure_indicators_ready(parsed: ParsedQuery, universe: ScreenUniverse) -> None:
    """P1 物化字段要等当日物化（15:32 任务）；未跑时明确报 `indicator.not_ready`。

    物化表存在但没有当日行时 `availability` 会说「表在」，所以这里单独看
    `indicators_ready`，避免误报成 `screen.field_unavailable`。板块聚合与截面
    排名查时现算，不依赖物化表，不在这里拦。
    """
    needed = _query_fields(parsed)
    p1 = sorted(
        name
        for name in needed
        if (spec := FIELD_BY_NAME.get(name)) is not None
        and spec.indicator_type in MATERIALIZED_TYPES
    )
    if not p1 or universe.indicators_ready:
        return
    raise InvalidArgument(
        f"{universe.trade_date.isoformat()} 的选股指标尚未物化（indicator.not_ready）；"
        "先跑 python -m scripts.backfill_indicators，或等 15:32 的 indicator 采集任务",
        code="indicator.not_ready",
        detail={"trade_date": universe.trade_date.isoformat(), "fields": p1},
    )


def _no_data(day: date | None) -> InvalidArgument:
    when = "请求的日期及之前" if day is not None else "全库"
    return InvalidArgument(
        f"{when}没有可用的日线数据（screen.trade_date.not_trading）；先确认采集是否完成",
        code="screen.trade_date.not_trading",
        detail={"trade_date": day.isoformat() if day else None},
    )


def _out(value: Any) -> Any:
    """把求值用的 Python 值转成响应里的 JSON 形状（时刻转字符串）。"""
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, tuple):
        return [_out(item) for item in value]
    return value


__all__ = [
    "EVIDENCE",
    "LimitUpConstraint",
    "ScreenMarketPort",
    "ScreenQuery",
    "ScreenUniverse",
    "SectorScope",
    "fields_catalog",
]
