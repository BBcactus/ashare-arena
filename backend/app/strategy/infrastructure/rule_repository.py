"""策略规则仓储与只读事实（item 637 S1，`docs/design/intraday-strategy-execution.md`）。

- `SqlRuleRepository`：`strategy_rule` / `strategy_rule_version` / `strategy_account_switch`
  三表的读写。**不 commit**：由调用方（REST 路由审计后）统一提交，保证业务写与审计原子。
- `SqlRuleFacts`：两层校验所需的只读事实（账户归属、agent 绑定、试验预算、打法版本）。
  账户归属与可见范围直接委托既有 `SqlTrialBudgetFacts`，保持两处口径一致。

只读/写入边界：`SqlRuleFacts` 只 SELECT；`SqlRuleRepository` 不触碰交易/账户/预算表。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.infrastructure.models import Agent
from app.strategy.domain.errors import RuleKeyConflict
from app.strategy.domain.rule import (
    StrategyAccountSwitch,
    StrategyRule,
    StrategyRuleVersion,
)
from app.strategy.domain.rule_state import next_status
from app.strategy.infrastructure.models import (
    StrategyAccountSwitchRow,
    StrategyRuleRow,
    StrategyRuleVersionRow,
    TrialBudgetRow,
)
from app.strategy.infrastructure.trial_budget_facts import SqlTrialBudgetFacts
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

    async def update_rule_mirror(
        self,
        rule_id: int,
        *,
        current_version: int | None = None,
        status: str | None = None,
        now: datetime,
    ) -> StrategyRule:
        row = (
            await self._session.execute(
                select(StrategyRuleRow)
                .where(StrategyRuleRow.id == rule_id)
                .with_for_update()
            )
        ).scalar_one()
        if current_version is not None:
            row.current_version = current_version
        if status is not None:
            row.status = status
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
