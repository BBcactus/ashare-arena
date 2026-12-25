"""策略规则读用例与端口（item 637 S1，`docs/design/intraday-strategy-execution.md`）。

纯应用层：只依赖领域与共享内核，不 import 框架/ORM。写用例在
`rule_lifecycle.py`，与本模块共用端口和可见性口径。

可见性（§9.3，与 635 `trial_budgets` 同一 `_journal_viewer` 口径）：
- `admin`：全部（只读规则，可写账户开关）；
- `owner`：`rule.user_id == viewer.user_id` 或 `account_owned_by_user`；
- `agent`：`rule.agent_id == viewer.agent_id`；
不可见一律 `RuleNotFound` 404，不泄露存在性。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from app.core.config import settings as app_settings
from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.domain.errors import RuleNotFound
from app.strategy.domain.rule import StrategyAccountSwitch, StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_gate import (
    StrategyCodeState,
    StrategyDailyState,
    StrategyReplayGate,
    StrategyShadowObservation,
    StrategySignal,
)
from app.strategy.domain.rule_state import STATUSES

RULE_EVIDENCE = "strategy_rule: /api/v1/strategy/rules"
ACCOUNT_SWITCH_EVIDENCE = "strategy_account_switch: /api/v1/strategy/account-switches"
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200


def utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def require_rule_viewer(viewer: JournalViewer) -> None:
    """调用者必须携带足够身份字段；缺字段 fail-closed。"""
    if viewer.kind == "admin":
        return
    if viewer.kind == "agent" and viewer.agent_id is not None:
        return
    if viewer.kind == "owner" and viewer.user_id is not None:
        return
    raise Forbidden("调用者身份不完整，无法访问策略规则", code="strategy.rule.forbidden")


class RuleRepositoryPort(Protocol):
    async def fetch_rule(self, rule_id: int, *, for_update: bool = False) -> StrategyRule | None: ...

    async def fetch_version(
        self, rule_id: int, version: int, *, for_update: bool = False
    ) -> StrategyRuleVersion | None: ...

    async def list_versions(self, rule_id: int) -> list[StrategyRuleVersion]: ...

    async def current_versions(
        self, rule_ids: list[int]
    ) -> dict[int, StrategyRuleVersion]: ...

    async def list_rules(
        self,
        *,
        account_ids: list[UUID] | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[StrategyRule], int]: ...

    async def insert_rule_with_v1(
        self,
        *,
        rule_key: str,
        name: str,
        account_id: UUID,
        agent_id: UUID,
        user_id: UUID | None,
        created_by_type: str,
        created_by_actor_id: str,
        spec: dict[str, Any] | None,
        spec_hash: str | None,
        now: datetime,
    ) -> tuple[StrategyRule, StrategyRuleVersion]: ...

    async def insert_version(
        self,
        *,
        rule_id: int,
        version: int,
        spec: dict[str, Any] | None,
        spec_hash: str | None,
        now: datetime,
    ) -> StrategyRuleVersion: ...

    async def update_version_draft(
        self,
        *,
        version_id: int,
        spec: dict[str, Any] | None,
        spec_hash: str | None,
        now: datetime,
    ) -> StrategyRuleVersion: ...

    async def mark_version_validated(
        self,
        *,
        version_id: int,
        spec: dict[str, Any],
        spec_hash: str,
        report: dict[str, Any],
        trial_budget_id: int,
        playbook_key: str,
        playbook_version: int,
        now: datetime,
    ) -> StrategyRuleVersion: ...

    async def record_validation_failure(
        self, *, version_id: int, report: dict[str, Any], now: datetime
    ) -> StrategyRuleVersion: ...

    async def update_rule_mirror(self, rule_id: int, *, now: datetime) -> StrategyRule: ...

    async def get_account_switch(self, account_id: UUID) -> StrategyAccountSwitch | None: ...

    async def list_account_switches(
        self, account_ids: list[UUID] | None
    ) -> list[StrategyAccountSwitch]: ...

    async def upsert_account_switch(
        self,
        account_id: UUID,
        *,
        enabled: bool,
        reason: str | None,
        by_type: str,
        by_actor_id: str,
        now: datetime,
    ) -> tuple[StrategyAccountSwitch, bool]: ...

    # ---------------------------------------------------------------- S2：门槛/影子/信号/状态

    async def insert_replay_gate(
        self,
        *,
        rule_id: int,
        version_id: int,
        account_id: UUID,
        spec_hash: str,
        engine_version: str,
        conclusion_allowed: bool,
        exit_count: int,
        trading_days: int,
        missing_data_ratio: Decimal | None,
        reason_code: str | None,
        data_fingerprint: str | None,
        request: Mapping[str, Any],
        summary: Mapping[str, Any],
        warnings: list[Any],
        as_of: datetime | None,
        created_by_actor: str,
        now: datetime,
    ) -> StrategyReplayGate: ...

    async def fetch_latest_replay_gate(self, version_id: int) -> StrategyReplayGate | None: ...

    async def acquire_version_gate_lock(self, version_id: int) -> None:
        """同版本门槛执行串行化（PG advisory xact lock，随事务提交/回滚释放）。"""
        ...

    async def record_replay_gate_result(
        self, *, version_id: int, gate_id: int, passed: bool, now: datetime
    ) -> StrategyRuleVersion: ...

    async def enter_shadow_version(
        self, *, version_id: int, now: datetime
    ) -> StrategyRuleVersion: ...

    async def activate_version(
        self, *, version_id: int, now: datetime
    ) -> StrategyRuleVersion: ...

    async def count_active_versions(self, *, exclude_rule_id: int | None = None) -> int: ...

    async def fetch_shadow_observation(
        self, version_id: int
    ) -> StrategyShadowObservation | None: ...

    async def start_shadow_observation(
        self, *, rule_id: int, version_id: int, now: datetime
    ) -> StrategyShadowObservation: ...

    async def update_shadow_observation(
        self,
        *,
        version_id: int,
        covered_seconds: int,
        evaluations: int,
        triggers: int,
        triggers_today: int,
        trade_date: date | None,
        gaps_count: int,
        invariant_errors: int,
        qualified_at: datetime | None,
        last_eval_at: datetime | None,
        last_code_tick_at: datetime | None,
        now: datetime,
    ) -> StrategyShadowObservation: ...

    async def list_shadow_versions(
        self,
    ) -> list[tuple[StrategyRule, StrategyRuleVersion]]: ...

    async def insert_shadow_signal(
        self,
        *,
        version_id: int,
        rule_id: int,
        account_id: UUID,
        code: str,
        trade_date: date,
        fire_seq: int,
        leg: str,
        idempotency_key: str,
        ref_price: Decimal | None,
        features: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        as_of: datetime,
        now: datetime,
    ) -> StrategySignal | None: ...

    async def count_signals_for_day(
        self, *, version_id: int, trade_date: date, mode: str
    ) -> int: ...

    async def list_signals(
        self,
        *,
        version_id: int,
        status: str | None,
        mode: str | None,
        code: str | None,
        trade_date: date | None,
        limit: int,
        offset: int,
    ) -> tuple[list[StrategySignal], int]: ...

    async def fetch_code_state(
        self, version_id: int, code: str
    ) -> StrategyCodeState | None: ...

    async def list_code_states(self, version_id: int) -> dict[str, StrategyCodeState]: ...

    async def record_shadow_trigger(
        self, *, version_id: int, code: str, trade_date: date, now: datetime
    ) -> int: ...

    async def fetch_daily_state(
        self, version_id: int, trade_date: date
    ) -> StrategyDailyState | None: ...
    async def fetch_signal_for_version(
        self, signal_id: int, version_id: int
    ) -> StrategySignal | None: ...

    async def list_signal_stats(
        self, *, version_id: int, start_date: date | None, end_date: date | None
    ) -> list[dict[str, Any]]: ...

    async def list_fill_stats(
        self, *, version_id: int, start_date: date | None, end_date: date | None
    ) -> list[dict[str, Any]]: ...

    async def list_daily_states(
        self, *, version_id: int, start_date: date | None, end_date: date | None
    ) -> list[StrategyDailyState]: ...

    async def list_skip_stats_range(
        self, *, version_id: int, start_date: date | None, end_date: date | None
    ) -> list[dict[str, Any]]: ...

    async def stats_date_bounds(
        self, *, version_id: int
    ) -> tuple[date | None, date | None]: ...

    async def list_active_version_numbers(
        self, *, rule_ids: Sequence[int]
    ) -> dict[int, list[int]]: ...

    async def list_shadow_observations_by_versions(
        self, *, version_ids: Sequence[int]
    ) -> dict[int, StrategyShadowObservation]: ...

    async def list_last_signal_at(
        self, *, rule_ids: Sequence[int]
    ) -> dict[int, datetime]: ...


    async def upsert_daily_state(
        self,
        *,
        version_id: int,
        trade_date: date,
        entries: int,
        orders: int,
        rejects_autostop: int,
        rejects_other: int,
        evaluations: int,
        evaluated_codes: int,
        gap_ticks: int,
        shadow_evals: int,
        shadow_triggers: int,
        duration_ms_total: int,
        duration_ms_max: int,
        last_run_at: datetime | None,
        now: datetime,
    ) -> StrategyDailyState: ...

    async def add_skip_stat(
        self,
        *,
        version_id: int,
        trade_date: date,
        reason: str,
        count: int,
        first_at: datetime,
        last_at: datetime,
        sample: Mapping[str, Any] | None,
        now: datetime,
    ) -> None: ...

    async def list_skip_stats(
        self, version_id: int, trade_date: date | None = None
    ) -> list[dict[str, Any]]: ...

    # ---------------------------------------------------------------- S3：控制/健康/实盘

    async def pause_versions(
        self, *, rule_id: int, version_ids: Sequence[int], now: datetime
    ) -> list[StrategyRuleVersion]: ...

    async def resume_version(
        self, *, version_id: int, now: datetime
    ) -> StrategyRuleVersion: ...

    async def retire_versions(
        self, *, rule_id: int, version: int | None, now: datetime
    ) -> tuple[StrategyRule, list[StrategyRuleVersion]]: ...

    async def list_active_versions(
        self,
    ) -> list[tuple[StrategyRule, StrategyRuleVersion]]: ...

    async def list_evaluation_versions(
        self,
    ) -> list[tuple[StrategyRule, StrategyRuleVersion]]: ...

    async def list_all_versions(
        self,
    ) -> list[tuple[StrategyRule, StrategyRuleVersion]]: ...

    async def count_shadow_versions(
        self, *, version_ids: Sequence[int] | None = None
    ) -> int: ...

    async def count_claimed_stale(
        self, *, before: datetime, version_ids: Sequence[int] | None = None
    ) -> int: ...

    async def count_auto_stopped_since(
        self, since: datetime, *, version_ids: Sequence[int] | None = None
    ) -> int: ...

    async def count_expired_gates(
        self,
        *,
        now: datetime,
        valid_days: int,
        version_ids: Sequence[int] | None = None,
    ) -> int: ...

    async def list_orphan_positions(
        self, *, version_ids: Sequence[int] | None = None
    ) -> list[dict[str, Any]]: ...


class RuleFactsPort(Protocol):
    async def account_snapshot(self, account_id: UUID) -> dict[str, Any] | None: ...

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool: ...

    async def account_owned_by_user(self, account_id: UUID, user_id: UUID) -> bool: ...

    async def account_agent_ids(self, account_id: UUID) -> list[UUID]: ...

    async def agent_snapshot(self, agent_id: UUID) -> dict[str, Any] | None: ...

    async def agent_bound_to_account(self, account_id: UUID, agent_id: UUID) -> bool: ...

    async def accessible_account_ids(
        self,
        *,
        viewer_kind: str,
        agent_id: UUID | None,
        user_id: UUID | None,
    ) -> list[UUID] | None: ...

    async def all_account_ids(self) -> list[UUID]: ...

    async def account_names(self, account_ids: list[UUID]) -> dict[UUID, str]: ...

    async def budget_snapshot(self, budget_id: int) -> dict[str, Any] | None: ...

    async def playbook_version_exists(self, playbook_key: str, version: int) -> bool: ...

    async def account_rules(self, account_id: UUID) -> dict[str, Any] | None: ...

    async def kill_switch_enabled(self) -> bool: ...


async def can_view_rule(
    rule: StrategyRule, viewer: JournalViewer, facts: RuleFactsPort
) -> bool:
    if viewer.kind == "admin":
        return True
    if viewer.kind == "agent":
        return viewer.agent_id is not None and rule.agent_id == viewer.agent_id
    if viewer.kind == "owner":
        if viewer.user_id is None:
            return False
        if rule.user_id == viewer.user_id:
            return True
        return await facts.account_owned_by_user(rule.account_id, viewer.user_id)
    return False


def rule_detail_payload(
    rule: StrategyRule,
    *,
    current_version: StrategyRuleVersion | None,
    versions: list[StrategyRuleVersion],
    replay_gate: dict[str, Any] | None = None,
    shadow: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """详情响应：版本摘要 + 当前版本最新门槛/影子进度（S2 落表）+ auto_stop_reason。"""
    ordered = sorted(versions, key=lambda item: item.version, reverse=True)
    return {
        "rule": rule.to_payload(),
        "version": current_version.to_payload() if current_version is not None else None,
        "versions": [item.summary_payload() for item in ordered],
        "current_version": rule.current_version,
        "auto_stop_reason": (
            current_version.auto_stop_reason if current_version is not None else None
        ),
        "replay_gate": replay_gate,
        "shadow": shadow,
    }


def rule_list_item(
    rule: StrategyRule, current_version: StrategyRuleVersion | None
) -> dict[str, Any]:
    item = rule.to_payload()
    item.update(
        {
            "spec_hash": current_version.spec_hash if current_version is not None else None,
            "validated_at": (
                _iso(current_version.validated_at) if current_version is not None else None
            ),
            "auto_stop_reason": (
                current_version.auto_stop_reason if current_version is not None else None
            ),
            "trial_budget_id": (
                current_version.trial_budget_id if current_version is not None else None
            ),
            "playbook_key": (
                current_version.playbook_key if current_version is not None else None
            ),
            "playbook_version": (
                current_version.playbook_version if current_version is not None else None
            ),
        }
    )
    return item


def account_switch_item(
    account_id: UUID,
    switch: StrategyAccountSwitch | None,
    *,
    account_name: str | None,
) -> dict[str, Any]:
    if switch is None:
        return {
            "account_id": account_id,
            "account_name": account_name,
            "enabled": False,
            "reason": None,
            "by_type": None,
            "by_actor_id": None,
            "updated_at": None,
        }
    return switch.to_payload(account_name=account_name)


def _validate_pagination(limit: int, offset: int) -> tuple[int, int]:
    try:
        lim = int(limit)
        off = int(offset)
    except (TypeError, ValueError) as exc:
        raise InvalidArgument(
            "limit/offset 需要整数", code="strategy.rule.invalid_pagination"
        ) from exc
    if lim < 1 or lim > MAX_LIST_LIMIT or off < 0:
        raise InvalidArgument(
            f"limit 取 1..{MAX_LIST_LIMIT}，offset ≥ 0",
            code="strategy.rule.invalid_pagination",
        )
    return lim, off


class GetRule:
    """#3 详情：可见即可读；不可见 404。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(self, viewer: JournalViewer, rule_id: int) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None or not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(
                "策略规则不存在或无权访问", detail={"rule_id": rule_id}
            )
        versions = await self._repo.list_versions(rule_id)
        current = next((v for v in versions if v.version == rule.current_version), None)
        replay_gate: dict[str, Any] | None = None
        shadow: dict[str, Any] | None = None
        if current is not None:
            from app.strategy.domain.rule_gate import gate_expires_at, gate_is_valid

            valid_days = int(app_settings.strategy_gate_valid_days)
            gate = await self._repo.fetch_latest_replay_gate(current.id)
            if gate is not None:
                replay_gate = gate.to_payload()
                replay_gate["gate_valid"] = bool(
                    gate.conclusion_allowed
                    and gate_is_valid(gate.created_at, now, valid_days)
                )
                replay_gate["gate_expires_at"] = gate_expires_at(
                    gate.created_at, valid_days
                ).isoformat()
            observation = await self._repo.fetch_shadow_observation(current.id)
            if observation is not None:
                gate_valid = bool(
                    gate is not None
                    and gate.conclusion_allowed
                    and gate_is_valid(gate.created_at, now, valid_days)
                )
                shadow = observation.to_payload(
                    min_covered_seconds=int(app_settings.strategy_shadow_min_seconds),
                    min_evaluations=int(app_settings.strategy_shadow_min_evals),
                    gate_valid=gate_valid,
                    gate_expires_at=(
                        gate_expires_at(gate.created_at, valid_days) if gate is not None else None
                    ),
                    now=now,
                )
        return ok(
            rule_detail_payload(
                rule,
                current_version=current,
                versions=versions,
                replay_gate=replay_gate,
                shadow=shadow,
            ),
            evidence=RULE_EVIDENCE,
            as_of=now,
        )


