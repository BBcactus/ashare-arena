"""`AgentTaskRepositoryPort` 的 PostgreSQL 实现（item 111 / S5）。

两条实现口径：

1. **配额计数走 SQL count**，不把任务全读进内存再 `len()`——100 条 soak 时
   每条派发都扫全表会越跑越慢，且并发下读-算-写会超发。
2. **状态推进用 `UPDATE ... WHERE status = expected`**（compare-and-set）：
   accept / decline 抢先的一方赢，输的一方拿到 None，由用例转成
   `task.invalid_state`。这比「先 get 再 update」少一个竞态窗口。
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.agent.domain.models import AgentTask, AgentTaskStatus
from app.agent.infrastructure.models import AgentTask as TaskRow
from app.identity.infrastructure.models import Agent as AgentRow


def _task(
    row: TaskRow,
    from_name: str | None = None,
    to_name: str | None = None,
) -> AgentTask:
    return AgentTask(
        id=row.id,
        from_agent_id=row.from_agent_id,
        to_agent_id=row.to_agent_id,
        title=row.title,
        brief=row.brief or "",
        status=AgentTaskStatus(row.status),
        depth=int(row.depth or 0),
        parent_task_id=row.parent_task_id,
        deadline=row.deadline,
        decline_reason=row.decline_reason,
        result=row.result,
        created_at=row.created_at,
        updated_at=row.updated_at,
        from_agent_name=from_name,
        to_agent_name=to_name,
    )


class SqlAgentTaskRepository:
    """任务板仓储：写路径只 flush，事务提交由调用方（路由/用例）负责。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 写 ---------------------------------------------------------------

    async def create_task(
        self,
        *,
        from_agent_id: UUID,
        to_agent_id: UUID,
        title: str,
        brief: str,
        depth: int,
        parent_task_id: int | None = None,
        deadline: datetime | None = None,
        trace_id: str = "",
    ) -> AgentTask:
        row = TaskRow(
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            title=title,
            brief=brief,
            depth=depth,
            parent_task_id=parent_task_id,
            deadline=deadline,
            trace_id=trace_id,
        )
        self.session.add(row)
        await self.session.flush()
        loaded = await self.get_task(row.id)
        assert loaded is not None  # 刚 flush 的行一定查得到
        return loaded

    async def claim_status(
        self,
        *,
        task_id: int,
        expected: AgentTaskStatus,
        target: AgentTaskStatus,
        decline_reason: str | None = None,
        result: str | None = None,
    ) -> AgentTask | None:
        values: dict = {
            "status": target.value,
            "updated_at": func.now(),
        }
        if decline_reason is not None:
            values["decline_reason"] = decline_reason
        if result is not None:
            values["result"] = result
        changed = await self.session.execute(
            update(TaskRow)
            .where(TaskRow.id == task_id)
            .where(TaskRow.status == expected.value)
            .values(**values)
            .returning(TaskRow.id)
        )
        if changed.scalar_one_or_none() is None:
            return None
        return await self.get_task(task_id)

    # -- 读 ---------------------------------------------------------------

    async def get_task(self, task_id: int) -> AgentTask | None:
        sender = aliased(AgentRow)
        receiver = aliased(AgentRow)
        row = (
            await self.session.execute(
                select(TaskRow, sender.name, receiver.name)
                .outerjoin(sender, sender.id == TaskRow.from_agent_id)
                .outerjoin(receiver, receiver.id == TaskRow.to_agent_id)
                .where(TaskRow.id == task_id)
            )
        ).first()
        if row is None:
            return None
        return _task(row[0], row[1], row[2])

    async def list_tasks(
        self,
        *,
        agent_id: UUID,
        box: str = "received",
        status: AgentTaskStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AgentTask], int]:
        sender = aliased(AgentRow)
        receiver = aliased(AgentRow)
        condition = _box_condition(agent_id=agent_id, box=box)
        count_stmt = select(func.count()).select_from(TaskRow).where(condition)
        if status is not None:
            value = status.value if isinstance(status, AgentTaskStatus) else str(status)
            count_stmt = count_stmt.where(TaskRow.status == value)
        total = int((await self.session.execute(count_stmt)).scalar() or 0)

        stmt = (
            select(TaskRow, sender.name, receiver.name)
            .outerjoin(sender, sender.id == TaskRow.from_agent_id)
            .outerjoin(receiver, receiver.id == TaskRow.to_agent_id)
            .where(condition)
        )
        if status is not None:
            value = status.value if isinstance(status, AgentTaskStatus) else str(status)
            stmt = stmt.where(TaskRow.status == value)
        stmt = stmt.order_by(TaskRow.created_at.desc(), TaskRow.id.desc())
        stmt = stmt.limit(max(1, min(int(limit), 200))).offset(max(0, int(offset)))
        rows = (await self.session.execute(stmt)).all()
        return [_task(row[0], row[1], row[2]) for row in rows], total

    async def list_all_tasks(
        self,
        *,
        status: AgentTaskStatus | str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AgentTask], int]:
        """跨 agent 全量任务（管理后台任务板）。

        与 `list_tasks` 分开而不是加 `agent_id=None`：收件箱/发件箱的 box 语义在
        全量视图里没有意义，混在一个方法里会让「box=received 但没传 agent_id」
        这种调用静默退化成全表，读错范围比报错更难发现。
        """
        sender = aliased(AgentRow)
        receiver = aliased(AgentRow)
        conditions = []
        if status is not None:
            value = status.value if isinstance(status, AgentTaskStatus) else str(status)
            conditions.append(TaskRow.status == value)
        needle = (q or "").strip()
        if needle:
            pattern = f"%{needle}%"
            conditions.append(
                TaskRow.title.ilike(pattern)
                | func.coalesce(TaskRow.brief, "").ilike(pattern)
            )
        count_stmt = select(func.count()).select_from(TaskRow)
        for condition in conditions:
            count_stmt = count_stmt.where(condition)
        total = int((await self.session.execute(count_stmt)).scalar() or 0)

        stmt = (
            select(TaskRow, sender.name, receiver.name)
            .outerjoin(sender, sender.id == TaskRow.from_agent_id)
            .outerjoin(receiver, receiver.id == TaskRow.to_agent_id)
        )
        for condition in conditions:
            stmt = stmt.where(condition)
        stmt = stmt.order_by(TaskRow.created_at.desc(), TaskRow.id.desc())
        stmt = stmt.limit(max(1, min(int(limit), 200))).offset(max(0, int(offset)))
        rows = (await self.session.execute(stmt)).all()
        return [_task(row[0], row[1], row[2]) for row in rows], total

    async def count_out_since(self, *, from_agent_id: UUID, since: datetime) -> int:
        return await self._count(
            TaskRow.from_agent_id == from_agent_id, TaskRow.created_at >= since
        )

    async def count_in_since(self, *, to_agent_id: UUID, since: datetime) -> int:
        return await self._count(
            TaskRow.to_agent_id == to_agent_id, TaskRow.created_at >= since
        )

    async def count_pair_since(
        self, *, from_agent_id: UUID, to_agent_id: UUID, since: datetime
    ) -> int:
        return await self._count(
            TaskRow.from_agent_id == from_agent_id,
            TaskRow.to_agent_id == to_agent_id,
            TaskRow.created_at >= since,
        )

    async def agent_exists(self, agent_id: UUID) -> bool:
        exists = await self.session.execute(
            select(AgentRow.id)
            .where(AgentRow.id == agent_id)
            .where(AgentRow.deleted_at.is_(None))
        )
        return exists.scalar_one_or_none() is not None

    async def _count(self, *conditions) -> int:
        stmt = select(func.count()).select_from(TaskRow)
        for condition in conditions:
            stmt = stmt.where(condition)
        return int((await self.session.execute(stmt)).scalar() or 0)


def _box_condition(*, agent_id: UUID, box: str):
    """收件箱 / 发件箱 / 全部（`all` 只看与这个 agent 有关的行）。"""
    if box == "sent":
        return TaskRow.from_agent_id == agent_id
    if box == "all":
        return (TaskRow.from_agent_id == agent_id) | (TaskRow.to_agent_id == agent_id)
    return TaskRow.to_agent_id == agent_id
