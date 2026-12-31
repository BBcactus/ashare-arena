"""上下文投递账本：同一 provider session 内识别「已发过且未变化」的材料。

只做去重判定，不负责内容生成。缺失/查询失败必须按「未投递」处理（宁可多带一次，
不能因为账本故障让关键记忆消失）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.infrastructure.models import AgentContextDelivery
from app.shared.kernel.time import now_cn


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


async def already_delivered(
    session: AsyncSession,
    *,
    agent_id: UUID,
    context_session_id: str,
    item_kind: str,
    item_key: str,
    version_hash: str,
) -> bool:
    if not context_session_id or not version_hash:
        return False
    try:
        hit = await session.scalar(
            select(AgentContextDelivery.id).where(
                AgentContextDelivery.agent_id == agent_id,
                AgentContextDelivery.context_session_id == context_session_id,
                AgentContextDelivery.item_kind == item_kind,
                AgentContextDelivery.item_key == item_key,
                AgentContextDelivery.version_hash == version_hash,
            )
        )
        return hit is not None
    except Exception:  # noqa: BLE001 - 账本故障按未投递处理（宁可多带一次）
        return False


async def mark_delivered(
    session: AsyncSession,
    *,
    agent_id: UUID,
    context_session_id: str,
    items: list[tuple[str, str, str]],
    now: datetime | None = None,
) -> int:
    """记录本块已投递；幂等（冲突忽略）。返回新插入条数。"""
    if not context_session_id or not items:
        return 0
    current = now or now_cn()
    inserted = 0
    for item_kind, item_key, version_hash in items:
        if not version_hash:
            continue
        stmt = (
            pg_insert(AgentContextDelivery)
            .values(
                agent_id=agent_id,
                context_session_id=context_session_id,
                item_kind=item_kind,
                item_key=item_key,
                version_hash=version_hash,
                delivered_at=current,
            )
            .on_conflict_do_nothing(
                constraint="uq_agent_context_delivery"
            )
        )
        result = await session.execute(stmt)
        inserted += int(result.rowcount or 0)
    return inserted
