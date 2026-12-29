"""Agent 的账户作用域解析（只读投影）。

买入场景在**下单之前**的首轮输入里准备习惯，此时还没有工具参数里的 `account_id`。
解析顺序：唤醒载荷显式 `account_id` → 触发文本里明确点名的已绑定账户（id 或名称，
多个有歧义则放弃）→ 未点名时按平台默认口径兜底到默认个人账户。这样指向非默认账户
的指令不会注入默认账户的账户级习惯；比赛账户永不作为隐式兜底。没有绑定返回 `None`，
场景准备只按 agent 作用域进行。
"""
from __future__ import annotations

import re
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
    parts: list[str] = []
    # 议程到点（question/title/body）与自触发（reason）也属于触发文本：用户可能在议题里
    # 点名账户（「用备用账户买入」），不能因为事件不是群聊消息就当成没提账户。
    for field in ("question", "title", "body", "reason"):
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    directives = payload.get("directives")
    if isinstance(directives, list):
        for item in directives:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("content"), str):
                parts.append(str(item["content"]))
    return "\n".join(part for part in parts if part.strip())


_CLAUSE_SPLIT = re.compile(r"[，。；！？,.;!?\n]")
_ACCOUNT_NEGATION = re.compile(
    r"(?:不要|别|不用|勿|禁止|不许|不能|避免|先别|不选|不往|不要往|别往)"
    r"(?:使用|用|走|选|挑选|切换到|切到|下单到|下到|在|通过)?\s*$"
)


def _is_negated_before(clause: str, index: int) -> bool:
    """同一分句内、账户提及之前的否定词（如「不要用备用账户下单」）不算点名。"""
    return bool(_ACCOUNT_NEGATION.search(clause[:index]))


def _has_affirmative_mention(text: str, account_id: str, name: str) -> bool:
    """触发文本是否真的点名了该账户（排除只用来否定它的分句）。"""
    tokens = [token for token in (account_id.strip(), name.strip()) if token]
    for clause in _CLAUSE_SPLIT.split(text):
        for token in tokens:
            start = 0
            while True:
                index = clause.find(token, start)
                if index < 0:
                    break
                if not _is_negated_before(clause, index):
                    return True
                start = index + max(1, len(token))
    return False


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
        if _has_affirmative_mention(text, str(row.account_id), name):
            mentioned[str(row.account_id)] = row
    if len(mentioned) == 1:
        return next(iter(mentioned.values())).account_id
    if len(mentioned) > 1:
        return None
    for row in rows:
        if row.contest_id is None:
            return row.account_id
    return None
