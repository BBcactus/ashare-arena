"""策略规则影子/启用/信号用例（item 640 S2，设计 §5.4 / §5.5 / §9.1 #11–#13、#18）。

- `EnterShadow`（#11）：`replay_checked → shadow`，门槛有效才允许；重置影子观测起点。
- `GetShadow`（#12）：影子观测与资格进度（四项），配置不一致时 gap 标明。
- `ActivateRule`（#13）：`shadow/standby/auto_stopped/paused → active`（§5.2 #7）；
  门槛仍有效 + 总闸（含 agent 状态/autoexec）+ 预算 active 且归属/打法绑定一致 + 全局上限；
  仅 `shadow` 来源需要影子资格达标；同一规则其它 active 版本在激活时降级为 standby。
- `ListSignals`（#18）：信号列表（status/mode/code/trade_date/limit/offset），按可见性过滤。

影子与门槛用例都不调用任何下单/冻结/撤单接口。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.core.config import Settings
from app.core.config import settings as app_settings
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rule_lifecycle import _WriteAuth
from app.strategy.application.rules import (
    DEFAULT_LIST_LIMIT,
    RuleFactsPort,
    RuleRepositoryPort,
    _validate_pagination,
    can_view_rule,
    require_rule_viewer,
    utcnow,
)
from app.strategy.domain.errors import (
    FeatureDisabled,
    GateExpired,
    RuleNotFound,
    RuleVersionNotFound,
    StateConflict,
    SwitchBlocked,
)
from app.strategy.domain.rule_gate import (
    StrategyReplayGate,
    StrategyShadowObservation,
    gate_expires_at,
    gate_is_valid,
)
from app.strategy.domain.rule_state import (
    ACTIVATE_SOURCES,
    next_status,
)

SHADOW_EVIDENCE = "strategy_shadow_observation: /api/v1/strategy/rules/{rule_id}/versions/{version}/shadow"
SIGNAL_EVIDENCE = "strategy_signal: /api/v1/strategy/rules/{rule_id}/versions/{version}/signals"

VALID_SIGNAL_STATUSES = frozenset({"claimed", "shadow", "placed", "rejected", "error"})
VALID_SIGNAL_MODES = frozenset({"live", "shadow"})


def _parse_signal_date(value: Any) -> date | None:
    """信号列表的 trade_date 过滤：非法值统一报 `strategy.signal.invalid_filter`。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    raise InvalidArgument(
        "trade_date 必须是 YYYY-MM-DD 日期",
        code="strategy.signal.invalid_filter",
        detail={"field": "trade_date"},
    )


def resolve_signal_trade_date(
    trade_date: Any = None, date_alias: Any = None
) -> date | None:
    """合并信号列表的 `trade_date` 规范名与 `date` 历史别名。

    两个名字都按同一个严格解析口径（非法值报 `strategy.signal.invalid_filter`，
    保持既有 REST/MCP 错误码）；都给出且不是同一天时报
    `invalid_argument.conflicting_trade_date`，不静默选一个。
    """
    canonical = _parse_signal_date(trade_date)
    alias = _parse_signal_date(date_alias)
    if canonical is not None and alias is not None and canonical != alias:
        raise InvalidArgument(
            f"trade_date={canonical.isoformat()} 与 date={alias.isoformat()} 不一致",
            code="invalid_argument.conflicting_trade_date",
        )
    return canonical if canonical is not None else alias


def _ensure_feature_enabled(settings: Settings) -> None:
    if not settings.strategy_rules_enabled:
        raise FeatureDisabled(
            "策略规则功能未启用（strategy_rules_enabled=false）",
            detail={"setting": "strategy_rules_enabled"},
        )


def _gate_progress(
    gate: StrategyReplayGate | None, now: datetime, settings: Settings
) -> tuple[bool, datetime | None, str | None]:
    """返回 (valid, expires_at, unmet_code)。"""
    if gate is None:
        return False, None, "gate.missing"
    valid_days = int(settings.strategy_gate_valid_days)
    expires = gate_expires_at(gate.created_at, valid_days)
    if not gate.conclusion_allowed:
        return False, expires, "gate.not_passed"
    valid = gate_is_valid(gate.created_at, now, valid_days)
    return valid, expires, (None if valid else "gate.expired")


