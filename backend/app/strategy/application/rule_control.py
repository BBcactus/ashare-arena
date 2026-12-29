"""策略规则控制用例（S3 #14–#17：pause / resume / retire / strategy-health）。

契约见 `docs/design/intraday-strategy-execution.md` §5.2（#8–#10）、§5.6、§7.5、§9.1。

- `PauseRule`：`active/standby → paused`，同规则 active/standby 一起暂停（drain-only，
  默认不撤在途 BUY；`cancel_open_buys=true` 才 best-effort 撤）。
- `ResumeRule`：`paused/standby/auto_stopped → active`（同规则已有其它 active 时回
  `standby`）；需重新满足门槛有效、总闸允许、预算 active 且绑定一致与全局上限。
- `RetireRule`：任意非 `retired → retired`（单版本或整规则），不可逆；同 auto_stop 的撤离
  步骤（best-effort 撤未成交 BUY + 成交前守卫拒 BUY）。
- `GetStrategyHealth`：#17 只读健康快照 `{fact,gap,evidence,as_of}`（不新增事件/唤醒）。

权限（§9.3）：owner / agent 仅自己可见范围；admin 对规则写一律 403
`strategy.admin_readonly`，但**紧急暂停 / 退役**允许（`resume` 不允许）。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any

from app.core.config import Settings
from app.core.config import settings as app_settings
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rule_lifecycle import _WriteAuth
from app.strategy.application.rule_shadow import _ensure_feature_enabled, _gate_progress
from app.strategy.application.rules import (
    RuleFactsPort,
    RuleRepositoryPort,
    can_view_rule,
    require_rule_viewer,
    utcnow,
)
from app.strategy.domain.errors import (
    GateExpired,
    RuleAdminReadonly,
    RuleInvalidKey,
    RuleNotFound,
    RuleVersionNotFound,
    StateConflict,
    SwitchBlocked,
)
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_features import FEATURE_CATALOG_VERSION
from app.strategy.domain.rule_state import next_status

logger = logging.getLogger(__name__)

CONTROL_EVIDENCE = (
    "strategy_rule_control: /api/v1/strategy/rules (pause/resume/retire) & "
    "/api/v1/strategy/strategy-health"
)
PAUSEABLE_STATUSES = frozenset({"active", "standby"})
RESUMEABLE_STATUSES = frozenset({"paused", "standby", "auto_stopped"})
MAX_REASON_LENGTH = 500

CancelOpenBuysFn = Callable[..., Awaitable[list[int]]]
RuntimeProvider = Callable[[], Mapping[str, Any]]


async def _authorize_control(
    facts: RuleFactsPort,
    rule: StrategyRule,
    viewer: JournalViewer,
    *,
    admin_allowed: bool,
) -> None:
    """写权限：admin 仅紧急 pause/retire 放行；其余走 `_WriteAuth`（403/404 口径）。"""
    require_rule_viewer(viewer)
    if viewer.kind == "admin":
        if admin_allowed:
            return
        raise RuleAdminReadonly(
            "管理员对策略规则只读，不能执行该操作",
            detail={"rule_id": rule.id, "rule_key": rule.rule_key},
        )
    await _WriteAuth(facts).check(rule, viewer)


def _clean_reason(reason: Any) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise RuleInvalidKey("reason 必须是字符串", detail={"field": "reason"})
    text = reason.strip()
    if len(text) > MAX_REASON_LENGTH:
        raise RuleInvalidKey(
            f"reason 不能超过 {MAX_REASON_LENGTH} 字", detail={"field": "reason"}
        )
    return text or None


async def _cancel_versions_best_effort(
    *,
    cancel_open_buys: CancelOpenBuysFn | None,
    rule: StrategyRule,
    versions: Sequence[StrategyRuleVersion],
    now: Any,
    reason_prefix: str,
) -> tuple[dict[str, int], list[str], list[dict[str, Any]]]:
    """逐版本 best-effort 撤未成交 BUY；失败只记 `gap` 与 WARNING，不阻塞状态落库。"""
    cancelled: dict[str, int] = {}
    gaps: list[str] = []
    failures: list[dict[str, Any]] = []
    if cancel_open_buys is None:
        if versions:
            gaps.append("策略执行守卫未装配：未撤销未成交 BUY（状态已落库，成交前守卫仍拒新开仓）")
        return cancelled, gaps, failures
    for version in versions:
        reason = f"策略规则 {rule.rule_key} v{version.version} {reason_prefix}"
        try:
            ids = await cancel_open_buys(
                account_id=rule.account_id,
                strategy_version_id=version.id,
                now=now,
                reason=reason,
            )
            cancelled[str(version.version)] = len(ids or [])
        except Exception as exc:
            logger.warning(
                "strategy.rule.control_cancel_failed rule_id=%s rule_key=%s version=%s reason=%s error=%s",
                rule.id,
                rule.rule_key,
                version.version,
                reason_prefix,
                exc,
                exc_info=True,
            )
            failures.append(
                {
                    "version": version.version,
                    "error": str(exc)[:200],
                }
            )
            gaps.append(f"v{version.version} 撤销未成交 BUY 失败：{str(exc)[:120]}")
    return cancelled, gaps, failures


class PauseRule:
    """#14 暂停（§5.2 #8）：`active/standby → paused`（同规则一起），可选撤未成交 BUY。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
        cancel_open_buys: CancelOpenBuysFn | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings
        self._cancel_open_buys = cancel_open_buys

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        cancel_open_buys: bool = False,
        reason: str | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        _ensure_feature_enabled(self._settings)
        cleaned_reason = _clean_reason(reason)
        now = utcnow()
        # 锁序统一 rule → （advisory）→ version，避免并发 pause/resume/activate/auto_stop 死锁
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在", detail={"rule_id": rule_id})
        await _authorize_control(self._facts, rule, viewer, admin_allowed=True)
        target = await self._repo.fetch_version(rule_id, version, for_update=True)
        if target is None:
            raise RuleVersionNotFound(
                f"策略规则 {rule_id} 版本 {version} 不存在",
                detail={"rule_id": rule_id, "version": version},
            )
        # 非 active/standby（draft/validated/shadow/paused/retired）→ 409 state.invalid_transition
        next_status(target.status, "pause")

        versions = await self._repo.list_versions(rule_id)
        target_ids: list[int] = []
        for item in versions:
            if (
                item.status in PAUSEABLE_STATUSES or item.id == target.id
            ) and item.id not in target_ids:
                target_ids.append(item.id)
        paused = await self._repo.pause_versions(
            rule_id=rule.id, version_ids=target_ids, now=now
        )
        gaps: list[str] = []
        cancelled: dict[str, int] = {}
        failures: list[dict[str, Any]] = []
        if cancel_open_buys:
            cancelled, gaps, failures = await _cancel_versions_best_effort(
                cancel_open_buys=self._cancel_open_buys,
                rule=rule,
                versions=paused,
                now=now,
                reason_prefix="人工暂停撤单",
            )
        paused_by_id = {item.id: item for item in paused}
        target_after = paused_by_id.get(target.id, target)
        fact: dict[str, Any] = {
            "rule_id": rule.id,
            "rule_key": rule.rule_key,
            "version": target.version,
            "version_id": target.id,
            "status": target_after.status,
            "paused_versions": [
                {
                    "version_id": item.id,
                    "version": item.version,
                    "status": item.status,
                    "paused_at": item.paused_at.isoformat() if item.paused_at else None,
                }
                for item in paused
            ],
            "cancel_open_buys": bool(cancel_open_buys),
            "cancelled_orders": cancelled,
            "reason": cleaned_reason,
        }
        if failures:
            fact["cancel_failures"] = failures
        return ToolResult(
            fact=fact,
            gap="; ".join(gaps) if gaps else None,
            evidence=CONTROL_EVIDENCE,
            as_of=now,
        )


