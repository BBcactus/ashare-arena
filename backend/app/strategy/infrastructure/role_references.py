"""`RoleReferencePort` 的 SQLAlchemy 实现：只读写 identity 域的 `agent.role` 一列。

跨域刻意不 import 对方的 ORM，也不建 FK——`agent.role` 存的是角色**名字**（TEXT），
口径由 `docs/data-model.md` 固定。这里只做两件事（D4）：

- 反查「还有谁在用这个角色名」：删除前的引用检查；
- 按名字批量回写：角色改名时同事务同步，避免 agent 指向一个不存在的角色。

**不 commit**：与 `SqlRoleRepository.update/delete` 在同一个 session，由后者收口提交；
调用方（`UpdateRole` / `DeleteRole`）先在同一个用例里做同步/检查，再改角色行。

只算**活着的** agent（`deleted_at IS NULL`）：软删的 agent 不再下单，也没有 owner 会去
改它的档案；把它们算进引用里会让「删一个只有已删 agent 在用的角色」永远删不掉。
"""

from __future__ import annotations

from sqlalchemy import column, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.application.roles import RoleReference

_AGENTS = table(
    "agent",
    column("id"),
    column("name"),
    column("role"),
    column("owner_user_id"),
    column("deleted_at"),
)


class SqlRoleReferenceRepository:
    """`RoleReferencePort` 的 PostgreSQL 实现（identity.agent 只读投影 + 单列回写）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_agents(self, role_name: str) -> list[RoleReference]:
        rows = (
            await self.session.execute(
                select(_AGENTS.c.id, _AGENTS.c.name, _AGENTS.c.owner_user_id)
                .where(_AGENTS.c.role == role_name)
                .where(_AGENTS.c.deleted_at.is_(None))
                .order_by(_AGENTS.c.name)
            )
        ).all()
        return [
            RoleReference(
                agent_id=row.id, name=str(row.name), owner_user_id=row.owner_user_id
            )
            for row in rows
        ]

    async def rename(self, old_name: str, new_name: str) -> int:
        result = await self.session.execute(
            update(_AGENTS)
            .where(_AGENTS.c.role == old_name)
            .where(_AGENTS.c.deleted_at.is_(None))
            .values(role=new_name)
        )
        await self.session.flush()
        return int(result.rowcount or 0)


__all__ = ["SqlRoleReferenceRepository"]