class EnterShadow:
    """#11：`replay_checked → shadow`。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings

    async def execute(
        self, viewer: JournalViewer, *, rule_id: int, version: int
    ) -> ToolResult:
        require_rule_viewer(viewer)
        _ensure_feature_enabled(self._settings)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        await _WriteAuth(self._facts).check(rule, viewer)
        version_row = await self._repo.fetch_version(rule_id, version, for_update=True)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        # 非法状态（含 validated/draft）→ 409 state.invalid_transition
        next_status(version_row.status, "enter_shadow")
        gate = await self._repo.fetch_latest_replay_gate(version_row.id)
        valid, expires_at, unmet = _gate_progress(gate, now, self._settings)
        if unmet == "gate.expired":
            raise GateExpired(
                "回放门槛已过期，需重跑门槛后再进影子",
                detail={"reason_code": "gate.expired", "gate_expires_at": expires_at.isoformat() if expires_at else None},
            )
        if not valid:
            raise StateConflict(
                f"版本 {version_row.version} 未通过回放门槛，不能进入影子",
                detail={"unmet": [unmet or "gate.missing"]},
            )
        observation = await self._repo.start_shadow_observation(
            rule_id=rule.id, version_id=version_row.id, now=now
        )
        updated = await self._repo.enter_shadow_version(version_id=version_row.id, now=now)
        return ok(
            {
                "rule_id": rule.id,
                "rule_key": rule.rule_key,
                "version_id": updated.id,
                "version": updated.version,
                "status": updated.status,
                "shadow_reset": True,
                "observation": observation.to_payload(
                    min_covered_seconds=int(self._settings.strategy_shadow_min_seconds),
                    min_evaluations=int(self._settings.strategy_shadow_min_evals),
                    gate_valid=valid,
                    gate_expires_at=expires_at,
                    now=now,
                ),
            },
            evidence=SHADOW_EVIDENCE,
            as_of=now,
        )


class GetShadow:
    """#12：影子观测与资格进度。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings

    async def execute(
        self, viewer: JournalViewer, *, rule_id: int, version: int
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None or not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        gate = await self._repo.fetch_latest_replay_gate(version_row.id)
        gate_valid, expires_at, gate_unmet = _gate_progress(gate, now, self._settings)
        observation = await self._repo.fetch_shadow_observation(version_row.id)
        thresholds = {
            "min_covered_seconds": int(self._settings.strategy_shadow_min_seconds),
            "min_evaluations": int(self._settings.strategy_shadow_min_evals),
            "max_signals_per_day": int(self._settings.strategy_shadow_max_signals_per_day),
            "quote_max_age_seconds": float(self._settings.strategy_quote_max_age_seconds),
            "frame_lookback_seconds": float(self._settings.strategy_frame_lookback_seconds),
        }
        fact: dict[str, Any] = {
            "rule_id": rule.id,
            "version": version_row.version,
            "status": version_row.status,
            "gate_valid": gate_valid,
            "gate_expires_at": expires_at.isoformat() if expires_at else None,
            "observation": (
                observation.to_payload(
                    min_covered_seconds=int(thresholds["min_covered_seconds"]),
                    min_evaluations=int(thresholds["min_evaluations"]),
                    gate_valid=gate_valid,
                    gate_expires_at=expires_at,
                    now=now,
                )
                if observation is not None
                else None
            ),
            "thresholds": thresholds,
        }
        gaps: list[str] = []
        if self._settings.strategy_rules_enabled and not self._settings.quote_stream_enabled:
            gaps.append("strategy_rules_enabled=true 但 quote_stream_enabled=false：行情流未启用，影子不会评估")
        if observation is None:
            gaps.append("尚未进入影子（无观测记录）")
        if gate is None:
            gaps.append("尚未运行回放门槛")
        elif not gate_valid:
            gaps.append(f"门槛无效：{gate_unmet}")
        if not gaps:
            return ok(fact, evidence=SHADOW_EVIDENCE, as_of=now)
        return ToolResult(
            fact=fact,
            gap="；".join(gaps),
            evidence=SHADOW_EVIDENCE,
            as_of=now,
        )


def _shadow_unmet(
    observation: StrategyShadowObservation | None,
    *,
    min_seconds: int,
    min_evals: int,
) -> list[str]:
    unmet: list[str] = []
    if observation is None:
        return [
            "shadow.no_observation",
            "shadow.insufficient_coverage",
            "shadow.insufficient_evals",
        ]
    if observation.covered_seconds < min_seconds:
        unmet.append("shadow.insufficient_coverage")
    if observation.evaluations < min_evals:
        unmet.append("shadow.insufficient_evals")
    if observation.invariant_errors != 0:
        unmet.append("shadow.invariant_errors")
    return unmet


class ActivateRule:
    """#13：启用（`shadow/standby/auto_stopped/paused → active`，§5.2 #7）。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings

    async def execute(
        self, viewer: JournalViewer, *, rule_id: int, version: int
    ) -> ToolResult:
        require_rule_viewer(viewer)
        _ensure_feature_enabled(self._settings)
        now = utcnow()
        # 锁序 rule 行 FOR UPDATE → 全局 active 上限 advisory lock → version 行
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        await _WriteAuth(self._facts).check(rule, viewer)
        acquire_limit = getattr(self._repo, "acquire_active_limit_lock", None)
        if callable(acquire_limit):
            await acquire_limit()
        version_row = await self._repo.fetch_version(rule_id, version, for_update=True)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        if version_row.status not in ACTIVATE_SOURCES:
            # 非可启用状态（draft/validated/replay_checked/active/retired）→ 409 invalid_transition
            next_status(version_row.status, "activate")
        from_shadow = version_row.status == "shadow"

        # 1) 门槛仍有效（§5.3；四来源都需要）
        gate = await self._repo.fetch_latest_replay_gate(version_row.id)
        gate_valid, expires_at, gate_unmet = _gate_progress(gate, now, self._settings)
        if gate_unmet == "gate.expired":
            raise GateExpired(
                "回放门槛已过期，需重跑门槛后再启用",
                detail={
                    "reason_code": "gate.expired",
                    "gate_expires_at": expires_at.isoformat() if expires_at else None,
                },
            )
        if not gate_valid:
            raise StateConflict(
                "回放门槛未通过，不能启用",
                detail={"unmet": [gate_unmet or "gate.missing"]},
            )

        # 2) 影子资格（§5.4 四项）：仅从 shadow 启用的版本需要；standby/paused/auto_stopped
        #    是已启用过的版本回到 active，不重新要求影子资格。
        observation = await self._repo.fetch_shadow_observation(version_row.id)
        if from_shadow:
            unmet = _shadow_unmet(
                observation,
                min_seconds=int(self._settings.strategy_shadow_min_seconds),
                min_evals=int(self._settings.strategy_shadow_min_evals),
            )
            if unmet:
                raise StateConflict(
                    "影子观察未达资格，不能启用",
                    detail={"unmet": unmet},
                )

        # 3) 总闸（§5.5 第 2–4 层；第 1 层已由 _ensure_feature_enabled 检查）
        blocked: list[str] = []
        if await self._facts.kill_switch_enabled():
            blocked.append("kill_switch")
        switch = await self._repo.get_account_switch(rule.account_id)
        if switch is not None and switch.enabled:
            blocked.append("account_switch")
        agent = (
            await self._facts.agent_snapshot(rule.agent_id)
            if rule.agent_id is not None
            else None
        )
        if agent is None:
            blocked.append("agent_missing")
        elif agent.get("deleted_at") is not None:
            blocked.append("agent_deleted")
        elif str(agent.get("status") or "") != "active":
            blocked.append("agent_inactive")
        elif not bool(agent.get("autoexec_enabled")):
            blocked.append("autoexec_disabled")
        if blocked:
            raise SwitchBlocked(
                f"总闸阻断启用：{'/'.join(blocked)}",
                detail={"blocked": blocked, "unmet": blocked},
            )

        # 4) 试验预算 active 且 binding 一致（§5.5 第 5 层；账户/agent/打法版本全部对齐）
        budget_id = version_row.trial_budget_id
        budget = await self._facts.budget_snapshot(budget_id) if budget_id is not None else None
        if budget is None:
            raise StateConflict(
                "绑定的试验预算不存在，不能启用",
                detail={"unmet": ["budget.not_found"]},
            )
        budget_unmet: list[str] = []
        if budget.get("status") != "active":
            budget_unmet.append("budget.inactive")
        if (
            budget.get("account_id") != rule.account_id
            or budget.get("agent_id") != rule.agent_id
            or budget.get("playbook_key") != version_row.playbook_key
            or int(budget.get("playbook_version") or 0) != int(version_row.playbook_version or 0)
        ):
            budget_unmet.append("budget.mismatch")
        if budget_unmet:
            raise StateConflict(
                "试验预算不可用，不能启用",
                detail={"unmet": budget_unmet, "budget_id": budget_id},
            )

        # 5) 全局上限：同规则已有 active 版本会在激活时降级为 standby，不占净新增名额。
        max_active = int(self._settings.strategy_max_active_versions)
        if await self._repo.count_active_versions(exclude_rule_id=rule.id) >= max_active:
            raise StateConflict(
                f"已达启用版本上限 {max_active}",
                detail={"unmet": ["activate.max_active_versions"], "max_active_versions": max_active},
            )

        updated = await self._repo.activate_version(version_id=version_row.id, now=now)
        return ok(
            {
                "rule_id": rule.id,
                "rule_key": rule.rule_key,
                "version_id": updated.id,
                "version": updated.version,
                "status": updated.status,
                "activated_at": updated.activated_at.isoformat() if updated.activated_at else None,
                "gate_expires_at": expires_at.isoformat() if expires_at else None,
                "shadow": (
                    observation.to_payload(
                        min_covered_seconds=int(self._settings.strategy_shadow_min_seconds),
                        min_evaluations=int(self._settings.strategy_shadow_min_evals),
                        gate_valid=gate_valid,
                        gate_expires_at=expires_at,
                        now=now,
                    )
                    if observation is not None
                    else None
                ),
            },
            evidence=SHADOW_EVIDENCE,
            as_of=now,
        )


class ListSignals:
    """#18：信号列表（按可见性过滤）。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        status: str | None = None,
        mode: str | None = None,
        code: str | None = None,
        trade_date: Any = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None or not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        lim, off = _validate_pagination(limit, offset)
        if status is not None and status not in VALID_SIGNAL_STATUSES:
            raise InvalidArgument(
                f"status 取 {'/'.join(sorted(VALID_SIGNAL_STATUSES))}",
                code="strategy.signal.invalid_filter",
                detail={"field": "status"},
            )
        if mode is not None and mode not in VALID_SIGNAL_MODES:
            raise InvalidArgument(
                "mode 取 live/shadow",
                code="strategy.signal.invalid_filter",
                detail={"field": "mode"},
            )
        day: date | None = _parse_signal_date(trade_date)
        code_filter = code.strip().upper() if isinstance(code, str) and code.strip() else None
        items, total = await self._repo.list_signals(
            version_id=version_row.id,
            status=status,
            mode=mode,
            code=code_filter,
            trade_date=day,
            limit=lim,
            offset=off,
        )
        return ok(
            {
                "rule_id": rule.id,
                "version": version_row.version,
                "items": [item.to_payload() for item in items],
                "total": total,
                "limit": lim,
                "offset": off,
            },
            evidence=SIGNAL_EVIDENCE,
            as_of=now,
        )


__all__ = [
    "SHADOW_EVIDENCE",
    "SIGNAL_EVIDENCE",
    "ActivateRule",
    "EnterShadow",
    "GetShadow",
    "ListSignals",
]
