"""Agent 的账户作用域解析（只读投影）。

买入场景在**下单之前**的首轮输入里准备习惯，此时还没有工具参数里的 `account_id`。
解析顺序：唤醒载荷显式 `account_id` → 触发文本里明确点名的已绑定账户（id 或名称，
多个有歧义则放弃）→ 未点名时按平台默认口径兜底到默认个人账户。这样指向非默认账户
的指令不会注入默认账户的账户级习惯；比赛账户永不作为隐式兜底。没有绑定返回 `None`，
场景准备只按 agent 作用域进行。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

_ACCOUNTS = table(
    "capital_account",
    column("id"),
    column("name"),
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


async def _bound_accounts(session: AsyncSession, agent_id: UUID) -> list[Any]:
    return list(
        (
            await session.execute(
                select(
                    _BINDINGS.c.account_id,
                    _ACCOUNTS.c.name,
                    _ACCOUNTS.c.contest_id,
                )
                .join(_ACCOUNTS, _ACCOUNTS.c.id == _BINDINGS.c.account_id)
                .where(
                    _BINDINGS.c.agent_id == agent_id,
                    _BINDINGS.c.revoked_at.is_(None),
                    _ACCOUNTS.c.archived_at.is_(None),
                )
                .order_by(
                    _BINDINGS.c.is_default.desc(),
                    _BINDINGS.c.created_at.asc(),
                    _BINDINGS.c.id.asc(),
                )
            )
        ).all()
    )


def _trigger_text(payload: Mapping[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str) and content.strip():
        return content
    directives = payload.get("directives")
    if isinstance(directives, list):
        parts: list[str] = []
        for item in directives:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("content"), str):
                parts.append(str(item["content"]))
        return "\n".join(part for part in parts if part.strip())
    return ""


async def default_account_id(session: AsyncSession, agent_id: UUID) -> UUID | None:
    """默认个人账户；比赛账户永不作为隐式兜底（与 `_default_binding_account` 同口径）。"""
    for row in await _bound_accounts(session, agent_id):
        if row.contest_id is None:
            return row.account_id
    return None


async def resolve_buy_account_id(
    session: AsyncSession, agent_id: UUID, payload: Mapping[str, Any]
) -> UUID | None:
    """解析本轮买入指向的账户，避免把默认账户的账户级习惯注给别的账户。"""
    rows = await _bound_accounts(session, agent_id)
    if not rows:
        return None
    by_id = {str(row.account_id): row for row in rows}
    explicit = payload.get("account_id")
    if explicit:
        # 显式给了未绑定的 id 时不回退默认账户：宁可不注，也不注错账户。
        try:
            explicit_id = UUID(str(explicit))
        except ValueError:
            return None
        return explicit_id if str(explicit_id) in by_id else None
    text = _trigger_text(payload)
    mentioned: dict[str, Any] = {}
    for row in rows:
        name = str(row.name or "").strip()
        if str(row.account_id) in text or (name and name in text):
            mentioned[str(row.account_id)] = row
    if len(mentioned) == 1:
        return next(iter(mentioned.values())).account_id
    if len(mentioned) > 1:
        return None
    for row in rows:
        if row.contest_id is None:
            return row.account_id
    return None
