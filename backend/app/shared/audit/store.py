"""审计落库（append-only，`docs/observability.md`）。

只 insert，不 update/delete：审计表是「发生过什么」的最终记账，
任何「改账」需求都靠新写一条记录表达，不靠改历史行。

ORM 定义在 `app.shared.infra.models.AuditLog`（横切表，与 `config` 同处），
这里只提供写入口与查询。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, column, func, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.context import current_client_meta
from app.shared.audit.records import HELD_ACCESS, ORDER_ACCESS_KEY, AuditRecord
from app.shared.infra.models import AuditLog
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, clamp, page_meta
from app.shared.kernel.time import to_beijing_iso
from app.shared.kernel.uuid_values import optional_uuid, uuid_strings


async def record(session: AsyncSession, entry: AuditRecord) -> AuditLog:
    """落一条审计（不 commit，随调用方事务一起提交）。

    调用方（几十处）都不带 `Request`，所以客户端 IP/UA 从请求上下文兜底：
    显式传了的优先，没传的取中间件灌进来的值，都没有就落 NULL。
    """
    meta = current_client_meta()
    row = AuditLog(
        actor_type=entry.actor_type,
        actor_id=str(entry.actor_id),
        action=entry.action,
        subject_type=entry.subject_type,
        subject_id=str(entry.subject_id) if entry.subject_id is not None else None,
        trace_id=entry.trace_id,
        result=entry.result,
        detail=uuid_strings(dict(entry.detail)),
        client_ip=entry.client_ip or meta.ip,
        user_agent=entry.user_agent or meta.user_agent,
    )
    session.add(row)
    await session.flush()
    return row



# History keeps its original IDs. Restrict the lookup by both row type and mapping kind.
_ID_MAP = table("identity_uuid_map", column("kind"), column("legacy_id"), column("value"))
_SUBJECT_KINDS = {
    "account": "capital_account",
    "capital_account": "capital_account",
    "user": "user_account",
    "principal": "principal",
    "agent": "agent",
}


def _identity_filter(id_column, type_column, value, kinds):
    direct = id_column == value
    parsed = optional_uuid(value)
    if parsed is None:
        return direct
    legacy = select(cast(_ID_MAP.c.legacy_id, String)).where(
        _ID_MAP.c.value == parsed,
        or_(*(and_(type_column == name, _ID_MAP.c.kind == kind)
              for name, kind in kinds.items())),
    )
    return or_(direct, id_column.in_(legacy))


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

    `list_audit` / `list_audit_page` / `count_audit` / `iter_audit_rows` 共用它，
    count 与数据页因此必然同一条件（两份 where 各自拼一次是分页 `total` 与实际行数
    对不上的经典来源，也是导出「命中数」与实际下发不一致的来源）。
    """
    conditions: list[ColumnElement[bool]] = []
    if action:
        conditions.append(AuditLog.action == action)
    if actor_type:
        conditions.append(AuditLog.actor_type == actor_type)
    if actor_id:
        conditions.append(_identity_filter(AuditLog.actor_id, AuditLog.actor_type, actor_id, {"agent": "agent", "owner": "user_account"}))
    if subject_type:
        conditions.append(AuditLog.subject_type == subject_type)
    if subject_id:
        conditions.append(_identity_filter(AuditLog.subject_id, AuditLog.subject_type, subject_id, _SUBJECT_KINDS))
    if trace_id:
        conditions.append(AuditLog.trace_id == trace_id)
    if result:
        conditions.append(AuditLog.result == result)
    if since:
        conditions.append(AuditLog.created_at >= since)
    if until:
        conditions.append(AuditLog.created_at < until)
    return and_(*conditions) if conditions else None


def audit_row_dict(row: AuditLog) -> dict[str, Any]:
    """一条审计的对外形状（检索页 / trace 视图 / 导出共用，别各自复制一份）。"""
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
        "created_at": to_beijing_iso(row.created_at) if row.created_at else None,
        # 历史行没有这两列的值 → None（不是空串：前端要能区分「不知道」和「空」）
        "client_ip": row.client_ip,
        "user_agent": row.user_agent,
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
    return [audit_row_dict(r) for r in rows]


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
    return {"items": [audit_row_dict(r) for r in rows], **meta}


async def count_audit(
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
    until: datetime | None = None,
) -> int:
    """同一套维度的命中条数（导出前判上限用，`audit_where` 保证口径与列表一致）。"""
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
    stmt = select(func.count()).select_from(AuditLog)
    if where is not None:
        stmt = stmt.where(where)
    return int(await session.scalar(stmt) or 0)


async def count_held_orders(
    session: AsyncSession, *, actor_id: str, since: datetime
) -> int:
    """某个 agent 在 `[since, ∞)` 内「平台唤醒后自主下单」的入队笔数（item 129 的 N 口径）。

    为什么数审计而不是数订单：`oms_order` 没有 origin/access 列（加列要动撮合写路径与历史
    数据），而下单成功审计与订单**同一事务**落库，`detail.access='held'` 就是「自主下的」的
    唯一权威标记。于是：拒单（result=rejected）天然不算，撤单是另一个 action 也不算，
    「一笔没成交的委托」算（它已经占了风控额度、冻结了资金）。
    """
    stmt = (
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == "place_order",
            AuditLog.result == "success",
            AuditLog.actor_id == actor_id,
            AuditLog.created_at >= since,
            AuditLog.detail[ORDER_ACCESS_KEY].astext == HELD_ACCESS,
        )
    )
    return int(await session.scalar(stmt) or 0)


async def list_audit_by_trace(
    session: AsyncSession, trace_id: str, *, limit: int = 500
) -> tuple[list[dict[str, Any]], bool]:
    """一条链路上的全部审计，**按 id 升序**（时间正序＝业务先后）。

    多取一条判截断：调用方不用再跑一次 count，`truncated` 也不会因为并发插入而不准。
    """
    stmt = (
        select(AuditLog)
        .where(AuditLog.trace_id == trace_id)
        .order_by(AuditLog.id.asc())
        .limit(limit + 1)
    )
    rows = list((await session.execute(stmt)).scalars())
    truncated = len(rows) > limit
    return [audit_row_dict(r) for r in rows[:limit]], truncated


async def iter_audit_rows(
    session: AsyncSession,
    *,
    batch_size: int = 1000,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """导出用流式读：按主键 keyset 分批（`id > last_id`），内存只压一个批次。

    不用 OFFSET：导出可能跨几万行，深分页每批都要重扫前面所有行。
    """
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
    last_id = 0
    while True:
        stmt = select(AuditLog).where(AuditLog.id > last_id)
        if where is not None:
            stmt = stmt.where(where)
        stmt = stmt.order_by(AuditLog.id.asc()).limit(batch_size)
        rows = list((await session.execute(stmt)).scalars())
        if not rows:
            return
        for row in rows:
            yield audit_row_dict(row)
        if len(rows) < batch_size:
            return
        last_id = rows[-1].id