class ResumeRule:
    """#15 恢复（§5.2 #9）：`paused/standby/auto_stopped → active`（或回 `standby`）。

    门槛仍有效 + 总闸允许 + 预算 active 且绑定一致 + 全局 active 上限（同规则已有其它
    active 时本版本回 `standby`，不占净新增名额）。
    """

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
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        reason: str | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        _ensure_feature_enabled(self._settings)
        cleaned_reason = _clean_reason(reason)
        now = utcnow()
        # 锁序 rule 行 FOR UPDATE → 全局 active 上限 advisory lock → version 行
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在", detail={"rule_id": rule_id})
        await _authorize_control(self._facts, rule, viewer, admin_allowed=False)
        acquire_limit = getattr(self._repo, "acquire_active_limit_lock", None)
        if callable(acquire_limit):
            await acquire_limit()
        row = await self._repo.fetch_version(rule_id, version, for_update=True)
        if row is None:
            raise RuleVersionNotFound(
                f"策略规则 {rule_id} 版本 {version} 不存在",
                detail={"rule_id": rule_id, "version": version},
            )
        if row.status not in RESUMEABLE_STATUSES:
            next_status(row.status, "resume")

        # 1) 门槛仍有效（§5.3：恢复前必须通过且仍在有效期内）
        gate = await self._repo.fetch_latest_replay_gate(row.id)
        gate_valid, expires_at, gate_unmet = _gate_progress(gate, now, self._settings)
        if gate_unmet == "gate.expired":
            raise GateExpired(
                "回放门槛已过期，需重跑门槛后再恢复",
                detail={
                    "reason_code": "gate.expired",
                    "gate_expires_at": expires_at.isoformat() if expires_at else None,
                },
            )
        if not gate_valid:
            raise StateConflict(
                "回放门槛未通过或不存在，不能恢复",
                detail={"unmet": [gate_unmet or "gate.missing"]},
            )

        # 2) 总闸（§5.5 第 2–4 层）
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
                f"总闸阻断恢复：{'/'.join(blocked)}",
                detail={"blocked": blocked, "unmet": blocked},
            )

        # 3) 试验预算 active 且绑定一致（§5.5 第 5 层）
        budget_id = row.trial_budget_id
        budget = (
            await self._facts.budget_snapshot(budget_id)
            if budget_id is not None
            else None
        )
        if budget is None:
            raise StateConflict(
                "绑定的试验预算不存在，不能恢复",
                detail={"unmet": ["budget.not_found"]},
            )
        budget_unmet: list[str] = []
        if budget.get("status") != "active":
            budget_unmet.append("budget.inactive")
        if (
            budget.get("account_id") != rule.account_id
            or budget.get("agent_id") != rule.agent_id
            or budget.get("playbook_key") != row.playbook_key
            or int(budget.get("playbook_version") or 0)
            != int(row.playbook_version or 0)
        ):
            budget_unmet.append("budget.mismatch")
        if budget_unmet:
            raise StateConflict(
                "试验预算不可用，不能恢复",
                detail={"unmet": budget_unmet, "budget_id": budget_id},
            )

        # 4) 全局 active 上限：同规则已有其它 active 时本版本回 standby，不占净新增名额
        versions = await self._repo.list_versions(rule_id)
        other_active = [
            item
            for item in versions
            if item.status == "active" and item.id != row.id
        ]
        if not other_active:
            active_count = await self._repo.count_active_versions(
                exclude_rule_id=rule.id
            )
            if active_count >= int(self._settings.strategy_max_active_versions):
                raise StateConflict(
                    "活跃策略版本数已达上限，不能恢复",
                    detail={
                        "unmet": ["resume.max_active_versions"],
                        "active_versions": active_count,
                        "limit": int(self._settings.strategy_max_active_versions),
                    },
                )

        resumed = await self._repo.resume_version(version_id=row.id, now=now)
        fact: dict[str, Any] = {
            "rule_id": rule.id,
            "rule_key": rule.rule_key,
            "version": row.version,
            "version_id": row.id,
            "status": resumed.status,
            "activated_at": resumed.activated_at.isoformat()
            if resumed.activated_at
            else None,
            "gate_expires_at": expires_at.isoformat() if expires_at else None,
            "standby": resumed.status == "standby",
            "reason": cleaned_reason,
        }
        return ok(fact, evidence=CONTROL_EVIDENCE, as_of=now)