class ListRules:
    """#2 列表：按可见性过滤 + account_id/status 过滤 + 分页。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        account_id: UUID | None = None,
        status: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        lim, off = _validate_pagination(limit, offset)
        status_filter = status.strip() if isinstance(status, str) else None
        if status_filter == "":
            status_filter = None
        if status_filter is not None and status_filter not in STATUSES:
            raise InvalidArgument(
                "status 必须是 9 个规则状态之一",
                code="strategy.rule.invalid_status",
                detail={"status": status_filter, "allowed": list(STATUSES)},
            )

        accessible = await self._facts.accessible_account_ids(
            viewer_kind=viewer.kind,
            agent_id=viewer.agent_id,
            user_id=viewer.user_id,
        )
        account_ids: list[UUID] | None
        if accessible is None:
            account_ids = [account_id] if account_id is not None else None
        else:
            visible = set(accessible)
            if account_id is not None:
                account_ids = [account_id] if account_id in visible else []
            else:
                account_ids = list(accessible)

        if account_ids is not None and not account_ids:
            return ok(
                {"items": [], "total": 0, "limit": lim, "offset": off},
                evidence=RULE_EVIDENCE,
                as_of=now,
            )

        rules, total = await self._repo.list_rules(
            account_ids=account_ids,
            status=status_filter,
            limit=lim,
            offset=off,
        )
        rule_ids = [r.id for r in rules]
        versions = await self._repo.current_versions(rule_ids)
        active_map = await self._repo.list_active_version_numbers(rule_ids=rule_ids)
        version_ids = [v.id for v in versions.values()]
        shadow_map = await self._repo.list_shadow_observations_by_versions(
            version_ids=version_ids
        )
        last_signal_map = await self._repo.list_last_signal_at(rule_ids=rule_ids)
        items = []
        for rule in rules:
            current = versions.get(rule.id)
            item = rule_list_item(rule, current)
            observation = shadow_map.get(current.id) if current is not None else None
            item["active_versions"] = active_map.get(rule.id, [])
            item["shadow_progress"] = (
                None
                if observation is None
                else {
                    "covered_seconds": observation.covered_seconds,
                    "evaluations": observation.evaluations,
                    "triggers": observation.triggers,
                    "qualified": observation.qualified_at is not None,
                }
            )
            item["last_signal_at"] = _iso(last_signal_map.get(rule.id))
            items.append(item)
        return ok(
            {"items": items, "total": total, "limit": lim, "offset": off},
            evidence=RULE_EVIDENCE,
            as_of=now,
        )


class GetAccountSwitches:
    """#7 账户开关列表：可见账户逐账户返回（未设置过的显示默认关闭）。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(self, viewer: JournalViewer) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        accessible = await self._facts.accessible_account_ids(
            viewer_kind=viewer.kind,
            agent_id=viewer.agent_id,
            user_id=viewer.user_id,
        )
        if accessible is None:
            account_ids = await self._facts.all_account_ids()
            switches = await self._repo.list_account_switches(None)
        else:
            account_ids = list(accessible)
            switches = (
                await self._repo.list_account_switches(account_ids)
                if account_ids
                else []
            )
        account_ids = sorted(set(account_ids), key=str)
        names = await self._facts.account_names(account_ids) if account_ids else {}
        by_account = {item.account_id: item for item in switches}
        items = [
            account_switch_item(
                account_id,
                by_account.get(account_id),
                account_name=names.get(account_id),
            )
            for account_id in account_ids
        ]
        return ok(
            {"items": items, "total": len(items)},
            evidence=ACCOUNT_SWITCH_EVIDENCE,
            as_of=now,
        )


__all__ = [
    "ACCOUNT_SWITCH_EVIDENCE",
    "DEFAULT_LIST_LIMIT",
    "MAX_LIST_LIMIT",
    "RULE_EVIDENCE",
    "GetAccountSwitches",
    "GetRule",
    "ListRules",
    "RuleFactsPort",
    "RuleRepositoryPort",
    "account_switch_item",
    "can_view_rule",
    "require_rule_viewer",
    "rule_detail_payload",
    "rule_list_item",
    "utcnow",
]
