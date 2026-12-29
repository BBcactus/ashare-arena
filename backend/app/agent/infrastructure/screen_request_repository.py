"""`screen_request` 表仓储（选股请求状态机，链路 A）。

只做持久化与只读投影：状态机、幂等与限流判断都在
`app/agent/application/screen_requests.py`；`wake_id` 取自事件发布的 `wake_queue`
行（跨域只读投影），`agent_online` 只读 `bridge_channel.last_seen_at`。
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, Column, DateTime, Uuid, desc, func, select, table, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.screen_requests import (
    STATUS_EXPIRED,
    STATUS_PENDING,
    ScreenRequestRecord,
    pending_quota_lock_key,
)
from app.agent.infrastructure.models import ScreenRequest
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record

#: 事件发布后回填 `wake_id` 用的只读投影（不 import 事件域 ORM）。
_WAKE_QUEUE = table(
    "wake_queue",
    Column("id", BigInteger),
    Column("event_id", BigInteger),
    Column("agent_id", Uuid),
)

_BRIDGE_CHANNEL = table(
    "bridge_channel",
    Column("agent_id", Uuid),
    Column("last_seen_at", DateTime(timezone=True)),
)


def _record(row: ScreenRequest) -> ScreenRequestRecord:
    return ScreenRequestRecord(
        id=row.id,
        request_id=row.request_id,
        user_id=row.user_id,
        agent_id=row.agent_id,
        question=row.question,
        client_request_id=row.client_request_id,
        status=row.status,
        parsed=row.parsed,
        parse_error=row.parse_error,
        wake_id=row.wake_id,
        event_id=row.event_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        expires_at=row.expires_at,
    )


class SqlScreenRequestRepository:
    """`ScreenRequestRepositoryPort` 的 SQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, request_id: UUID) -> ScreenRequestRecord | None:
        row = (
            await self.session.execute(
                select(ScreenRequest).where(ScreenRequest.request_id == request_id)
            )
        ).scalar_one_or_none()
        return _record(row) if row is not None else None

    async def get_by_client_id(
        self, *, user_id: UUID, client_request_id: str
    ) -> ScreenRequestRecord | None:
        row = (
            await self.session.execute(
                select(ScreenRequest).where(
                    ScreenRequest.user_id == user_id,
                    ScreenRequest.client_request_id == client_request_id,
                )
            )
        ).scalar_one_or_none()
        return _record(row) if row is not None else None

    async def add(
        self,
        *,
        request_id: UUID,
        user_id: UUID,
        agent_id: UUID,
        question: str,
        client_request_id: str | None,
        expires_at: datetime,
        trace_id: str,
    ) -> tuple[ScreenRequestRecord, bool]:
        """插入请求行；`(行投影, 是否真正新建)`。

        并发兜底（审计 P2-2）：上面用例层的 `get_by_client_id` 是 check-then-insert，
        两个并发请求会同时查不到；`ux_screen_request_client` 是最终裁判。带幂等键时
        用 SAVEPOINT 包住 flush——撞索引只回滚这一条插入，回查赢家行按幂等返回，
        外层事务（事件发布 / 审计）不会被污染。

        回查兜底依赖 PostgreSQL 默认的 READ COMMITTED：冲突解除后的新 SELECT 才能
        看到赢家已提交的行。若将来把事务隔离级别调到 REPEATABLE READ 及以上，这里
        必须改成 `INSERT ... ON CONFLICT DO NOTHING` + 独立查询（评审 F7）。
        """
        row = ScreenRequest(
            request_id=request_id,
            user_id=user_id,
            agent_id=agent_id,
            question=question,
            client_request_id=client_request_id,
            status=STATUS_PENDING,
            expires_at=expires_at,
        )
        if client_request_id is None:
            self.session.add(row)
            await self.session.flush()
            return _record(row), True
        try:
            async with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            if row in self.session:
                self.session.expunge(row)
            existing = await self.get_by_client_id(
                user_id=user_id, client_request_id=client_request_id
            )
            if existing is None:
                raise
            return existing, False
        return _record(row), True

    async def update_result(
        self,
        request_id: UUID,
        *,
        status: str,
        parsed: dict,
        parse_error: dict | None,
    ) -> ScreenRequestRecord | None:
        """pending → parsed/rejected/failed 的条件更新（状态机单向，审计 P2-3）。

        返回 `None` 表示行已不在 `pending`（被并发的提交或过期扫描迁移）；调用方
        应重读行状态后按「已过期 / 已有结果」答复，而不是覆盖别人的终态。
        """
        updated = (
            await self.session.execute(
                update(ScreenRequest)
                .where(
                    ScreenRequest.request_id == request_id,
                    ScreenRequest.status == STATUS_PENDING,
                )
                .values(
                    status=status,
                    parsed=parsed,
                    parse_error=parse_error,
                    updated_at=func.now(),
                )
                .returning(ScreenRequest.request_id)
            )
        ).scalar_one_or_none()
        await self.session.flush()
        if updated is None:
            return None
        record = await self.get(request_id)
        assert record is not None  # 刚更新过的行必然存在
        return record

    async def mark_expired(self, request_id: UUID) -> bool:
        """提交路径的 pending → expired 条件迁移（扫描路径走 `expire_pending`）。

        - 返回是否由本次调用完成迁移（`False` = 已被并发提交/扫描迁移，调用方应重读）；
        - 真正迁移时同事务写与扫描路径相同的 `screen.request.expire` 审计（评审 F2）：
          同一条状态迁移无论哪条路径先到都恰好留一条审计，重复调用不会重复写。
        """
        agent_id = (
            await self.session.execute(
                update(ScreenRequest)
                .where(
                    ScreenRequest.request_id == request_id,
                    ScreenRequest.status == STATUS_PENDING,
                )
                .values(status=STATUS_EXPIRED, updated_at=func.now())
                .returning(ScreenRequest.agent_id)
            )
        ).scalar_one_or_none()
        if agent_id is not None:
            await audit_record(
                self.session,
                AuditRecord(
                    actor_type="system",
                    actor_id="screen-request-expire",
                    action="screen.request.expire",
                    subject_type="screen_request",
                    subject_id=str(request_id),
                    result="success",
                    detail={"agent_id": str(agent_id)},
                ),
            )
        await self.session.flush()
        return agent_id is not None

    async def set_event_refs(
        self, request_id: UUID, *, event_id: int | None, wake_id: int | None
    ) -> None:
        await self.session.execute(
            update(ScreenRequest)
            .where(ScreenRequest.request_id == request_id)
            .values(event_id=event_id, wake_id=wake_id)
        )
        await self.session.flush()

    async def list_for_user(
        self,
        *,
        user_id: UUID,
        agent_id: UUID | None,
        status: str | None,
        limit: int,
    ) -> list[ScreenRequestRecord]:
        conditions = [ScreenRequest.user_id == user_id]
        if agent_id is not None:
            conditions.append(ScreenRequest.agent_id == agent_id)
        if status is not None:
            conditions.append(ScreenRequest.status == status)
        rows = (
            await self.session.execute(
                select(ScreenRequest)
                .where(*conditions)
                .order_by(desc(ScreenRequest.created_at), desc(ScreenRequest.id))
                .limit(limit)
            )
        ).scalars()
        return [_record(row) for row in rows]

    async def lock_pending_quota(self, *, agent_id: UUID) -> None:
        """item 105：同一 agent 的「pending 计数 → 插入」串行化。

        `pg_advisory_xact_lock` 是数据库级事务锁（多 worker / 多进程共享），持有到
        本事务提交或回滚；并发创建者在锁上排队，等锁期间的后继事务提交后才轮到它
        计数，因此一定能看到前一个已提交的 pending 行。锁 key 按 agent 划分，不同
        agent 的创建互不阻塞（与 item 92 `lock_publish_quota` 同做法）。
        """
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(pending_quota_lock_key(agent_id), 0)
                )
            )
        )

    async def count_pending(self, *, user_id: UUID, agent_id: UUID) -> int:
        return int(
            (
                await self.session.execute(
                    select(func.count())
                    .select_from(ScreenRequest)
                    .where(
                        ScreenRequest.user_id == user_id,
                        ScreenRequest.agent_id == agent_id,
                        ScreenRequest.status == STATUS_PENDING,
                    )
                )
            ).scalar_one()
        )

    async def expire_pending(self, now: datetime) -> int:
        """单条条件更新完成过期迁移（审计 P2-3）：`RETURNING` 让「谁处理了哪些行」
        由数据库裁决。两路扫描并发时，后到的事务在行锁释放后重判 `status='pending'`，
        看不到已被置 expired 的行——每行只会被处理（与审计）一次。"""
        rows = (
            await self.session.execute(
                update(ScreenRequest)
                .where(
                    ScreenRequest.status == STATUS_PENDING,
                    ScreenRequest.expires_at <= now,
                )
                .values(status=STATUS_EXPIRED, updated_at=func.now())
                .returning(ScreenRequest.request_id, ScreenRequest.agent_id)
            )
        ).all()
        for request_id, agent_id in rows:
            await audit_record(
                self.session,
                AuditRecord(
                    actor_type="system",
                    actor_id="screen-request-expire",
                    action="screen.request.expire",
                    subject_type="screen_request",
                    subject_id=str(request_id),
                    result="success",
                    detail={"agent_id": str(agent_id)},
                ),
            )
        await self.session.flush()
        return len(rows)

    async def wake_id_for(self, *, event_id: int, agent_id: UUID) -> int | None:
        return (
            await self.session.execute(
                select(_WAKE_QUEUE.c.id)
                .where(
                    _WAKE_QUEUE.c.event_id == event_id,
                    _WAKE_QUEUE.c.agent_id == agent_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    async def listener_last_seen(self, agent_id: UUID) -> datetime | None:
        return (
            await self.session.execute(
                select(func.max(_BRIDGE_CHANNEL.c.last_seen_at)).where(
                    _BRIDGE_CHANNEL.c.agent_id == agent_id
                )
            )
        ).scalar_one_or_none()

    async def audit(self, entry: AuditRecord) -> None:
        await audit_record(self.session, entry)

    async def commit(self) -> None:
        await self.session.commit()


__all__ = ["SqlScreenRequestRepository"]
