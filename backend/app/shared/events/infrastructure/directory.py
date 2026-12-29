"""事件域的两个只读投影：`AgentDirectoryPort`（取 agent 身份）与
`AccountAudiencePort`（取账户归哪些 agent）。

`agent` 表归 identity 域、`agent_account_binding` 归 trading 域：跨域刻意不 import
对方的 ORM，也不加 FK，只按表名引用（与 `sql_store._AGENT_IDS` 同口径）。两条口径
由此而来：

- **批量**：一次 `IN (...)` 查完当前页，不逐行 `session.get`（订阅清单是列表页，N+1 会在
  每页 50 行时放大成 51 次往返）；
- **查不到就缺席**：软删残留 / 行已物理删除时，该 id 不出现在返回的 dict 里，上层据此
  给 `agent_name: null`——**不拿 id 冒充名字**，否则「谁订阅的」这个问题会被假名字污染。

`AccountAudiencePort` 用于 `trading.*` / `risk.*` 事件的按账户投递：
**一条 join SQL 取完**，不先查绑定再逐个查 agent（N+1）；已 `disabled` 的 agent 和已撤销
（`revoked_at` 非空）的绑定都不算在册——被停用的 agent 不该再被唤醒。
"""
from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.ports import AgentSummary

_AGENTS = table(
    "agent",
    column("id"),
    column("name"),
    column("status"),
    column("owner_user_id"),
)
# `user_account` 归 identity 域：同样只按表名引用，用于把 owner_user_id 翻成登录名。
_ACCOUNTS = table("user_account", column("id"), column("username"))
_OWNERSHIP = table(
    "agent",
    column("id"),
    column("owner_user_id"),
    column("deleted_at"),
)

_BINDINGS = table(
    "agent_account_binding",
    column("account_id"),
    column("agent_id"),
    column("revoked_at"),
)


class SqlAgentDirectory:
    """`AgentDirectoryPort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentSummary]:
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(
                    _AGENTS.c.id,
                    _AGENTS.c.name,
                    _AGENTS.c.status,
                    _ACCOUNTS.c.username,
                ).select_from(
                    _AGENTS.outerjoin(
                        _ACCOUNTS, _ACCOUNTS.c.id == _AGENTS.c.owner_user_id
                    )
                ).where(_AGENTS.c.id.in_(ids))
            )
        ).all()
        return {
            row.id: AgentSummary(
                agent_id=row.id,
                name=row.name,
                status=row.status,
                owner_username=row.username,
            )
            for row in rows
        }

    async def owned_by(self, agent_id: UUID, owner_user_id: UUID) -> bool:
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


class SqlAccountAudience:
    """`AccountAudiencePort` 的 PostgreSQL 实现：账户 → 在用且 active 的 agent 集合。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def agents_for_account(self, account_id: UUID) -> set[UUID]:
        stmt = (
            select(_BINDINGS.c.agent_id)
            .select_from(
                _BINDINGS.join(_AGENTS, _AGENTS.c.id == _BINDINGS.c.agent_id)
            )
            .where(
                _BINDINGS.c.account_id == account_id,
                _BINDINGS.c.revoked_at.is_(None),
                _AGENTS.c.status == "active",
            )
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return {row for row in rows}


_ROOM_MEMBERS = table(
    "chat_room_member",
    column("room_id"),
    column("agent_id"),
)
_ROOMS = table(
    "chat_room",
    column("id"),
    column("archived_at"),
)


class SqlDeliveryScope:
    """投递授权（`domain/authorization.py`）的只读投影。

    `agent` / `chat_room*` 分别归 identity 与 agent 域：跨域只按表名引用，不 import
    对方 ORM（与 `SqlAgentDirectory` / `SqlAccountAudience` 同口径）。
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def owners_of(self, agent_ids: Sequence[UUID]) -> dict[UUID, UUID | None]:
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(_OWNERSHIP.c.id, _OWNERSHIP.c.owner_user_id).where(
                    _OWNERSHIP.c.id.in_(ids),
                    _OWNERSHIP.c.deleted_at.is_(None),
                )
            )
        ).all()
        return {row.id: row.owner_user_id for row in rows}

    async def room_member_ids(self, room_id: int) -> frozenset[UUID]:
        stmt = (
            select(_ROOM_MEMBERS.c.agent_id)
            .select_from(
                _ROOM_MEMBERS.join(_ROOMS, _ROOMS.c.id == _ROOM_MEMBERS.c.room_id)
            )
            .where(
                _ROOM_MEMBERS.c.room_id == room_id,
                _ROOMS.c.archived_at.is_(None),
            )
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return frozenset(rows)


class SqlRoomAudience:
    """`chat_room_member` 的只读投影：读者在哪些房间里（事件可见性用，item 92 P2-2）。

    房间事件（`room.message` / `room.mention` / `room.digest`）的 payload 带聊天
    全文、subject 是房间而不是 agent：读侧必须按成员判定，否则任何 agent 都能读到
    别人房间的事件。`chat_room_member` 归 agent 域，这里按表名只读，不 import 对方
    ORM（与 `SqlAccountAudience` 同口径）。
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def room_ids_for_agent(self, agent_id: UUID) -> frozenset[int]:
        stmt = select(_ROOM_MEMBERS.c.room_id).where(
            _ROOM_MEMBERS.c.agent_id == agent_id
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return frozenset(int(room_id) for room_id in rows)


__all__ = [
    "SqlAccountAudience",
    "SqlAgentDirectory",
    "SqlDeliveryScope",
    "SqlRoomAudience",
]
