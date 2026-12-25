"""策略规则可观测用例（item 642 S4，设计 §7、§9.1 #19–#20）。

- `GetSignalDetail`（#19）：单条信号快照详情（`features`/`snapshot`/`reject_code`/`as_of`），
  按规则可见性过滤；`signal_id` 不属于该规则版本时与不存在同样 404（不泄露存在性）。
- `GetRuleStats`（#20）：按交易日聚合 `strategy_signal` + `strategy_fill` +
  `strategy_daily_state` + `strategy_skip_stat`（发单/拒单/成交/退出/影子/覆盖率/未触发原因）。

只读：不写库、不发事件、不唤醒模型。缺数据的来源保持 `null`（如当日没有成交则 `fills=null`、
没有运行统计则 `stats=null`），不把缺失补成 0；整段区间无任何记录时 `gap` 说明原因。
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rules import (
    RuleFactsPort,
    RuleRepositoryPort,
    can_view_rule,
    require_rule_viewer,
    utcnow,
)
from app.strategy.domain.errors import (
    RuleNotFound,
    RuleVersionNotFound,
    SignalNotFound,
)

SIGNAL_DETAIL_EVIDENCE = (
    "strategy_signal: /api/v1/strategy/rules/{rule_id}/versions/{version}/signals/{signal_id}"
)
STATS_EVIDENCE = "strategy_stats: /api/v1/strategy/rules/{rule_id}/versions/{version}/stats"

MAX_STATS_RANGE_DAYS = 366
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

LIVE_SIGNAL_STATUSES = ("claimed", "placed", "rejected", "error")
SIGNAL_LEGS = ("b", "s", "x")

_ZERO = Decimal(0)


def _parse_filter_date(value: Any, field: str) -> date | None:
    """统计区间日期参数（严格 `YYYY-MM-DD`）：非法值统一报 `strategy.stats.invalid_filter`。

    只接受 10 位 `YYYY-MM-DD`（拒绝 `20261224`、`2026-W52-4` 等 ISO 简写）；空串按未传处理。
    """
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if not _DATE_PATTERN.match(text):
        raise InvalidArgument(
            f"{field} 需 YYYY-MM-DD",
            code="strategy.stats.invalid_filter",
            detail={"field": field},
        )
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise InvalidArgument(
            f"{field} 需 YYYY-MM-DD",
            code="strategy.stats.invalid_filter",
            detail={"field": field},
        ) from None


def _iso(value: Any) -> Any:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else value


def _empty_live() -> dict[str, int]:
    return {status: 0 for status in LIVE_SIGNAL_STATUSES} | {"total": 0}


def _empty_legs() -> dict[str, int]:
    return {leg: 0 for leg in SIGNAL_LEGS}


class GetSignalDetail:
    """#19：单条信号快照详情（只读）。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        signal_id: int,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None or not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        signal = await self._repo.fetch_signal_for_version(signal_id, version_row.id)
        if signal is None:
            raise SignalNotFound(f"策略信号 {signal_id} 不存在")
        return ok(
            {
                "rule_id": rule.id,
                "rule_key": rule.rule_key,
                "version": version_row.version,
                "version_id": version_row.id,
                "signal": signal.to_payload(),
                "features": signal.features,
                "snapshot": signal.snapshot,
                "reject_code": signal.reject_code,
                "as_of": _iso(signal.as_of),
            },
            evidence=SIGNAL_DETAIL_EVIDENCE,
            as_of=now,
        )


