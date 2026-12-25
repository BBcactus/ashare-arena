"""策略规则仓储与只读事实（item 637 S1，`docs/design/intraday-strategy-execution.md`）。

- `SqlRuleRepository`：`strategy_rule` / `strategy_rule_version` / `strategy_account_switch`
  三表的读写。**不 commit**：由调用方（REST 路由审计后）统一提交，保证业务写与审计原子。
- `SqlRuleFacts`：两层校验所需的只读事实（账户归属、agent 绑定、试验预算、打法版本）。
  账户归属与可见范围直接委托既有 `SqlTrialBudgetFacts`，保持两处口径一致。

只读/写入边界：`SqlRuleFacts` 只 SELECT；`SqlRuleRepository` 不触碰交易/账户/预算表。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, func, null, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.infrastructure.models import Agent
from app.shared.infra.models import ConfigEntry
from app.shared.kernel.errors import Conflict
from app.strategy.domain.errors import RuleKeyConflict
from app.strategy.domain.rule import (
    StrategyAccountSwitch,
    StrategyRule,
    StrategyRuleVersion,
)
from app.strategy.domain.rule_gate import (
    StrategyCodeState,
    StrategyDailyState,
    StrategyReplayGate,
    StrategyShadowObservation,
    StrategySignal,
)
from app.strategy.domain.rule_state import can_rerun_gate, next_status
from app.strategy.infrastructure.models import (
    StrategyAccountSwitchRow,
    StrategyCodeStateRow,
    StrategyDailyStateRow,
    StrategyReplayGateRow,
    StrategyRuleRow,
    StrategyRuleVersionRow,
    StrategyShadowObservationRow,
    StrategySignalRow,
    StrategySkipStatRow,
    TrialBudgetRow,
)
from app.strategy.infrastructure.trial_budget_facts import SqlTrialBudgetFacts
from app.trading.domain.account_rules import (
    AccountRules,
    normalize_allowed_boards,
)
from app.trading.domain.kill_switch import (
    KEY_KILL_SWITCH,
    SCOPE_GLOBAL,
)
from app.trading.domain.kill_switch import from_value as kill_switch_from_value
from app.trading.domain.mandate import MandateLimits
from app.trading.infrastructure.models import (
    AgentAccountBinding,
    CapitalAccount,
)


def _to_rule(row: StrategyRuleRow) -> StrategyRule:
    return StrategyRule(
        id=row.id,
        rule_key=row.rule_key,
        name=row.name,
        account_id=row.account_id,
        agent_id=row.agent_id,
        user_id=row.user_id,
        created_by_type=row.created_by_type,
        created_by_actor_id=row.created_by_actor_id,
        current_version=row.current_version,
        status=row.status,
        retired_at=row.retired_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_version(row: StrategyRuleVersionRow) -> StrategyRuleVersion:
    return StrategyRuleVersion(
        id=row.id,
        rule_id=row.rule_id,
        version=row.version,
        status=row.status,
        spec=dict(row.spec) if row.spec is not None else None,
        spec_hash=row.spec_hash,
        validate_report=(
            dict(row.validate_report) if row.validate_report is not None else None
        ),
        replay_gate_id=row.replay_gate_id,
        trial_budget_id=row.trial_budget_id,
        playbook_key=row.playbook_key,
        playbook_version=row.playbook_version,
        auto_stop_reason=row.auto_stop_reason,
        auto_stop_detail=(
            dict(row.auto_stop_detail) if row.auto_stop_detail is not None else None
        ),
        validated_at=row.validated_at,
        activated_at=row.activated_at,
        paused_at=row.paused_at,
        auto_stopped_at=row.auto_stopped_at,
        retired_at=row.retired_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_switch(row: StrategyAccountSwitchRow) -> StrategyAccountSwitch:
    return StrategyAccountSwitch(
        account_id=row.account_id,
        enabled=bool(row.enabled),
        reason=row.reason,
        by_type=row.by_type,
        by_actor_id=row.by_actor_id,
        updated_at=row.updated_at,
    )


def _to_gate(row: StrategyReplayGateRow) -> StrategyReplayGate:
    return StrategyReplayGate(
        id=row.id,
        rule_id=row.rule_id,
        version_id=row.version_id,
        account_id=row.account_id,
        spec_hash=row.spec_hash,
        engine_version=row.engine_version,
        conclusion_allowed=bool(row.conclusion_allowed),
        exit_count=row.exit_count,
        trading_days=row.trading_days,
        missing_data_ratio=row.missing_data_ratio,
        reason_code=row.reason_code,
        data_fingerprint=row.data_fingerprint,
        request=dict(row.request) if row.request is not None else {},
        summary=dict(row.summary) if row.summary is not None else {},
        warnings=list(row.warnings) if row.warnings is not None else [],
        as_of=row.as_of,
        created_by_actor=row.created_by_actor,
        created_at=row.created_at,
    )


def _to_observation(row: StrategyShadowObservationRow) -> StrategyShadowObservation:
    return StrategyShadowObservation(
        version_id=row.version_id,
        rule_id=row.rule_id,
        started_at=row.started_at,
        last_eval_at=row.last_eval_at,
        last_code_tick_at=row.last_code_tick_at,
        covered_seconds=row.covered_seconds,
        evaluations=row.evaluations,
        triggers=row.triggers,
        triggers_today=row.triggers_today,
        trade_date=row.trade_date,
        gaps_count=row.gaps_count,
        invariant_errors=row.invariant_errors,
        qualified_at=row.qualified_at,
        updated_at=row.updated_at,
    )


def _to_signal(row: StrategySignalRow) -> StrategySignal:
    return StrategySignal(
        id=row.id,
        version_id=row.version_id,
        rule_id=row.rule_id,
        account_id=row.account_id,
        code=row.code,
        trade_date=row.trade_date,
        fire_seq=row.fire_seq,
        leg=row.leg,
        mode=row.mode,
        status=row.status,
        idempotency_key=row.idempotency_key,
        order_id=row.order_id,
        reject_code=row.reject_code,
        ref_price=row.ref_price,
        intent_price=row.intent_price,
        intent_qty=row.intent_qty,
        sizing_pct=row.sizing_pct,
        features=dict(row.features) if row.features is not None else {},
        snapshot=dict(row.snapshot) if row.snapshot is not None else {},
        as_of=row.as_of,
        created_at=row.created_at,
        updated_at=row.updated_at,
        placed_at=row.placed_at,
        settled_at=row.settled_at,
    )


def _to_code_state(row: StrategyCodeStateRow) -> StrategyCodeState:
    return StrategyCodeState(
        version_id=row.version_id,
        code=row.code,
        trade_date=row.trade_date,
        fire_seq=row.fire_seq,
        entries_today=row.entries_today,
        last_entry_at=row.last_entry_at,
        last_exit_at=row.last_exit_at,
        last_shadow_at=row.last_shadow_at,
        updated_at=row.updated_at,
    )


def _to_daily_state(row: StrategyDailyStateRow) -> StrategyDailyState:
    return StrategyDailyState(
        version_id=row.version_id,
        trade_date=row.trade_date,
        entries=row.entries,
        orders=row.orders,
        rejects_autostop=row.rejects_autostop,
        rejects_other=row.rejects_other,
        evaluations=row.evaluations,
        evaluated_codes=row.evaluated_codes,
        gap_ticks=row.gap_ticks,
        shadow_evals=row.shadow_evals,
        shadow_triggers=row.shadow_triggers,
        duration_ms_total=row.duration_ms_total,
        duration_ms_max=row.duration_ms_max,
        last_run_at=row.last_run_at,
        updated_at=row.updated_at,
    )


class SqlRuleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------ 规则根

    async def fetch_rule(
        self, rule_id: int, *, for_update: bool = False
    ) -> StrategyRule | None:
        stmt = select(StrategyRuleRow).where(StrategyRuleRow.id == rule_id)
        if for_update:
            stmt = stmt.with_for_update()
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_rule(row) if row is not None else None

    async def list_rules(
        self,
        *,
        account_ids: list[UUID] | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[StrategyRule], int]:
        conditions: list[ColumnElement[bool]] = []
        if account_ids is not None:
            if not account_ids:
                return [], 0
            conditions.append(StrategyRuleRow.account_id.in_(account_ids))
        if status is not None:
            conditions.append(StrategyRuleRow.status == status)
        count_stmt = select(func.count()).select_from(StrategyRuleRow)
        rows_stmt = select(StrategyRuleRow)
        for condition in conditions:
            count_stmt = count_stmt.where(condition)
            rows_stmt = rows_stmt.where(condition)
        total = int((await self._session.execute(count_stmt)).scalar_one() or 0)
        rows = (
            await self._session.execute(
                rows_stmt.order_by(
                    StrategyRuleRow.created_at.desc(), StrategyRuleRow.id.desc()
                )
                .offset(offset)
                .limit(limit)
            )
        ).scalars().all()
        return [_to_rule(row) for row in rows], total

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
    ) -> tuple[StrategyRule, StrategyRuleVersion]:
        rule_row = StrategyRuleRow(
            rule_key=rule_key,
            name=name,
            account_id=account_id,
            agent_id=agent_id,
            user_id=user_id,
            created_by_type=created_by_type,
            created_by_actor_id=created_by_actor_id,
            current_version=1,
            status="draft",
            created_at=now,
            updated_at=now,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(rule_row)
                await self._session.flush()
        except IntegrityError as exc:
            raise RuleKeyConflict(
                f"规则标识 rule_key={rule_key} 已存在",
                detail={"rule_key": rule_key},
            ) from exc
        version_row = StrategyRuleVersionRow(
            rule_id=rule_row.id,
            version=1,
            status="draft",
            spec=spec,
            spec_hash=spec_hash,
            created_at=now,
            updated_at=now,
        )
        self._session.add(version_row)
        await self._session.flush()
        await self._session.refresh(rule_row)
        await self._session.refresh(version_row)
        return _to_rule(rule_row), _to_version(version_row)

    async def update_rule_mirror(self, rule_id: int, *, now: datetime) -> StrategyRule:
        """按版本行重算规则镜像（设计 §5.1）。

        镜像恒等：`current_version` = 该规则数值最大的版本号；`status` = 该版本行的
        `status`。版本行是唯一事实来源——对旧版本（如 v1）进影子/启用不得把镜像
        写成 v1 的状态；`retired` 是规则级终态，不被版本状态覆盖。
        """
        row = (
            await self._session.execute(
                select(StrategyRuleRow)
                .where(StrategyRuleRow.id == rule_id)
                .with_for_update()
            )
        ).scalar_one()
        latest = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.rule_id == rule_id)
                .order_by(StrategyRuleVersionRow.version.desc())
                .limit(1)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if latest is not None:
            row.current_version = latest.version
            if row.status != "retired":
                row.status = latest.status
        row.updated_at = now
        await self._session.flush()
        await self._session.refresh(row)
        return _to_rule(row)

    # ------------------------------------------------------------------ 版本

    async def fetch_version(
        self, rule_id: int, version: int, *, for_update: bool = False
    ) -> StrategyRuleVersion | None:
        stmt = select(StrategyRuleVersionRow).where(
            StrategyRuleVersionRow.rule_id == rule_id,
            StrategyRuleVersionRow.version == version,
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_version(row) if row is not None else None

    async def list_versions(self, rule_id: int) -> list[StrategyRuleVersion]:
        rows = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.rule_id == rule_id)
                .order_by(StrategyRuleVersionRow.version.asc())
            )
        ).scalars().all()
        return [_to_version(row) for row in rows]

    async def current_versions(
        self, rule_ids: list[int]
    ) -> dict[int, StrategyRuleVersion]:
        if not rule_ids:
            return {}
        rows = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .join(
                    StrategyRuleRow,
                    (StrategyRuleRow.id == StrategyRuleVersionRow.rule_id)
                    & (StrategyRuleRow.current_version == StrategyRuleVersionRow.version),
                )
                .where(StrategyRuleRow.id.in_(rule_ids))
            )
        ).scalars().all()
        return {row.rule_id: _to_version(row) for row in rows}

    async def insert_version(
        self,
        *,
        rule_id: int,
        version: int,
        spec: dict[str, Any] | None,
        spec_hash: str | None,
        now: datetime,
    ) -> StrategyRuleVersion:
        row = StrategyRuleVersionRow(
            rule_id=rule_id,
            version=version,
            status="draft",
            spec=spec,
            spec_hash=spec_hash,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        # 新版本是最大版本：镜像切到新版本状态（draft）。
        await self.update_rule_mirror(rule_id, now=now)
        return _to_version(row)

    async def update_version_draft(
        self,
        *,
        version_id: int,
        spec: dict[str, Any] | None,
        spec_hash: str | None,
        now: datetime,
    ) -> StrategyRuleVersion:
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        row.spec = spec
        row.spec_hash = spec_hash
        row.updated_at = now
        await self._session.flush()
        await self._session.refresh(row)
        return _to_version(row)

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
    ) -> StrategyRuleVersion:
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        row.status = next_status(row.status, "validate")
        row.spec = spec
        row.spec_hash = spec_hash
        row.validate_report = report
        row.trial_budget_id = trial_budget_id
        row.playbook_key = playbook_key
        row.playbook_version = playbook_version
        row.validated_at = now
        row.updated_at = now
        await self._session.flush()
        await self.update_rule_mirror(row.rule_id, now=now)
        await self._session.refresh(row)
        return _to_version(row)

    async def record_validation_failure(
        self,
        *,
        version_id: int,
        report: dict[str, Any],
        now: datetime,
    ) -> StrategyRuleVersion:
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        row.validate_report = report
        row.updated_at = now
        await self._session.flush()
        await self._session.refresh(row)
        return _to_version(row)

    # ------------------------------------------------------------------ 账户开关

    async def get_account_switch(self, account_id: UUID) -> StrategyAccountSwitch | None:
        row = await self._session.get(StrategyAccountSwitchRow, account_id)
        return _to_switch(row) if row is not None else None

    async def list_account_switches(
        self, account_ids: list[UUID] | None
    ) -> list[StrategyAccountSwitch]:
        stmt = select(StrategyAccountSwitchRow)
        if account_ids is not None:
            if not account_ids:
                return []
            stmt = stmt.where(StrategyAccountSwitchRow.account_id.in_(account_ids))
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_switch(row) for row in rows]

    async def upsert_account_switch(
        self,
        account_id: UUID,
        *,
        enabled: bool,
        reason: str | None,
        by_type: str,
        by_actor_id: str,
        now: datetime,
    ) -> tuple[StrategyAccountSwitch, bool]:
        prior = await self._session.get(StrategyAccountSwitchRow, account_id)
        if prior is None:
            stmt = pg_insert(StrategyAccountSwitchRow).values(
                account_id=account_id,
                enabled=enabled,
                reason=reason,
                by_type=by_type,
                by_actor_id=by_actor_id,
                updated_at=now,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[StrategyAccountSwitchRow.account_id],
                set_={
                    "enabled": stmt.excluded.enabled,
                    "reason": func.coalesce(
                        stmt.excluded.reason, StrategyAccountSwitchRow.reason
                    ),
                    "by_type": stmt.excluded.by_type,
                    "by_actor_id": stmt.excluded.by_actor_id,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            await self._session.execute(stmt)
            changed = True
        else:
            changed = prior.enabled != enabled or (
                reason is not None and prior.reason != reason
            )
            prior.enabled = enabled
            if reason is not None:
                prior.reason = reason
            prior.by_type = by_type
            prior.by_actor_id = by_actor_id
            prior.updated_at = now
            await self._session.flush()
        row = (
            await self._session.execute(
                select(StrategyAccountSwitchRow)
                .where(StrategyAccountSwitchRow.account_id == account_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _to_switch(row), changed

    # ------------------------------------------------------------------ 回放门槛（S2）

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
    ) -> StrategyReplayGate:
        row = StrategyReplayGateRow(
            rule_id=rule_id,
            version_id=version_id,
            account_id=account_id,
            spec_hash=spec_hash,
            engine_version=engine_version,
            conclusion_allowed=conclusion_allowed,
            exit_count=exit_count,
            trading_days=trading_days,
            missing_data_ratio=missing_data_ratio,
            reason_code=reason_code,
            data_fingerprint=data_fingerprint,
            request=request,
            summary=summary,
            warnings=warnings,
            as_of=as_of,
            created_by_actor=created_by_actor,
            created_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return _to_gate(row)

    async def fetch_latest_replay_gate(self, version_id: int) -> StrategyReplayGate | None:
        row = (
            await self._session.execute(
                select(StrategyReplayGateRow)
                .where(StrategyReplayGateRow.version_id == version_id)
                .order_by(StrategyReplayGateRow.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return _to_gate(row) if row is not None else None

    async def fetch_replay_gate(self, gate_id: int) -> StrategyReplayGate | None:
        row = await self._session.get(StrategyReplayGateRow, gate_id)
        return _to_gate(row) if row is not None else None

    async def acquire_version_gate_lock(self, version_id: int) -> None:
        """同版本门槛执行串行化：advisory xact lock 随事务提交/回滚自动释放。"""
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"strategy-rule-gate:{version_id}"},
        )

    async def record_replay_gate_result(
        self,
        *,
        version_id: int,
        gate_id: int,
        passed: bool,
        now: datetime,
    ) -> StrategyRuleVersion:
        """门槛记录落库后回写版本。

        - 仅 `validated` 且门槛通过时转 `replay_checked`；其余可重跑状态保持原状态。
        - `replay_gate_id` 始终指向最新一条记录（无论通过/失败）。
        - 只有本次 gate 是版本最新一条、且状态仍允许重跑时才回写；并发/被更新的
          执行（旧结果）直接 409 `strategy.state_conflict`，不能覆盖较新的结果。
        """
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        if not can_rerun_gate(row.status):
            raise Conflict(
                "版本状态已变化，门槛结果未回写",
                code="strategy.state_conflict",
                detail={"reason": "version.status_changed", "status": row.status},
            )
        latest_gate_id = (
            await self._session.execute(
                select(func.max(StrategyReplayGateRow.id)).where(
                    StrategyReplayGateRow.version_id == version_id
                )
            )
        ).scalar_one()
        if latest_gate_id != gate_id:
            raise Conflict(
                "已有更新的门槛记录，旧结果不回写",
                code="strategy.state_conflict",
                detail={
                    "reason": "gate.superseded",
                    "gate_id": gate_id,
                    "latest_gate_id": latest_gate_id,
                },
            )
        if passed and row.status == "validated":
            row.status = next_status(row.status, "record_gate")
        row.replay_gate_id = gate_id
        row.updated_at = now
        await self._session.flush()
        await self.update_rule_mirror(row.rule_id, now=now)
        await self._session.refresh(row)
        return _to_version(row)

    # ------------------------------------------------------------------ 影子观察（S2）

    async def fetch_shadow_observation(
        self, version_id: int
    ) -> StrategyShadowObservation | None:
        row = await self._session.get(StrategyShadowObservationRow, version_id)
        return _to_observation(row) if row is not None else None

    async def start_shadow_observation(
        self, *, rule_id: int, version_id: int, now: datetime
    ) -> StrategyShadowObservation:
        """进影子时建行；再次进影子重置观测起点（设计 §5.2 #6 shadow_reset）。"""
        stmt = pg_insert(StrategyShadowObservationRow).values(
            version_id=version_id,
            rule_id=rule_id,
            started_at=now,
            covered_seconds=0,
            evaluations=0,
            triggers=0,
            triggers_today=0,
            gaps_count=0,
            invariant_errors=0,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[StrategyShadowObservationRow.version_id],
            set_={
                "rule_id": stmt.excluded.rule_id,
                "started_at": stmt.excluded.started_at,
                "last_eval_at": None,
                "last_code_tick_at": None,
                "covered_seconds": 0,
                "evaluations": 0,
                "triggers": 0,
                "triggers_today": 0,
                "trade_date": None,
                "gaps_count": 0,
                "invariant_errors": 0,
                "qualified_at": None,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await self._session.execute(stmt)
        row = (
            await self._session.execute(
                select(StrategyShadowObservationRow)
                .where(StrategyShadowObservationRow.version_id == version_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _to_observation(row)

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
    ) -> StrategyShadowObservation:
        await self._session.execute(
            update(StrategyShadowObservationRow)
            .where(StrategyShadowObservationRow.version_id == version_id)
            .values(
                covered_seconds=covered_seconds,
                evaluations=evaluations,
                triggers=triggers,
                triggers_today=triggers_today,
                trade_date=trade_date,
                gaps_count=gaps_count,
                invariant_errors=invariant_errors,
                qualified_at=qualified_at,
                last_eval_at=last_eval_at,
                last_code_tick_at=last_code_tick_at,
                updated_at=now,
            )
        )
        row = (
            await self._session.execute(
                select(StrategyShadowObservationRow)
                .where(StrategyShadowObservationRow.version_id == version_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _to_observation(row)

    async def list_shadow_versions(self) -> list[tuple[StrategyRule, StrategyRuleVersion]]:
        """runner 待评估版本：`shadow` 且规则未退役，按 (account_id, rule_id, version) 稳定排序。"""
        rows = (
            await self._session.execute(
                select(StrategyRuleRow, StrategyRuleVersionRow)
                .join(
                    StrategyRuleVersionRow,
                    StrategyRuleVersionRow.rule_id == StrategyRuleRow.id,
                )
                .where(
                    StrategyRuleVersionRow.status == "shadow",
                    StrategyRuleRow.status != "retired",
                )
                .order_by(
                    StrategyRuleRow.account_id,
                    StrategyRuleRow.id,
                    StrategyRuleVersionRow.version,
                )
            )
        ).all()
        return [(_to_rule(rule), _to_version(version)) for rule, version in rows]

    # ------------------------------------------------------------------ 信号（S2 影子）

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
    ) -> StrategySignal | None:
        """幂等落影子信号；`idempotency_key` 冲突返回 None（不抛、不重复写）。"""
        stmt = (
            pg_insert(StrategySignalRow)
            .values(
                version_id=version_id,
                rule_id=rule_id,
                account_id=account_id,
                code=code,
                trade_date=trade_date,
                fire_seq=fire_seq,
                leg=leg,
                mode="shadow",
                status="shadow",
                idempotency_key=idempotency_key,
                ref_price=ref_price,
                features=features,
                snapshot=snapshot,
                as_of=as_of,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(StrategySignalRow.id)
        )
        inserted_id = (await self._session.execute(stmt)).scalar_one_or_none()
        if inserted_id is None:
            return None
        row = (
            await self._session.execute(
                select(StrategySignalRow)
                .where(StrategySignalRow.id == inserted_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _to_signal(row)

    async def count_signals_for_day(
        self, *, version_id: int, trade_date: date, mode: str
    ) -> int:
        total = (
            await self._session.execute(
                select(func.count())
                .select_from(StrategySignalRow)
                .where(
                    StrategySignalRow.version_id == version_id,
                    StrategySignalRow.trade_date == trade_date,
                    StrategySignalRow.mode == mode,
                )
            )
        ).scalar_one()
        return int(total)

    async def list_signals(
        self,
        *,
        version_id: int,
        status: str | None = None,
        mode: str | None = None,
        code: str | None = None,
        trade_date: date | None = None,
        limit: int,
        offset: int,
    ) -> tuple[list[StrategySignal], int]:
        conditions: list[ColumnElement[bool]] = [
            StrategySignalRow.version_id == version_id
        ]
        if status is not None:
            conditions.append(StrategySignalRow.status == status)
        if mode is not None:
            conditions.append(StrategySignalRow.mode == mode)
        if code is not None:
            conditions.append(StrategySignalRow.code == code)
        if trade_date is not None:
            conditions.append(StrategySignalRow.trade_date == trade_date)
        total = int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(StrategySignalRow)
                    .where(*conditions)
                )
            ).scalar_one()
        )
        rows = (
            await self._session.execute(
                select(StrategySignalRow)
                .where(*conditions)
                .order_by(StrategySignalRow.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).scalars().all()
        return [_to_signal(row) for row in rows], total

    # ------------------------------------------------------------------ 代码/日状态与 skip 聚合（S2）

    async def fetch_code_state(self, version_id: int, code: str) -> StrategyCodeState | None:
        row = (
            await self._session.execute(
                select(StrategyCodeStateRow).where(
                    StrategyCodeStateRow.version_id == version_id,
                    StrategyCodeStateRow.code == code,
                )
            )
        ).scalar_one_or_none()
        return _to_code_state(row) if row is not None else None

    async def list_code_states(self, version_id: int) -> dict[str, StrategyCodeState]:
        rows = (
            await self._session.execute(
                select(StrategyCodeStateRow).where(
                    StrategyCodeStateRow.version_id == version_id
                )
            )
        ).scalars().all()
        return {row.code: _to_code_state(row) for row in rows}

    async def record_shadow_trigger(
        self, *, version_id: int, code: str, trade_date: date, now: datetime
    ) -> int:
        """影子触发：`fire_seq += 1`（跨日不清零）+ 更新 `last_shadow_at`，返回本次 fire_seq。"""
        await self._session.execute(
            pg_insert(StrategyCodeStateRow)
            .values(
                version_id=version_id,
                code=code,
                trade_date=trade_date,
                fire_seq=0,
                entries_today=0,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[StrategyCodeStateRow.version_id, StrategyCodeStateRow.code]
            )
        )
        row = (
            await self._session.execute(
                select(StrategyCodeStateRow)
                .where(
                    StrategyCodeStateRow.version_id == version_id,
                    StrategyCodeStateRow.code == code,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        row.fire_seq = int(row.fire_seq) + 1
        row.last_shadow_at = now
        row.trade_date = trade_date
        row.updated_at = now
        await self._session.flush()
        return row.fire_seq

    async def fetch_daily_state(
        self, version_id: int, trade_date: date
    ) -> StrategyDailyState | None:
        row = (
            await self._session.execute(
                select(StrategyDailyStateRow).where(
                    StrategyDailyStateRow.version_id == version_id,
                    StrategyDailyStateRow.trade_date == trade_date,
                )
            )
        ).scalar_one_or_none()
        return _to_daily_state(row) if row is not None else None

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
    ) -> StrategyDailyState:
        values = {
            "entries": entries,
            "orders": orders,
            "rejects_autostop": rejects_autostop,
            "rejects_other": rejects_other,
            "evaluations": evaluations,
            "evaluated_codes": evaluated_codes,
            "gap_ticks": gap_ticks,
            "shadow_evals": shadow_evals,
            "shadow_triggers": shadow_triggers,
            "duration_ms_total": duration_ms_total,
            "duration_ms_max": duration_ms_max,
            "last_run_at": last_run_at,
            "updated_at": now,
        }
        stmt = pg_insert(StrategyDailyStateRow).values(
            version_id=version_id, trade_date=trade_date, **values
        )
        await self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    StrategyDailyStateRow.version_id,
                    StrategyDailyStateRow.trade_date,
                ],
                set_=values,
            )
        )
        row = (
            await self._session.execute(
                select(StrategyDailyStateRow)
                .where(
                    StrategyDailyStateRow.version_id == version_id,
                    StrategyDailyStateRow.trade_date == trade_date,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _to_daily_state(row)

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
    ) -> None:
        """skip 聚合：`count += count`、`last_at = last_at`、`sample` 保存最近一次上下文。"""
        # JSONB 列直接传 None 会写成 JSON `null`（非 SQL NULL），coalesce 会误保留成 null；
        # 因此缺样本时显式写 SQL NULL，让 coalesce 回退到旧样本。
        stmt = pg_insert(StrategySkipStatRow).values(
            version_id=version_id,
            trade_date=trade_date,
            reason=reason,
            count=count,
            first_at=first_at,
            last_at=last_at,
            sample=null() if sample is None else sample,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                StrategySkipStatRow.version_id,
                StrategySkipStatRow.trade_date,
                StrategySkipStatRow.reason,
            ],
            set_={
                "count": StrategySkipStatRow.count + stmt.excluded.count,
                "last_at": stmt.excluded.last_at,
                # §8.3：sample 保存**最近一次**上下文（调用方已保证 ≤2KB）；新样本缺失时才保留旧样本。
                "sample": func.coalesce(stmt.excluded.sample, StrategySkipStatRow.sample),
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await self._session.execute(stmt)

    async def list_skip_stats(
        self, version_id: int, trade_date: date | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(StrategySkipStatRow).where(
            StrategySkipStatRow.version_id == version_id
        )
        if trade_date is not None:
            stmt = stmt.where(StrategySkipStatRow.trade_date == trade_date)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "reason": row.reason,
                "count": row.count,
                "first_at": row.first_at,
                "last_at": row.last_at,
                "sample": row.sample,
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ 进影子 / 启用（S2 子集）

    async def enter_shadow_version(
        self, *, version_id: int, now: datetime
    ) -> StrategyRuleVersion:
        """replay_checked → shadow；镜像按最大版本行重算（旧版本进影子不改镜像）。"""
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        row.status = next_status(row.status, "enter_shadow")
        row.updated_at = now
        await self._session.flush()
        await self.update_rule_mirror(row.rule_id, now=now)
        await self._session.refresh(row)
        return _to_version(row)

    async def count_active_versions(self, *, exclude_rule_id: int | None = None) -> int:
        stmt = select(func.count()).select_from(StrategyRuleVersionRow).where(
            StrategyRuleVersionRow.status == "active"
        )
        if exclude_rule_id is not None:
            stmt = stmt.where(StrategyRuleVersionRow.rule_id != exclude_rule_id)
        return int((await self._session.execute(stmt)).scalar_one())

    async def activate_version(
        self, *, version_id: int, now: datetime
    ) -> StrategyRuleVersion:
        """shadow/standby/auto_stopped/paused → active；镜像按最大版本行重算。"""
        row = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(StrategyRuleVersionRow.id == version_id)
                .with_for_update()
            )
        ).scalar_one()
        row.status = next_status(row.status, "activate")
        row.activated_at = now
        row.auto_stop_reason = None
        row.auto_stop_detail = None
        row.updated_at = now
        await self._session.flush()
        # §5.2 #7：同规则其它 active 版本降级为 standby（S3 执行层再 best-effort 撤其未成交 BUY）。
        others = (
            await self._session.execute(
                select(StrategyRuleVersionRow)
                .where(
                    StrategyRuleVersionRow.rule_id == row.rule_id,
                    StrategyRuleVersionRow.status == "active",
                    StrategyRuleVersionRow.id != row.id,
                )
                .with_for_update()
            )
        ).scalars().all()
        for other in others:
            other.status = "standby"
            other.updated_at = now
        await self._session.flush()
        await self.update_rule_mirror(row.rule_id, now=now)
        await self._session.refresh(row)
        return _to_version(row)


class SqlRuleFacts:
    """策略规则校验的只读事实（账户/agent/预算/打法）；不写任何表。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._account_facts = SqlTrialBudgetFacts(session)

    # 账户归属/可见范围与试验预算保持同一口径
    async def account_snapshot(self, account_id: UUID) -> dict[str, Any] | None:
        return await self._account_facts.account_snapshot(account_id)

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool:
        return await self._account_facts.account_owned_by_agent(account_id, agent_id)

    async def account_owned_by_user(self, account_id: UUID, user_id: UUID) -> bool:
        return await self._account_facts.account_owned_by_user(account_id, user_id)

    async def account_agent_ids(self, account_id: UUID) -> list[UUID]:
        return await self._account_facts.account_agent_ids(account_id)

    async def accessible_account_ids(
        self,
        *,
        viewer_kind: str,
        agent_id: UUID | None,
        user_id: UUID | None,
    ) -> list[UUID] | None:
        return await self._account_facts.accessible_account_ids(
            viewer_kind=viewer_kind, agent_id=agent_id, user_id=user_id
        )

    async def all_account_ids(self) -> list[UUID]:
        rows = (
            await self._session.execute(select(CapitalAccount.id))
        ).scalars().all()
        return list(rows)

    async def account_names(self, account_ids: list[UUID]) -> dict[UUID, str]:
        if not account_ids:
            return {}
        rows = (
            await self._session.execute(
                select(CapitalAccount.id, CapitalAccount.name).where(
                    CapitalAccount.id.in_(account_ids)
                )
            )
        ).all()
        return {row.id: row.name for row in rows}

    # 执行 agent
    async def agent_snapshot(self, agent_id: UUID) -> dict[str, Any] | None:
        agent = await self._session.get(Agent, agent_id)
        if agent is None:
            return None
        return {
            "id": agent.id,
            "name": agent.name,
            "status": agent.status,
            "autoexec_enabled": bool(agent.autoexec_enabled),
            "owner_user_id": agent.owner_user_id,
            "deleted_at": agent.deleted_at,
        }

    async def agent_bound_to_account(self, account_id: UUID, agent_id: UUID) -> bool:
        account = await self._session.get(CapitalAccount, account_id)
        if account is None:
            return False
        agent = await self._session.get(Agent, agent_id)
        if agent is None or agent.deleted_at is not None:
            return False
        if account.owner_agent_id == agent_id:
            return True
        binding = (
            await self._session.execute(
                select(AgentAccountBinding.id).where(
                    AgentAccountBinding.account_id == account_id,
                    AgentAccountBinding.agent_id == agent_id,
                    AgentAccountBinding.revoked_at.is_(None),
                )
            )
        ).first()
        return binding is not None

    # 试验预算 / 打法版本
    async def budget_snapshot(self, budget_id: int) -> dict[str, Any] | None:
        row = await self._session.get(TrialBudgetRow, budget_id)
        if row is None:
            return None
        return {
            "id": row.id,
            "account_id": row.account_id,
            "agent_id": row.agent_id,
            "user_id": row.user_id,
            "playbook_key": row.playbook_key,
            "playbook_version": row.playbook_version,
            "status": row.status,
        }

    async def playbook_version_exists(self, playbook_key: str, version: int) -> bool:
        return await self._account_facts.playbook_version_exists(
            playbook_key, version
        )

    # 账户级交易规则（回放门槛 config.account_rules 同源：与实盘下单走同一份账户规则）
    async def account_rules(self, account_id: UUID) -> dict[str, Any] | None:
        account = await self._session.get(CapitalAccount, account_id)
        if account is None:
            return None
        rules = AccountRules(
            mandate=MandateLimits(
                max_position_pct=account.max_position_pct,
                max_gross_pct=account.max_gross_pct,
                max_daily_loss_pct=account.max_daily_loss_pct,
                max_trades_per_day=int(account.max_trades_per_day),
            ),
            allowed_boards=normalize_allowed_boards(list(account.allowed_boards or [])),
            allowed_playbooks=tuple(account.allowed_playbooks or ()),
            forbidden=tuple(account.forbidden or ()),
        )
        return rules.to_payload()

    # 平台级紧急停止（总闸第 2 层）：与 trading 的 `get_kill_switch` 同一行/同一解码
    async def kill_switch_enabled(self) -> bool:
        row = (
            await self._session.execute(
                select(ConfigEntry).where(
                    ConfigEntry.key == KEY_KILL_SWITCH,
                    ConfigEntry.scope == SCOPE_GLOBAL,
                )
            )
        ).scalar_one_or_none()
        raw_value = row.value if row is not None and isinstance(row.value, dict) else None
        return bool(kill_switch_from_value(raw_value).enabled)
