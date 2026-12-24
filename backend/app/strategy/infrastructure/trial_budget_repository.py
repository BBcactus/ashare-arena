"""策略试验预算仓储（`trial_budget` + `trial_budget_event`，item 635）。

预算表是现有模拟账户上的**约束配置 + 状态机**，不是资金池：不写
`capital_account` / `oms_ledger` / 本金或账户分配。状态迁移轨迹只追加；
终态迁移（exhausted/expired/retired）由调用方在 `trial_budget` 行锁下检查
`status` 后再写，DB 侧再由 `uq_trial_budget_terminal_event` 部分唯一索引兜底，
重复事件/重放/重启不会重复停用或重复扣预算。

本仓储**不 commit**：由调用方（REST 路由审计后 / 撮合同事务）统一提交，
保证预算状态、事件与业务写入原子。
"""

from __future__ import annotations

import builtins
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.domain.errors import TrialBudgetIdempotencyConflict
from app.strategy.domain.trial_budget import TrialBudget
from app.strategy.infrastructure.models import TrialBudgetEventRow, TrialBudgetRow


def _to_budget(row: TrialBudgetRow) -> TrialBudget:
    return TrialBudget(
        id=row.id,
        account_id=row.account_id,
        agent_id=row.agent_id,
        user_id=row.user_id,
        playbook_key=row.playbook_key,
        playbook_version=row.playbook_version,
        name=row.name,
        status=row.status,
        baseline_equity=Decimal(row.baseline_equity),
        baseline_as_of=row.baseline_as_of,
        max_loss_per_trade=(
            Decimal(row.max_loss_per_trade) if row.max_loss_per_trade is not None else None
        ),
        max_daily_loss=(
            Decimal(row.max_daily_loss) if row.max_daily_loss is not None else None
        ),
        max_cumulative_loss=(
            Decimal(row.max_cumulative_loss) if row.max_cumulative_loss is not None else None
        ),
        max_drawdown_pct=(
            Decimal(row.max_drawdown_pct) if row.max_drawdown_pct is not None else None
        ),
        max_position_pct=(
            Decimal(row.max_position_pct) if row.max_position_pct is not None else None
        ),
        max_trades_total=row.max_trades_total,
        max_trades_per_day=row.max_trades_per_day,
        deadline_at=row.deadline_at,
        status_reason=row.status_reason,
        trigger_evidence=dict(row.trigger_evidence or {}),
        status_changed_at=row.status_changed_at,
        idempotency_key=row.idempotency_key,
        created_by_type=row.created_by_type,
        created_by_id=row.created_by_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _event_payload(row: TrialBudgetEventRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "budget_id": row.budget_id,
        "event_type": row.event_type,
        "from_status": row.from_status,
        "to_status": row.to_status,
        "reason_code": row.reason_code,
        "reason": row.reason,
        "evidence": dict(row.evidence or {}),
        "as_of": row.as_of.isoformat() if row.as_of else None,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "trace_id": row.trace_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


class SqlTrialBudgetRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        budget: TrialBudget,
        *,
        actor_type: str,
        actor_id: str,
        trace_id: str | None = None,
    ) -> TrialBudget:
        row = TrialBudgetRow(
            account_id=budget.account_id,
            agent_id=budget.agent_id,
            user_id=budget.user_id,
            playbook_key=budget.playbook_key,
            playbook_version=budget.playbook_version,
            name=budget.name,
            status=budget.status,
            baseline_equity=budget.baseline_equity,
            baseline_as_of=budget.baseline_as_of,
            max_loss_per_trade=budget.max_loss_per_trade,
            max_daily_loss=budget.max_daily_loss,
            max_cumulative_loss=budget.max_cumulative_loss,
            max_drawdown_pct=budget.max_drawdown_pct,
            max_position_pct=budget.max_position_pct,
            max_trades_total=budget.max_trades_total,
            max_trades_per_day=budget.max_trades_per_day,
            deadline_at=budget.deadline_at,
            status_reason=budget.status_reason,
            trigger_evidence=budget.trigger_evidence,
            status_changed_at=budget.baseline_as_of,
            idempotency_key=budget.idempotency_key,
            created_by_type=budget.created_by_type,
            created_by_id=budget.created_by_id,
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            # 并发同幂等键：唯一约束 (account_id, idempotency_key) 兜底。
            # 由应用层回滚后重查返回既有试验（重放）；非幂等约束错误原样上抛。
            if budget.idempotency_key is not None:
                raise TrialBudgetIdempotencyConflict(
                    "相同幂等键的试验预算正在并发创建，请重试",
                    detail={
                        "account_id": str(budget.account_id),
                        "idempotency_key": budget.idempotency_key,
                    },
                ) from exc
            raise
        await self._session.refresh(row)
        await self.add_event(
            row.id,
            event_type="created",
            from_status=None,
            to_status=row.status,
            reason_code="created",
            reason=None,
            evidence={
                "baseline_equity": float(row.baseline_equity),
                "baseline_as_of": row.baseline_as_of.isoformat(),
                "playbook_key": row.playbook_key,
                "playbook_version": row.playbook_version,
                "created_by_type": actor_type,
                "created_by_id": actor_id,
            },
            as_of=budget.baseline_as_of,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=trace_id,
        )
        return _to_budget(row)

    async def get(self, budget_id: int) -> TrialBudget | None:
        row = await self._session.get(TrialBudgetRow, budget_id)
        return _to_budget(row) if row is not None else None

    async def get_for_update(self, budget_id: int) -> TrialBudget | None:
        row = (
            await self._session.execute(
                select(TrialBudgetRow)
                .where(TrialBudgetRow.id == budget_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is not None:
            await self._session.refresh(row)
        return _to_budget(row) if row is not None else None

    async def find_by_idempotency(
        self, account_id: UUID, idempotency_key: str
    ) -> TrialBudget | None:
        row = (
            await self._session.execute(
                select(TrialBudgetRow).where(
                    TrialBudgetRow.account_id == account_id,
                    TrialBudgetRow.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        return _to_budget(row) if row is not None else None

    def _filtered(
        self,
        stmt: Any,
        *,
        account_ids: builtins.list[UUID] | None,
        account_id: UUID | None,
        agent_id: UUID | None,
        user_id: UUID | None,
        playbook_key: str | None,
        status: str | None,
    ) -> Any:
        if account_ids is not None:
            stmt = stmt.where(TrialBudgetRow.account_id.in_(account_ids))
        if account_id is not None:
            stmt = stmt.where(TrialBudgetRow.account_id == account_id)
        if agent_id is not None:
            stmt = stmt.where(TrialBudgetRow.agent_id == agent_id)
        if user_id is not None:
            stmt = stmt.where(TrialBudgetRow.user_id == user_id)
        if playbook_key is not None:
            stmt = stmt.where(TrialBudgetRow.playbook_key == playbook_key)
        if status is not None:
            stmt = stmt.where(TrialBudgetRow.status == status)
        return stmt

    async def list(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> builtins.list[TrialBudget]:
        stmt = self._filtered(
            select(TrialBudgetRow),
            account_ids=account_ids,
            account_id=account_id,
            agent_id=agent_id,
            user_id=user_id,
            playbook_key=playbook_key,
            status=status,
        )
        stmt = (
            stmt.order_by(TrialBudgetRow.created_at.desc(), TrialBudgetRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_budget(row) for row in rows]

    async def count(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        status: str | None = None,
    ) -> int:
        stmt = self._filtered(
            select(func.count(TrialBudgetRow.id)),
            account_ids=account_ids,
            account_id=account_id,
            agent_id=agent_id,
            user_id=user_id,
            playbook_key=playbook_key,
            status=status,
        )
        return int((await self._session.execute(stmt)).scalar_one() or 0)

    async def update_fields(
        self,
        budget_id: int,
        updates: dict[str, Any],
        *,
        now: datetime,
    ) -> TrialBudget | None:
        row = (
            await self._session.execute(
                select(TrialBudgetRow)
                .where(TrialBudgetRow.id == budget_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        for key, value in updates.items():
            setattr(row, key, value)
        row.updated_at = now
        await self._session.flush()
        await self._session.refresh(row)
        return _to_budget(row)

    async def add_event(
        self,
        budget_id: int,
        *,
        event_type: str,
        from_status: str | None,
        to_status: str,
        reason_code: str | None,
        reason: str | None,
        evidence: dict[str, Any],
        as_of: datetime,
        actor_type: str,
        actor_id: str,
        trace_id: str | None = None,
    ) -> None:
        self._session.add(
            TrialBudgetEventRow(
                budget_id=budget_id,
                event_type=event_type,
                from_status=from_status,
                to_status=to_status,
                reason_code=reason_code,
                reason=reason,
                evidence=evidence,
                as_of=as_of,
                actor_type=actor_type,
                actor_id=actor_id,
                trace_id=trace_id,
            )
        )
        await self._session.flush()

    async def rollback(self) -> None:
        """回滚当前事务（并发幂等冲突后重查既有行用）。"""
        await self._session.rollback()

    async def expire_due_budgets(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        now: datetime,
    ) -> int:
        """对可见范围内已到 deadline 的 active 预算逐一惰性到期（锁内迁移）。"""
        stmt = self._filtered(
            select(TrialBudgetRow.id),
            account_ids=account_ids,
            account_id=account_id,
            agent_id=agent_id,
            user_id=user_id,
            playbook_key=playbook_key,
            status="active",
        ).where(
            TrialBudgetRow.deadline_at.is_not(None),
            TrialBudgetRow.deadline_at <= now,
        )
        ids = list((await self._session.execute(stmt)).scalars().all())
        from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard

        guard = SqlTrialBudgetGuard(self._session)
        changed = 0
        for budget_id in ids:
            if await guard.expire_if_due(int(budget_id), now=now):
                changed += 1
        return changed

    async def lock_account(self, account_id: UUID) -> bool:
        """事务级账户记账锁（与下单/撮合同一把 advisory 锁；同事务可重入）。"""
        from app.shared.kernel.errors import Conflict
        from app.trading.infrastructure.sql_repository import SqlTradingRepository

        trading_repo = SqlTradingRepository(self._session)
        if await trading_repo.try_lock_account(account_id):
            return True
        raise Conflict("账户正在记账，请稍后重试", code="account.busy")

    async def expire_if_due(self, budget_id: int, *, now: datetime) -> bool:
        """惰性到期迁移（行锁 + 事件；同事务，由调用方 commit）。"""
        from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard

        guard = SqlTrialBudgetGuard(self._session)
        return await guard.expire_if_due(budget_id, now=now)

    async def cancel_open_buy_orders(
        self,
        *,
        account_id: UUID,
        trial_budget_id: int,
        now: datetime,
        reason: str,
    ) -> builtins.list[int]:
        """停用/到期时撤销该试验剩余未成交买单（调用方已持账户锁；不 commit）。"""
        from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard

        guard = SqlTrialBudgetGuard(self._session)
        return await guard.cancel_open_buy_orders(
            account_id=account_id,
            trial_budget_id=trial_budget_id,
            now=now,
            reason=reason,
        )

    async def allocate_trade(
        self, *, order: Any, trade: Any, now: datetime
    ) -> Decimal:
        """为单笔成交生成试验归属分片（幂等；同事务，不 commit）。"""
        from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard

        guard = SqlTrialBudgetGuard(self._session)
        return await guard.allocate_trade(order=order, trade=trade, now=now)

    async def list_events(
        self, budget_id: int, *, limit: int = 100
    ) -> builtins.list[dict[str, Any]]:
        rows = (
            await self._session.execute(
                select(TrialBudgetEventRow)
                .where(TrialBudgetEventRow.budget_id == budget_id)
                .order_by(
                    TrialBudgetEventRow.created_at.asc(), TrialBudgetEventRow.id.asc()
                )
                .limit(limit)
            )
        ).scalars().all()
        return [_event_payload(row) for row in rows]


__all__ = ["SqlTrialBudgetRepository", "_to_budget"]