class GetRuleStats:
    """#20：按交易日聚合统计（只读）。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        start_date: Any = None,
        end_date: Any = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None or not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        start = _parse_filter_date(start_date, "start_date")
        end = _parse_filter_date(end_date, "end_date")
        if start is not None and end is not None and start > end:
            raise InvalidArgument(
                "start_date 不能晚于 end_date",
                code="strategy.stats.invalid_filter",
                detail={"field": "start_date"},
            )
        # 单边过滤：缺的一侧按该版本数据覆盖边界补齐后再套 366 天上限，避免绕过区间限制。
        range_field: str | None = None
        if (start is None) != (end is None):
            data_start, data_end = await self._repo.stats_date_bounds(
                version_id=version_row.id
            )
            range_field = "start_date" if end is None else "end_date"
            if start is not None and data_end is not None and start <= data_end:
                end = data_end
            elif end is not None and data_start is not None and data_start <= end:
                start = data_start
        if (
            start is not None
            and end is not None
            and start <= end
            and (end - start).days + 1 > MAX_STATS_RANGE_DAYS
        ):
            raise InvalidArgument(
                f"统计区间最宽 {MAX_STATS_RANGE_DAYS} 天（含首尾）",
                code="strategy.stats.invalid_filter",
                detail={
                    "field": range_field or "end_date",
                    "max_days": MAX_STATS_RANGE_DAYS,
                },
            )

        signal_rows = await self._repo.list_signal_stats(
            version_id=version_row.id, start_date=start, end_date=end
        )
        fill_rows = await self._repo.list_fill_stats(
            version_id=version_row.id, start_date=start, end_date=end
        )
        state_rows = await self._repo.list_daily_states(
            version_id=version_row.id, start_date=start, end_date=end
        )
        skip_rows = await self._repo.list_skip_stats_range(
            version_id=version_row.id, start_date=start, end_date=end
        )

        days: dict[date, dict[str, Any]] = {}

        def bucket(day: date) -> dict[str, Any]:
            if day not in days:
                days[day] = {
                    "trade_date": day,
                    "signals": None,
                    "fills": None,
                    "exits": None,
                    "stats": None,
                    "skips": [],
                }
            return days[day]

        # ---- 信号（strategy_signal 按模式/状态/腿/拒因分组计数）
        live_totals: dict[str, int] = _empty_live()
        shadow_totals = {"total": 0}
        leg_totals: dict[str, int] = _empty_legs()
        reject_totals: dict[str, int] = defaultdict(int)
        for row in signal_rows:
            entry = bucket(row["trade_date"])
            if entry["signals"] is None:
                entry["signals"] = {
                    "live": _empty_live(),
                    "shadow": {"total": 0},
                    "placed_legs": _empty_legs(),
                    "reject_codes": {},
                }
            signals = entry["signals"]
            count = int(row["count"])
            if row["mode"] == "shadow":
                signals["shadow"]["total"] += count
                shadow_totals["total"] += count
                continue
            status = row["status"]
            if status in signals["live"]:
                signals["live"][status] += count
            if status in LIVE_SIGNAL_STATUSES:
                signals["live"]["total"] += count
                live_totals[status] += count
                live_totals["total"] += count
            if status == "placed":
                leg = row["leg"]
                if leg in SIGNAL_LEGS:
                    signals["placed_legs"][leg] += count
                    leg_totals[leg] += count
            if status == "rejected" and row["reject_code"]:
                code = str(row["reject_code"])
                signals["reject_codes"][code] = signals["reject_codes"].get(code, 0) + count
                reject_totals[code] += count

        # ---- 成交（strategy_fill 按买卖腿聚合）
        fill_totals: dict[str, Any] = {
            "buy_count": 0,
            "sell_count": 0,
            "buy_qty": 0,
            "sell_qty": 0,
            "buy_amount": _ZERO,
            "sell_amount": _ZERO,
            "fee_total": _ZERO,
            "realized_pnl": None,
        }
        for row in fill_rows:
            entry = bucket(row["trade_date"])
            if entry["fills"] is None:
                entry["fills"] = {
                    "buy_count": 0,
                    "sell_count": 0,
                    "buy_qty": 0,
                    "sell_qty": 0,
                    "buy_amount": _ZERO,
                    "sell_amount": _ZERO,
                    "fee_total": _ZERO,
                    "realized_pnl": None,
                }
            fills = entry["fills"]
            side = row["side"]
            count = int(row["count"])
            qty = int(row["qty"])
            amount = row["amount"] if row["amount"] is not None else _ZERO
            fee = row["fee"] if row["fee"] is not None else _ZERO
            if side == "buy":
                fills["buy_count"] += count
                fills["buy_qty"] += qty
                fills["buy_amount"] += amount
                fill_totals["buy_count"] += count
                fill_totals["buy_qty"] += qty
                fill_totals["buy_amount"] += amount
            elif side == "sell":
                fills["sell_count"] += count
                fills["sell_qty"] += qty
                fills["sell_amount"] += amount
                fill_totals["sell_count"] += count
                fill_totals["sell_qty"] += qty
                fill_totals["sell_amount"] += amount
                pnl = row["realized_pnl"]
                if pnl is not None:
                    fills["realized_pnl"] = (fills["realized_pnl"] or _ZERO) + pnl
                    fill_totals["realized_pnl"] = (fill_totals["realized_pnl"] or _ZERO) + pnl
            fills["fee_total"] += fee
            fill_totals["fee_total"] += fee
        for day_entry in days.values():
            fills = day_entry["fills"]
            if fills is not None and fills["sell_count"] > 0:
                day_entry["exits"] = {
                    "sell_count": fills["sell_count"],
                    "realized_pnl": fills["realized_pnl"],
                }

        # ---- 运行统计（strategy_daily_state）
        state_totals: dict[str, int] = {
            "evaluations": 0,
            "evaluated_codes": 0,
            "gap_ticks": 0,
            "entries": 0,
            "orders": 0,
            "rejects_autostop": 0,
            "rejects_other": 0,
            "shadow_evals": 0,
            "shadow_triggers": 0,
            "duration_ms_total": 0,
            "duration_ms_max": 0,
        }
        for state in state_rows:
            entry = bucket(state.trade_date)
            entry["stats"] = {
                "evaluations": state.evaluations,
                "evaluated_codes": state.evaluated_codes,
                "gap_ticks": state.gap_ticks,
                "entries": state.entries,
                "orders": state.orders,
                "rejects_autostop": state.rejects_autostop,
                "rejects_other": state.rejects_other,
                "shadow_evals": state.shadow_evals,
                "shadow_triggers": state.shadow_triggers,
                "duration_ms_total": state.duration_ms_total,
                "duration_ms_max": state.duration_ms_max,
                "last_run_at": state.last_run_at,
            }
            for key in (
                "evaluations",
                "evaluated_codes",
                "gap_ticks",
                "entries",
                "orders",
                "rejects_autostop",
                "rejects_other",
                "shadow_evals",
                "shadow_triggers",
                "duration_ms_total",
            ):
                state_totals[key] += int(getattr(state, key))
            state_totals["duration_ms_max"] = max(
                state_totals["duration_ms_max"], int(state.duration_ms_max)
            )

        # ---- 未触发原因（strategy_skip_stat）
        for row in skip_rows:
            bucket(row["trade_date"])["skips"].append(
                {
                    "reason": row["reason"],
                    "count": int(row["count"]),
                    "first_at": row["first_at"],
                    "last_at": row["last_at"],
                }
            )

        ordered_days = [days[key] for key in sorted(days)]
        for entry in ordered_days:
            if entry["skips"]:
                entry["skips"].sort(key=lambda item: (-item["count"], item["reason"]))
            entry["trade_date"] = entry["trade_date"].isoformat()

        fact = {
            "rule_id": rule.id,
            "rule_key": rule.rule_key,
            "version": version_row.version,
            "version_id": version_row.id,
            "start_date": start.isoformat() if start is not None else None,
            "end_date": end.isoformat() if end is not None else None,
            "day_count": len(ordered_days),
            "days": ordered_days,
            "totals": {
                "signals": {
                    "live": live_totals,
                    "shadow": shadow_totals,
                    "placed_legs": leg_totals,
                    "reject_codes": dict(sorted(reject_totals.items())),
                },
                "fills": fill_totals,
                "stats": state_totals,
            },
        }

        gaps: list[str] = []
        if not ordered_days:
            gaps.append("所选区间内暂无该版本的信号或运行统计")
        if ordered_days and not state_rows:
            gaps.append("区间内没有 strategy_daily_state 运行统计（coverage/shadow 为空）")
        gap = "；".join(gaps) if gaps else None
        return ToolResult(
            fact=fact,
            gap=gap,
            evidence=STATS_EVIDENCE,
            as_of=now,
        )


__all__ = [
    "MAX_STATS_RANGE_DAYS",
    "SIGNAL_DETAIL_EVIDENCE",
    "STATS_EVIDENCE",
    "GetRuleStats",
    "GetSignalDetail",
]
