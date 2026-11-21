"""审计落库（append-only，`docs/observability.md`）。

只 insert，不 update/delete：审计表是「发生过什么」的最终记账，
任何「改账」需求都靠新写一条记录表达，不靠改历史行。

ORM 定义在 `app.shared.infra.models.AuditLog`（横切表，与 `config` 同处），
这里只提供写入口与查询。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.records import AuditRecord
from app.shared.infra.models import AuditLog
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, clamp, page_meta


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


def audit_where(
    *,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> ColumnElement[bool] | None:
    """把查询维度拼成一条 where；一个维度都没给就返回 `None`（全表）。

    `list_audit` 与 `list_audit_page` 共用它，count 与数据页因此必然同一条件
    （两份 where 各自拼一次是分页 `total` 与实际行数对不上的经典来源）。
    """
    conditions: list[ColumnElement[bool]] = []
    if action:
        conditions.append(AuditLog.action == action)
    if actor_type:
        conditions.append(AuditLog.actor_type == actor_type)
    if actor_id:
        conditions.append(AuditLog.actor_id == actor_id)
    if subject_type:
        conditions.append(AuditLog.subject_type == subject_type)
    if subject_id:
        conditions.append(AuditLog.subject_id == subject_id)
    if trace_id:
        conditions.append(AuditLog.trace_id == trace_id)
    if result:
        conditions.append(AuditLog.result == result)
    if since:
        conditions.append(AuditLog.created_at >= since)
    if until:
        conditions.append(AuditLog.created_at < until)
    return and_(*conditions) if conditions else None


def _row_dict(row: AuditLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "action": row.action,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "trace_id": row.trace_id,
        "result": row.result,
        "detail": row.detail,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_audit(
    session: AsyncSession,
    *,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: datetime | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按维度查审计（复盘/报表用），按 id 倒序。"""
    stmt = select(AuditLog).order_by(AuditLog.id.desc())
    where = audit_where(
        action=action,
        actor_type=actor_type,
        actor_id=actor_id,
        subject_type=subject_type,
        subject_id=subject_id,
        trace_id=trace_id,
        result=result,
        since=since,
    )
    if where is not None:
        stmt = stmt.where(where)
    rows = (await session.execute(stmt.limit(limit))).scalars()
    return [_row_dict(r) for r in rows]


async def list_audit_page(
    session: AsyncSession,
    *,
    page: int | None = 1,
    page_size: int | None = DEFAULT_PAGE_SIZE,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """服务端分页的审计检索：返回 `{items, total, page, page_size, total_pages}`。

    `total` 是**同一条 where** 下的全量条数（不是本页条数），`page` 越界收敛到
    最后一页（`shared.kernel.pagination` 口径），因此前端翻页永不空转。
    """
    safe_page, safe_size = clamp(page, page_size)
    where = audit_where(
        action=action,
        actor_type=actor_type,
        actor_id=actor_id,
        subject_type=subject_type,
        subject_id=subject_id,
        trace_id=trace_id,
        result=result,
        since=since,
        until=until,
    )
    count_stmt = select(func.count()).select_from(AuditLog)
    rows_stmt = select(AuditLog).order_by(AuditLog.id.desc())
    if where is not None:
        count_stmt = count_stmt.where(where)
        rows_stmt = rows_stmt.where(where)
    total = int(await session.scalar(count_stmt) or 0)
    meta = page_meta(safe_page, safe_size, total)
    offset = (meta["page"] - 1) * safe_size
    rows = (await session.execute(rows_stmt.offset(offset).limit(safe_size))).scalars()
    return {"items": [_row_dict(r) for r in rows], **meta}

