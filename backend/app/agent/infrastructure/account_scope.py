"""Agent 的默认账户作用域（只读投影）。

买入场景在**下单之前**的首轮输入里准备习惯，此时还没有 `account_id`。这里按绑定口径
取默认活跃账户（`is_default` 优先，其次 `created_at desc, id desc`），让账户级 buy
习惯能进入首轮，而不是等到下单回包才看见。没有绑定返回 `None`，场景准备只按 agent
作用域进行。
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

_ACCOUNTS = table(
    "capital_account",
    column("id"),
    column("contest_id"),
    column("archived_at"),
)

_BINDINGS = table(
    "agent_account_binding",
    column("id"),
    column("agent_id"),
    column("account_id"),
    column("is_default"),
    column("created_at"),
    column("revoked_at"),
)


async def default_account_id(session: AsyncSession, agent_id: UUID) -> UUID | None:
    """默认个人账户；比赛账户永不作为隐式兜底（与 `_default_binding_account` 同口径）。"""
    return (
        await session.execute(
            select(_BINDINGS.c.account_id)
            .join(_ACCOUNTS, _ACCOUNTS.c.id == _BINDINGS.c.account_id)
            .where(
                _BINDINGS.c.agent_id == agent_id,
                _BINDINGS.c.revoked_at.is_(None),
                _ACCOUNTS.c.contest_id.is_(None),
                _ACCOUNTS.c.archived_at.is_(None),
            )
            .order_by(
                _BINDINGS.c.is_default.desc(),
                _BINDINGS.c.created_at.asc(),
                _BINDINGS.c.id.asc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
