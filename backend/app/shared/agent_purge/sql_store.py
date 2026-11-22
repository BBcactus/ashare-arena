"""`AgentPurgePort` 的 PostgreSQL 实现：只按表名/列名拼 SQL。

刻意不 import 任何域的 ORM：那会把 identity 与十几个域焊死，也让迁移顺序变成
import 顺序的隐式依赖。表不存在时这里不会在 import 期报错——SQL 在真正删除时
才会失败，而调用方只在已经确认过 `agent` 行存在之后才走到这里。

三个 `*_statements` 是纯函数：`SqlAgentPurge` 只是执行它们，测试可以拿同一批
statement 在 SQLite 上跑，断言"预设 role/playbook 不会被带走""audit/event 不动"。
"""
from __future__ import annotations

from sqlalchemy import Delete, Select, column, delete, func, literal, select, table, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.agent_purge.domain import (
    HISTORY_TABLES,
    OWNED_TABLES,
    RUNTIME_TABLES,
    AgentPurgeReport,
)

_AGENT = table("agent", column("id"))
_TABLES = {
    name: table(name, column("agent_id"))
    for name in (*HISTORY_TABLES, *OWNED_TABLES, *RUNTIME_TABLES)
}


def inspect_statement(agent_id: int) -> Select[tuple[str, int]]:
    """每张历史表一行计数，`UNION ALL` 一次往返拿全。"""
    parts = [
        select(literal(name).label("table_name"), func.count().label("rows"))
        .select_from(_TABLES[name])
        .where(_TABLES[name].c.agent_id == agent_id)
        for name in HISTORY_TABLES
    ]
    return union_all(*parts)


def runtime_delete_statements(agent_id: int) -> list[Delete]:
    return [delete(_TABLES[name]).where(_TABLES[name].c.agent_id == agent_id) for name in RUNTIME_TABLES]


def owned_delete_statements(agent_id: int) -> list[Delete]:
    return [delete(_TABLES[name]).where(_TABLES[name].c.agent_id == agent_id) for name in OWNED_TABLES]


def hard_delete_statement(agent_id: int) -> Delete:
    return delete(_AGENT).where(_AGENT.c.id == agent_id)


class SqlAgentPurge:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def inspect(self, agent_id: int) -> AgentPurgeReport:
        rows = (await self.session.execute(inspect_statement(agent_id))).all()
        counts = {str(row.table_name): int(row.rows) for row in rows if int(row.rows) > 0}
        return AgentPurgeReport(has_history=bool(counts), counts=counts)

    async def purge_runtime(self, agent_id: int) -> int:
        deleted = 0
        for statement in runtime_delete_statements(agent_id):
            result = await self.session.execute(statement)
            deleted += int(result.rowcount or 0)
        return deleted

    async def purge_owned(self, agent_id: int) -> int:
        deleted = 0
        for statement in owned_delete_statements(agent_id):
            result = await self.session.execute(statement)
            deleted += int(result.rowcount or 0)
        return deleted

    async def hard_delete(self, agent_id: int) -> None:
        await self.session.execute(hard_delete_statement(agent_id))


__all__ = [
    "SqlAgentPurge",
    "hard_delete_statement",
    "inspect_statement",
    "owned_delete_statements",
    "runtime_delete_statements",
]