class RetireRule:
    """#16 退役（§5.2 #10）：任意非 `retired → retired`（单版本或整规则），不可逆。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
        cancel_open_buys: CancelOpenBuysFn | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings
        self._cancel_open_buys = cancel_open_buys

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int | None = None,
        confirm: bool = False,
        reason: str | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        _ensure_feature_enabled(self._settings)
        if confirm is not True:
            raise InvalidArgument(
                "退役为不可逆终态，需显式 confirm=true",
                code="strategy.rule.confirm_required",
                detail={"field": "confirm"},
            )
        cleaned_reason = _clean_reason(reason)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在", detail={"rule_id": rule_id})
        await _authorize_control(self._facts, rule, viewer, admin_allowed=True)
        if version is None:
            # 整规则退役：已 retired（无未退役版本）再次整规则退役 → 409，不重复写审计
            next_status(rule.status, "retire")
        if version is not None:
            target = await self._repo.fetch_version(rule_id, version, for_update=True)
            if target is None:
                raise RuleVersionNotFound(
                    f"策略规则 {rule_id} 版本 {version} 不存在",
                    detail={"rule_id": rule_id, "version": version},
                )
            next_status(target.status, "retire")

        updated_rule, retired = await self._repo.retire_versions(
            rule_id=rule.id, version=version, now=now
        )
        cancelled, gaps, failures = await _cancel_versions_best_effort(
            cancel_open_buys=self._cancel_open_buys,
            rule=rule,
            versions=retired,
            now=now,
            reason_prefix="退役撤离",
        )
        fact: dict[str, Any] = {
            "rule_id": updated_rule.id,
            "rule_key": updated_rule.rule_key,
            "rule_status": updated_rule.status,
            "scope": "version" if version is not None else "rule",
            "version": version,
            "retired_versions": [
                {
                    "version_id": item.id,
                    "version": item.version,
                    "status": item.status,
                    "retired_at": item.retired_at.isoformat()
                    if item.retired_at
                    else None,
                }
                for item in retired
            ],
            "cancelled_orders": cancelled,
            "reason": cleaned_reason,
        }
        if failures:
            fact["cancel_failures"] = failures
        return ToolResult(
            fact=fact,
            gap="; ".join(gaps) if gaps else None,
            evidence=CONTROL_EVIDENCE,
            as_of=now,
        )


class GetStrategyHealth:
    """#17 只读健康快照（§7.5）：不产生写操作、不唤醒模型、不新增事件。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
        runtime: RuntimeProvider | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings
        self._runtime = runtime

    async def execute(self, viewer: JournalViewer) -> ToolResult:
        require_rule_viewer(viewer)
        settings = self._settings
        now = utcnow()
        enabled = bool(settings.strategy_rules_enabled)
        gaps: list[str] = []
        if not enabled:
            gaps.append("strategy_rules_enabled=false：runner 未注册、自动评估停止")
        if enabled and not settings.quote_stream_enabled:
            gaps.append(
                "配置不一致：strategy_rules_enabled=true 但 quote_stream_enabled=false（评估不会运行）"
            )

        # 可见范围：owner/admin 全局计数；agent 仅自己可见版本（含已停用/退役，供孤儿持仓统计）
        versions = await self._repo.list_all_versions()
        visible_ids: list[int] = []
        for rule, version in versions:
            if await can_view_rule(rule, viewer, self._facts):
                visible_ids.append(version.id)
        scoped: list[int] | None = visible_ids if viewer.kind == "agent" else None

        visible_id_set = set(visible_ids)
        active_versions = (
            len(
                [
                    version
                    for _rule, version in versions
                    if version.status == "active" and version.id in visible_id_set
                ]
            )
            if scoped is not None
            else await self._repo.count_active_versions()
        )
        shadow_versions = await self._repo.count_shadow_versions(version_ids=scoped)
        claimed_stale = await self._repo.count_claimed_stale(
            before=now - timedelta(seconds=float(settings.strategy_claim_timeout_seconds)),
            version_ids=scoped,
        )
        auto_stopped_24h = await self._repo.count_auto_stopped_since(
            now - timedelta(hours=24), version_ids=scoped
        )
        expired_gates = await self._repo.count_expired_gates(
            now=now,
            valid_days=int(settings.strategy_gate_valid_days),
            version_ids=scoped,
        )
        orphans = await self._repo.list_orphan_positions(version_ids=scoped)
        kill_switch = await self._facts.kill_switch_enabled()
        if viewer.kind == "agent":
            account_ids = await self._facts.accessible_account_ids(
                viewer_kind="agent", agent_id=viewer.agent_id, user_id=None
            )
            switches = await self._repo.list_account_switches(account_ids)
        else:
            switches = await self._repo.list_account_switches(None)
        account_switches_on = sum(1 for item in switches if item.enabled)

        runtime: Mapping[str, Any] = {}
        if self._runtime is not None:
            try:
                runtime = dict(self._runtime() or {})
            except Exception:
                logger.warning("strategy.rule.health_runtime_failed", exc_info=True)
                gaps.append("runner 运行态不可读")
        ring_available = runtime.get("ring_available")
        last_tick_at = runtime.get("last_tick_at")
        last_tick_ms = runtime.get("last_tick_ms")
        if enabled and last_tick_at is None:
            gaps.append("runner 尚未完成一拍（刚启动或未接线）")
        elif enabled and runtime.get("last_status") in (
            "quote_stream_disabled",
            "ring_unavailable",
        ):
            gaps.append(f"runner 最近一拍跳过：{runtime.get('last_status')}")
        if ring_available is None and self._runtime is None:
            gaps.append("未装配 runner 运行态（health 不读行情环）")

        fact: dict[str, Any] = {
            "enabled": enabled,
            "ring_available": ring_available,
            "last_tick_at": last_tick_at,
            "last_tick_ms": last_tick_ms,
            "active_versions": int(active_versions),
            "shadow_versions": int(shadow_versions),
            "claimed_stale": int(claimed_stale),
            "auto_stopped_24h": int(auto_stopped_24h),
            "expired_gates": int(expired_gates),
            "kill_switch": bool(kill_switch),
            "account_switches_on": int(account_switches_on),
            "orphan_positions": len(orphans),
            "feature_catalog_version": FEATURE_CATALOG_VERSION,
        }
        return ToolResult(
            fact=fact,
            gap="; ".join(gaps) if gaps else None,
            evidence=CONTROL_EVIDENCE,
            as_of=now,
        )


__all__ = [
    "CONTROL_EVIDENCE",
    "PAUSEABLE_STATUSES",
    "RESUMEABLE_STATUSES",
    "CancelOpenBuysFn",
    "GetStrategyHealth",
    "PauseRule",
    "ResumeRule",
    "RetireRule",
]
