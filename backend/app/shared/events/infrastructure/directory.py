"""`AgentDirectoryPort` 的事件域实现：只读 `agent` 的 id / name / status。

`agent` 表归 identity 域：跨域刻意不 import 对方的 ORM，也不加 FK，只按表名引用
（与 `sql_store._AGENT_IDS` 同口径）。两条口径由此而来：

- **批量**：一次 `IN (...)` 查完当前页，不逐行 `session.get`（订阅清单是列表页，N+1 会在
  每页 50 行时放大成 51 次往返）；
- **查不到就缺席**：软删残留 / 行已物理删除时，该 id 不出现在返回的 dict 里，上层据此
  给 `agent_name: null`——**不拿 id 冒充名字**，否则「谁订阅的」这个问题会被假名字污染。
"""
from __future__ import annotations

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.ports import AgentSummary

_AGENTS = table("agent", column("id"), column("name"), column("status"))
_OWNERSHIP = table(
    "agent",
    column("id"),
    column("owner_user_id"),
    column("deleted_at"),
)


class SqlAgentDirectory:
    """`AgentDirectoryPort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_many(self, agent_ids: list[int]) -> dict[int, AgentSummary]:
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        rows = (
            await self.session.execute(select(_AGENTS).where(_AGENTS.c.id.in_(ids)))
        ).all()
        return {
            int(row.id): AgentSummary(
                agent_id=int(row.id), name=row.name, status=row.status
            )
            for row in rows
        }

    async def owned_by(self, agent_id: int, owner_user_id: int) -> bool:
        """这个 agent 是否属于该用户（软删视同不存在，与 `/my/agents` 口径一致）。

        共享内核不 import identity 的 domain/application，只按表名只读——与 `get_many`
        同一个理由：跨域读取不能把上层的 ORM 反向拖进 shared。
        """
        stmt = select(_OWNERSHIP.c.id).where(
            _OWNERSHIP.c.id == agent_id,
            _OWNERSHIP.c.owner_user_id == owner_user_id,
            _OWNERSHIP.c.deleted_at.is_(None),
        )
        return (await self.session.execute(stmt)).first() is not None


__all__ = ["SqlAgentDirectory"]
