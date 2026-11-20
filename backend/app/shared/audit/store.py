"""审计落库（append-only，`docs/observability.md`）。

只 insert，不 update/delete：审计表是「发生过什么」的最终记账，
任何「改账」需求都靠新写一条记录表达，不靠改历史行。

ORM 定义在 `app.shared.infra.models.AuditLog`（横切表，与 `config` 同处），
这里只提供写入口与查询。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.records import AuditRecord
from app.shared.infra.models import AuditLog


async def record(session: AsyncSession, entry: AuditRecord) -> AuditLog:
    """落一条审计（不 commit，随调用方事务一起提交）。"""
    row = AuditLog(
        actor_type=entry.actor_type,
        actor_id=entry.actor_id,
        action=entry.action,
        subject_type=entry.subject_type,
        subject_id=entry.subject_id,
        trace_id=entry.trace_id,
        result=entry.result,
        detail=dict(entry.detail),
    )
    session.add(row)
    await session.flush()
    return row


async def list_audit(
    session: AsyncSession,
    *,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    since: datetime | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按维度查审计（复盘/报表用），按 id 倒序。"""
    stmt = select(AuditLog).order_by(AuditLog.id.desc())
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if actor_type:
        stmt = stmt.where(AuditLog.actor_type == actor_type)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if subject_type:
        stmt = stmt.where(AuditLog.subject_type == subject_type)
    if subject_id:
        stmt = stmt.where(AuditLog.subject_id == subject_id)
    if since:
        stmt = stmt.where(AuditLog.created_at >= since)
    rows = (await session.execute(stmt.limit(limit))).scalars()
    return [
        {
            "id": r.id,
            "actor_type": r.actor_type,
            "actor_id": r.actor_id,
            "action": r.action,
            "subject_type": r.subject_type,
            "subject_id": r.subject_id,
            "trace_id": r.trace_id,
            "result": r.result,
            "detail": r.detail,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
