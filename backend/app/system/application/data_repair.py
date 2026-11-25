"""数据健康闭环修复：把看板诊断出来的缺口补上。

设计取舍（图 71 的闭环）：
- **dry_run 是默认**：只算计划（哪张表、哪几个交易日、用什么 `--what`），一行数据都不动；
- **按 what 分组去重**：`zt_pool` / `zb_pool` / `dt_pool` 共用 `pools`，只跑一次；
- **能修才修，修不了就说清楚**：上游不再提供的历史快照、交易时段回补当日数据，
  这些情况一律 `ok=False` 并在 `detail` 写人话，绝不伪造「已修复」；
- **每张表独立 try/except**：一张表失败不影响其余，异常文本进 `detail`；
- **apply 落审计**：每跑完一个 what 写一条 `audit_log`（append-only）。

交易日序列取 `TradingCalendarPort.get_calendar()`，不自己算周末。
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dtime
from typing import Any, Literal, Protocol

from app.analysis.application.scoring import RefreshCandidates
from app.analysis.infrastructure.repository import SqlCandidateRepository, SqlCandidateSource
from app.marketdata.application.sync_runner import run_sync as _run_sync
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as _audit_record
from app.shared.infra.calendar import TradingCalendar
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_cn
from app.system.domain.data_health import (
    MAX_REPAIR_DAYS,
    REPAIR_BY_TABLE,
    TABLE_SPECS,
    UNREPAIRABLE_REASON,
    RepairKind,
    TableStat,
)

logger = logging.getLogger(__name__)

#: 交易时段（含开市前 5 分钟到收盘）：此时回补当日数据会与正在跑的采集抢写，直接拒绝。
_TRADING_START = dtime(9, 15)
_TRADING_END = dtime(15, 0)

_TABLE_NAMES = frozenset(spec.table for spec in TABLE_SPECS)

_AUDIT_ACTION = "admin.data_health.repair"


class DataHealthStorePort(Protocol):
    async def table_stats(self) -> Sequence[TableStat]: ...


class CalendarPort(Protocol):
    async def get_calendar(self) -> TradingCalendar: ...


@dataclass
class RepairOutcome:
    """一张表的修复结果。`detail` 是给人看的中文说明。"""

    table: str
    kind: RepairKind
    ok: bool
    #: 成功说补了多少，失败说卡在哪。
    detail: str
    #: 补了哪些交易日（`supports_date=False` 或不可修时为空）。
    missing_dates: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "kind": self.kind,
            "ok": self.ok,
            "detail": self.detail,
            "missing_dates": list(self.missing_dates),
        }


@dataclass
class _Plan:
    """一组共用同一个 `--what` 的表的采集计划。"""

    kind: RepairKind
    what: str
    supports_date: bool
    tables: list[str]
    per_table_dates: dict[str, list[date]]
    run_dates: list[date]
    truncated: int = 0

    @property
    def description(self) -> str:
        return REPAIR_BY_TABLE[self.tables[0]].description


def _missing_dates(
    latest: date | None, expected: date, days: Sequence[date]
) -> tuple[list[date], int]:
    """返回 (要补的交易日, 被截断的更早交易日数)。

    - 空表：无从判断从哪天开始缺，兜底补最近 `MAX_REPAIR_DAYS` 个交易日；
    - 已是最新交易日：没有要补的；
    - 超过上限：只补最近 `MAX_REPAIR_DAYS` 个，返回被截断的数量供说明。
    """
    if latest is None:
        return list(days[-MAX_REPAIR_DAYS:]), 0
    if latest >= expected:
        return [], 0
    missing = [day for day in days if latest < day <= expected]
    if len(missing) > MAX_REPAIR_DAYS:
        return missing[-MAX_REPAIR_DAYS:], len(missing) - MAX_REPAIR_DAYS
    return missing, 0


def _in_trading_window(moment: datetime) -> bool:
    return _TRADING_START <= moment.time() < _TRADING_END


def _fmt_dates(dates: Sequence[date]) -> str:
    if not dates:
        return ""
    return f"{dates[0].isoformat()} ~ {dates[-1].isoformat()}"


class RepairDataHealth:
    """数据健康修复用例。

    `mode="dry_run"`（默认）只产出计划，不触发任何采集；`mode="apply"` 才真正跑。
    """

    def __init__(
        self,
        store: DataHealthStorePort,
        container: Any,
        calendar: CalendarPort,
        *,
        clock=now_cn,
    ) -> None:
        self._store = store
        self._container = container
        self._calendar = calendar
        self._clock = clock

    async def execute(
        self, tables: Sequence[str], *, mode: Literal["dry_run", "apply"] = "dry_run"
    ) -> list[RepairOutcome]:
        # 去重保序：同一张表传两次只修一次
        selected = list(dict.fromkeys(tables))
        if not selected:
            raise InvalidArgument("未指定要修复的表")
        unknown = [table for table in selected if table not in _TABLE_NAMES]
        if unknown:
            raise InvalidArgument(
                f"未知的表：{'、'.join(unknown)}", detail={"unknown": unknown}
            )

        calendar = await self._calendar.get_calendar()
        moment = self._clock()
        expected = calendar.latest_on_or_before(moment.date())
        stats = {stat.table: stat for stat in await self._store.table_stats()}

        outcomes: list[RepairOutcome] = []
        plans: dict[tuple[RepairKind, str], _Plan] = {}
        for table in selected:
            spec = REPAIR_BY_TABLE.get(table)
            if spec is None:
                # 不在这条分支里的表必须在 UNREPAIRABLE_REASON 里给出原因（单测钉住）。
                outcomes.append(
                    RepairOutcome(
                        table=table,
                        kind="none",
                        ok=False,
                        detail=UNREPAIRABLE_REASON.get(table, "该表没有可用的修复方式"),
                    )
                )
                continue

            latest = stats[table].latest if table in stats else None
            if spec.supports_date:
                dates, truncated = _missing_dates(latest, expected, calendar.days)
            else:
                dates, truncated = [], 0

            key = (spec.kind, spec.what)
            plan = plans.get(key)
            if plan is None:
                plan = _Plan(
                    kind=spec.kind,
                    what=spec.what,
                    supports_date=spec.supports_date,
                    tables=[],
                    per_table_dates={},
                    run_dates=[],
                )
                plans[key] = plan
            plan.tables.append(table)
            plan.per_table_dates[table] = dates
            plan.run_dates.extend(day for day in dates if day not in plan.run_dates)
            plan.truncated = max(plan.truncated, truncated)

        for plan in plans.values():
            plan.run_dates.sort()
            outcomes.extend(
                await self._run_plan(plan, mode=mode, moment=moment)
            )
        return outcomes

    # ------------------------------------------------------------------ 执行
    async def _run_plan(
        self, plan: _Plan, *, mode: Literal["dry_run", "apply"], moment: datetime
    ) -> list[RepairOutcome]:
        if mode == "dry_run":
            return [
                self._outcome(table, plan, ok=True, detail=self._plan_detail(plan, table))
                for table in plan.tables
            ]

        guard = self._guard(plan, moment)
        if guard is not None:
            return [
                self._outcome(table, plan, ok=False, detail=self._truncation_note(plan, guard))
                for table in plan.tables
            ]

        try:
            detail = await self._apply_plan(plan)
            ok = True
        except Exception as exc:  # noqa: BLE001 - 一张表失败不拖垮其余
            logger.warning("数据修复失败 what=%s: %s: %s", plan.what, type(exc).__name__, exc)
            ok = False
            detail = f"修复失败：{type(exc).__name__}: {exc}"

        await self._write_audit(plan, ok=ok, detail=detail)
        detail = self._truncation_note(plan, detail)
        return [
            self._outcome(table, plan, ok=ok, detail=detail) for table in plan.tables
        ]

    @staticmethod
    def _truncation_note(plan: _Plan, detail: str) -> str:
        """被 `MAX_REPAIR_DAYS` 截断时，明说更早的没补。"""
        if not plan.truncated:
            return detail
        return f"{detail}；更早的 {plan.truncated} 个交易日需人工处理"

    def _guard(self, plan: _Plan, moment: datetime) -> str | None:
        """返回拒绝原因；None 表示可以执行。"""
        if (
            plan.kind in ("sync", "recompute")
            and moment.date() in plan.run_dates
            and _in_trading_window(moment)
        ):
            return "交易时段禁止回补当日数据，避免与正在跑的采集冲突"
        return None

    async def _apply_plan(self, plan: _Plan) -> str:
        if plan.kind == "recompute":
            days = plan.run_dates or []
            for day in days:
                async with session_scope() as session:
                    await RefreshCandidates(
                        SqlCandidateSource(session), SqlCandidateRepository(session)
                    ).execute(day)
            return f"已重算 {len(days)} 个交易日的候选池"

        if plan.kind == "kline":
            if not plan.run_dates:
                return "无需回补个股日线（已是最新交易日）"
            result = await self._container.collect_daily_kline.execute(
                beg=plan.run_dates[0], end=plan.run_dates[-1]
            )
            return f"已回补个股日线 {_fmt_dates(plan.run_dates)}，新增 {result.inserted} 行"

        # 采集：supports_date=False 的整体跑一次，无视日期
        if plan.supports_date:
            for day in plan.run_dates:
                await _run_sync(
                    self._container,
                    [plan.what],
                    session_scope=session_scope,
                    trade_date=day,
                )
            return f"已补采 what={plan.what}：{_fmt_dates(plan.run_dates)}"
        await _run_sync(self._container, [plan.what], session_scope=session_scope)
        return f"已整体重刷 what={plan.what}"

    def _plan_detail(self, plan: _Plan, table: str) -> str:
        dates = plan.per_table_dates.get(table, [])
        if plan.kind == "recompute":
            base = f"计划重算 what=候选池：{_fmt_dates(dates)}"
        elif plan.kind == "kline":
            base = f"计划回补个股日线：{_fmt_dates(dates)}"
            if not dates:
                base = "无需回补个股日线（已是最新交易日）"
        elif plan.supports_date:
            base = f"计划采集 what={plan.what}：{_fmt_dates(dates)}"
            if not dates:
                base = f"无需补采 what={plan.what}（已是最新交易日）"
        else:
            base = f"计划整体重刷 what={plan.what}（不支持按日补采）"
        if plan.truncated:
            base += f"；更早的 {plan.truncated} 个交易日需人工处理"
        return base

    @staticmethod
    def _outcome(table: str, plan: _Plan, *, ok: bool, detail: str) -> RepairOutcome:
        return RepairOutcome(
            table=table,
            kind=plan.kind,
            ok=ok,
            detail=detail,
            missing_dates=[day.isoformat() for day in plan.per_table_dates.get(table, [])],
        )

    async def _write_audit(self, plan: _Plan, *, ok: bool, detail: str) -> None:
        """审计失败不影响修复结果本身，只记 warning。"""
        try:
            async with session_scope() as session:
                await _audit_record(
                    session,
                    AuditRecord(
                        actor_type="system",
                        actor_id="data-health-repair",
                        action=_AUDIT_ACTION,
                        subject_type="system",
                        subject_id=plan.what or plan.kind,
                        result="success" if ok else "failed",
                        detail={
                            "kind": plan.kind,
                            "what": plan.what,
                            "tables": list(plan.tables),
                            "dates": [day.isoformat() for day in plan.run_dates],
                            "detail": detail,
                        },
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("数据修复审计写入失败 what=%s: %s", plan.what, exc)


# ---------------------------------------------------------------------------
# 一键「修复全部」：只动能自动修的，其余原样列进 skipped 交给人
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class SkippedRepair:
    """被跳过的异常。不静默丢弃：前端要把它列成「需要你决定」。"""

    message: str
    severity: str
    repair_mode: str
    reason: str
    table: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "anomaly": self.message,
            "severity": self.severity,
            "repair": {
                "mode": self.repair_mode,
                "reason": self.reason,
            },
            "reason": self.reason,
            "table": self.table,
        }


@dataclass(frozen=True, slots=True)
class RepairAllResult:
    outcomes: tuple[RepairOutcome, ...]
    skipped: tuple[SkippedRepair, ...]
    mode: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "outcomes": [outcome.to_payload() for outcome in self.outcomes],
            "skipped": [item.to_payload() for item in self.skipped],
            "mode": self.mode,
        }


class RepairAllDataHealth:
    """看板上的「修复全部」：先跑一遍体检，再只对 `repair.mode == auto` 的表执行修复。

    为什么要在服务端重新体检而不是让前端传表名：前端手里的报告可能是几分钟前的，
    期间某张表已经被定时采集补上了，按旧报告再修一次是白跑（还可能触发交易时段守卫）。
    """

    def __init__(self, health: Any, repair: RepairDataHealth) -> None:
        self._health = health
        self._repair = repair

    async def execute(
        self, *, mode: Literal["dry_run", "apply"] = "dry_run"
    ) -> RepairAllResult:
        report = await self._health.execute()
        auto_tables: list[str] = []
        skipped: list[SkippedRepair] = []
        for anomaly in report.anomalies:
            advice = anomaly.repair
            if advice.mode == "auto" and anomaly.table:
                if anomaly.table not in auto_tables:
                    auto_tables.append(anomaly.table)
                continue
            skipped.append(
                SkippedRepair(
                    message=anomaly.message,
                    severity=anomaly.severity,
                    repair_mode=advice.mode,
                    reason=advice.reason or advice.action,
                    table=anomaly.table,
                )
            )
        outcomes: tuple[RepairOutcome, ...] = ()
        if auto_tables:
            outcomes = tuple(
                await self._repair.execute(auto_tables, mode=mode)
            )
        return RepairAllResult(
            outcomes=outcomes, skipped=tuple(skipped), mode=mode
        )


__all__ = [
    "MAX_REPAIR_DAYS",
    "RepairAllDataHealth",
    "RepairAllResult",
    "RepairDataHealth",
    "RepairOutcome",
    "SkippedRepair",
]
