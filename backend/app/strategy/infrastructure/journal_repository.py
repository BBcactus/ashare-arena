"""交易日志 / 事后复盘的仓储实现（`trade_journal` + `trade_journal_review`）。

归属隔离在应用层定好过滤条件，仓储只按条件查（`agent_ids=None` 且 `user_id=None`
表示管理员全量视图）。日志只追加式写入（关联订单/写入复盘会更新）；
复盘每条日志唯一（`uq_trade_journal_review_journal_id`），重复调用是覆盖更新同一行。
"""

from __future__ import annotations

import builtins
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.domain.journal import JournalEntry, JournalReview
from app.strategy.infrastructure.models import TradeJournalReviewRow, TradeJournalRow


def _to_entry(row: TradeJournalRow) -> JournalEntry:
    pct = row.plan_position_pct
    return JournalEntry(
        id=row.id,
        agent_id=row.agent_id,
        user_id=row.user_id,
        account_id=row.account_id,
        decision=row.decision,
        code=row.code,
        name=row.name,
        sector=row.sector,
        playbook_key=row.playbook_key,
        playbook_version=row.playbook_version,
        setup=row.setup,
        reason=row.reason,
        hypothesis=row.hypothesis,
        invalidation=row.invalidation,
        plan_position_pct=float(pct) if pct is not None else None,
        risk_points=row.risk_points,
        market_snapshot=dict(row.market_snapshot or {"status": "unknown"}),
        decision_at=row.decision_at,
        order_id=row.order_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_review(row: TradeJournalReviewRow) -> JournalReview:
    return JournalReview(
        id=row.id,
        journal_id=row.journal_id,
        agent_id=row.agent_id,
        verdict=row.verdict,
        error_type=row.error_type,
        lessons=row.lessons,
        tags=list(row.tags or []),
        notes=row.notes,
        horizon_days=row.horizon_days,
        counterfactual=dict(row.counterfactual or {}),
        reviewed_by=row.reviewed_by,
        reviewed_at=row.reviewed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlJournalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, entry: JournalEntry) -> JournalEntry:
        row = TradeJournalRow(
            agent_id=entry.agent_id,
            user_id=entry.user_id,
            account_id=entry.account_id,
            decision=entry.decision,
            code=entry.code,
            name=entry.name,
            sector=entry.sector,
            playbook_key=entry.playbook_key,
            playbook_version=entry.playbook_version,
            setup=entry.setup,
            reason=entry.reason,
            hypothesis=entry.hypothesis,
            invalidation=entry.invalidation,
            plan_position_pct=entry.plan_position_pct,
            risk_points=entry.risk_points,
            market_snapshot=entry.market_snapshot,
            decision_at=entry.decision_at,
            order_id=entry.order_id,
        )
        self._session.add(row)
        await self._session.commit()
        await self._session.refresh(row)
        return _to_entry(row)

    async def get(self, journal_id: int) -> JournalEntry | None:
        row = await self._session.scalar(
            select(TradeJournalRow).where(TradeJournalRow.id == journal_id)
        )
        return _to_entry(row) if row is not None else None

    def _filtered(self, stmt: Any, *, agent_ids: list[UUID] | None, user_id: UUID | None) -> Any:
        if agent_ids is not None:
            stmt = stmt.where(TradeJournalRow.agent_id.in_(agent_ids))
        if user_id is not None:
            stmt = stmt.where(TradeJournalRow.user_id == user_id)
        return stmt

    async def list(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> builtins.list[JournalEntry]:
        stmt = self._filtered(select(TradeJournalRow), agent_ids=agent_ids, user_id=user_id)
        if decision is not None:
            stmt = stmt.where(TradeJournalRow.decision == decision)
        if code is not None:
            stmt = stmt.where(TradeJournalRow.code == code)
        if playbook_key is not None:
            stmt = stmt.where(TradeJournalRow.playbook_key == playbook_key)
        if setup is not None:
            stmt = stmt.where(TradeJournalRow.setup == setup)
        stmt = (
            stmt.order_by(TradeJournalRow.decision_at.desc(), TradeJournalRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_entry(row) for row in rows]

    async def count(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
    ) -> int:
        stmt = self._filtered(
            select(func.count()).select_from(TradeJournalRow),
            agent_ids=agent_ids,
            user_id=user_id,
        )
        if decision is not None:
            stmt = stmt.where(TradeJournalRow.decision == decision)
        if code is not None:
            stmt = stmt.where(TradeJournalRow.code == code)
        if playbook_key is not None:
            stmt = stmt.where(TradeJournalRow.playbook_key == playbook_key)
        if setup is not None:
            stmt = stmt.where(TradeJournalRow.setup == setup)
        return int(await self._session.scalar(stmt) or 0)

    async def count_reviewed(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
    ) -> int:
        """与 `count` 同口径：同一过滤条件下已有复盘的日志条数。"""
        stmt = self._filtered(
            select(func.count(TradeJournalReviewRow.id))
            .select_from(TradeJournalRow)
            .outerjoin(
                TradeJournalReviewRow,
                TradeJournalReviewRow.journal_id == TradeJournalRow.id,
            ),
            agent_ids=agent_ids,
            user_id=user_id,
        )
        if decision is not None:
            stmt = stmt.where(TradeJournalRow.decision == decision)
        if code is not None:
            stmt = stmt.where(TradeJournalRow.code == code)
        if playbook_key is not None:
            stmt = stmt.where(TradeJournalRow.playbook_key == playbook_key)
        if setup is not None:
            stmt = stmt.where(TradeJournalRow.setup == setup)
        return int(await self._session.scalar(stmt) or 0)

    async def attach_order(self, journal_id: int, order_id: int) -> JournalEntry | None:
        """回写自动关联到的订单（只填空的 `order_id`，不覆盖已有值）。"""
        row = await self._session.scalar(
            select(TradeJournalRow).where(TradeJournalRow.id == journal_id).with_for_update()
        )
        if row is None:
            return None
        if row.order_id is None:
            row.order_id = order_id
            await self._session.commit()
            await self._session.refresh(row)
        return _to_entry(row)

    async def get_review(self, journal_id: int) -> JournalReview | None:
        row = await self._session.scalar(
            select(TradeJournalReviewRow).where(TradeJournalReviewRow.journal_id == journal_id)
        )
        return _to_review(row) if row is not None else None

    async def upsert_review(self, review: JournalReview) -> JournalReview:
        row = await self._session.scalar(
            select(TradeJournalReviewRow)
            .where(TradeJournalReviewRow.journal_id == review.journal_id)
            .with_for_update()
        )
        now = datetime.now(UTC)
        if row is None:
            row = TradeJournalReviewRow(
                journal_id=review.journal_id,
                agent_id=review.agent_id,
                verdict=review.verdict,
                error_type=review.error_type,
                lessons=review.lessons,
                tags=list(review.tags),
                notes=review.notes,
                horizon_days=review.horizon_days,
                counterfactual=review.counterfactual,
                reviewed_by=review.reviewed_by,
                reviewed_at=now,
            )
            self._session.add(row)
        else:
            row.verdict = review.verdict
            row.error_type = review.error_type
            row.lessons = review.lessons
            row.tags = list(review.tags)
            row.notes = review.notes
            row.horizon_days = review.horizon_days
            row.counterfactual = review.counterfactual
            row.reviewed_by = review.reviewed_by
            row.reviewed_at = now
            row.updated_at = now
        await self._session.commit()
        await self._session.refresh(row)
        return _to_review(row)

    async def list_reviews(
        self, journal_ids: builtins.list[int]
    ) -> dict[int, JournalReview]:
        if not journal_ids:
            return {}
        rows = (
            (
                await self._session.execute(
                    select(TradeJournalReviewRow).where(
                        TradeJournalReviewRow.journal_id.in_(journal_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        return {row.journal_id: _to_review(row) for row in rows}

    async def list_for_stats(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        limit: int = 2000,
    ) -> builtins.list[tuple[JournalEntry, JournalReview | None]]:
        entries = await self.list(
            agent_ids=agent_ids,
            user_id=user_id,
            code=code,
            playbook_key=playbook_key,
            limit=limit,
        )
        reviews = await self.list_reviews([e.id for e in entries])
        return [(entry, reviews.get(entry.id)) for entry in entries]


__all__ = ["SqlJournalRepository"]
