"""在已落库的可见对话里按原话检索（`session_search`）。

`docs/design/agent-proactive-memory.md` §9：用户与 agent 自己的**可见最终答复**都要能查，
但只能查调用方原本就看得见的那条线：

- `scope="private"`：该 agent 与 owner 的私聊（`chat_message`）；
- `scope="room"`：指定群房间（`chat_room_message`），服务端先确认「房间属于该 owner 且
  agent 是成员」，缺失/伪造 `room_id` 一律 404，不靠 prompt 约束。

只返回片段与元信息（id/角色/时间/是否撤回/上下文条数），不返回整段正文；`system`
消息、进度/心跳、内部工具原文不在检索范围（查询条件就只看 user/agent）。中文按
PostgreSQL 现有能力做子串匹配，**不引入向量/Embedding**。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.agent.domain.memory_query import query_terms
from app.agent.domain.session_digest import VisibleMessage
from app.agent.domain.session_recall import snippet
from app.shared.kernel.errors import InvalidArgument, NotFound

MAX_QUERY_CHARS = 200
MAX_LIMIT = 50
DEFAULT_LIMIT = 20
DEFAULT_CONTEXT = 1
MAX_CONTEXT = 2


class ConversationSearchRepository(Protocol):
    async def search_messages(
        self,
        *,
        agent_id: UUID | None,
        query: str,
        line: str,
        since: datetime | None = None,
        until: datetime | None = None,
        role: str | None = None,
        limit: int = 20,
        offset: int = 0,
        queries: Sequence[str] | None = None,
    ) -> list[VisibleMessage]: ...
    async def neighbors(
        self,
        *,
        agent_id: UUID | None,
        line: str,
        seq: int,
        before: int = 1,
        after: int = 1,
    ) -> list[VisibleMessage]: ...
    async def room_visible_to_agent(
        self, *, room_id: int, agent_id: UUID, owner_user_id: UUID
    ) -> bool: ...
    async def room_owned_by_user(self, *, room_id: int, owner_user_id: UUID) -> bool: ...


def _matched_snippet(content: str, query: str, terms: Sequence[str] = ()) -> str:
    """用实际命中的候选词生成片段：口语原句没字面命中时，别退回「开头 160 字」。"""
    folded = content.casefold()
    for term in (query, *terms):
        if term and term.casefold() in folded:
            return snippet(content, term)
    return snippet(content, query)


def hit_dict(
    hit: VisibleMessage,
    *,
    line: str,
    query: str,
    terms: Sequence[str] = (),
) -> dict:
    return {
        "message_id": hit.seq,
        "role": hit.role,
        "created_at": hit.created_at.isoformat(),
        # 撤回消息只回标识与状态；正文留在原表做审计，读侧一律不下发。
        "snippet": "" if hit.recalled else _matched_snippet(hit.content, query, terms),
        "line": line,
        "conversation_id": hit.conversation_id,
        "room_id": hit.room_id,
        "recalled": hit.recalled,
        "redacted": hit.recalled,
    }


@dataclass(slots=True)
class SearchConversations:
    """原话检索：只查当前 agent 的一条可见会话线，按时间倒序分页。"""

    repo: ConversationSearchRepository
    clock: Callable[[], datetime] | None = None

    async def execute(
        self,
        agent_id: UUID | None,
        *,
        owner_user_id: UUID | None,
        q: str,
        scope: str = "private",
        room_id: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        role: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        context: int = DEFAULT_CONTEXT,
        line: str | None = None,
    ) -> dict[str, Any]:
        query = (q or "").strip()
        if not query:
            raise InvalidArgument("查询不能为空")
        if len(query) > MAX_QUERY_CHARS:
            raise InvalidArgument(f"查询最多 {MAX_QUERY_CHARS} 字")
        if scope not in {"private", "room"}:
            raise InvalidArgument("scope 只能是 private 或 room")
        if role is not None and role not in {"user", "agent"}:
            raise InvalidArgument("role 只能是 user 或 agent")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidArgument(f"limit 需在 1–{MAX_LIMIT}")
        if offset < 0:
            raise InvalidArgument("offset 不能为负")
        if since is not None and until is not None and since > until:
            raise InvalidArgument("since 不能晚于 until")
        context = max(0, min(int(context), MAX_CONTEXT))
        if scope == "room":
            if room_id is None:
                raise InvalidArgument("scope=room 需要 room_id")
            if owner_user_id is None:
                # 没有 owner 上下文就无法做房间归属校验；按不存在处理，不靠可填 room_id 授权。
                raise NotFound("房间不存在")
            visible = (
                await self.repo.room_visible_to_agent(
                    room_id=room_id, agent_id=agent_id, owner_user_id=owner_user_id
                )
                if agent_id is not None
                else await self.repo.room_owned_by_user(
                    room_id=room_id, owner_user_id=owner_user_id
                )
            )
            if not visible:
                raise NotFound("房间不存在")
            resolved_line = line or f"room:{room_id}"
            if resolved_line != f"room:{room_id}":
                raise InvalidArgument("line 与 room_id 不一致")
        else:
            if room_id is not None:
                raise InvalidArgument("scope=private 不接受 room_id")
            if agent_id is None:
                raise InvalidArgument("scope=private 需要 agent 上下文")
            resolved_line = ""

        # 房间线不按 agent 过滤（仓储对 room 线只用 room_id）；私聊线上面已保证有 agent。
        # 占位值是 UUID(int=0)，不会被当成别人的 agent 用。
        search_agent_id = agent_id if agent_id is not None else UUID(int=0)
        # 轻量归一化 + 小同义短语扩展（`memory_query`）：仍只匹配本来可见的那条线，
        # 权限/房间归属已在上面校验，仓储查询不改范围过滤。
        terms = query_terms(query)
        rows = await self.repo.search_messages(
            agent_id=search_agent_id,
            query=query,
            line=resolved_line,
            since=since,
            until=until,
            role=role,
            # 多取一条只用于判断 `has_more`：刚好整除时不能把「没有下一页」报成有。
            limit=limit + 1,
            offset=offset,
            queries=terms,
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items: list[dict] = []
        for row in rows:
            item = hit_dict(row, line=resolved_line, query=query, terms=terms)
            if context:
                around = await self.repo.neighbors(
                    agent_id=search_agent_id,
                    line=resolved_line,
                    seq=row.seq,
                    before=context,
                    after=context,
                )
                item["context"] = [
                    {
                        "message_id": neighbour.seq,
                        "role": neighbour.role,
                        "created_at": neighbour.created_at.isoformat(),
                        "snippet": ""
                        if neighbour.recalled
                        else snippet(neighbour.content, "", max_chars=80),
                        "recalled": neighbour.recalled,
                        "redacted": neighbour.recalled,
                    }
                    for neighbour in around
                ]
                item["context_count"] = len(around)
            items.append(item)
        return {
            "query": query,
            "scope": scope,
            "line": resolved_line,
            "room_id": room_id,
            "count": len(items),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "items": items,
            "note": "只含你本来可见的 user/agent 消息片段；已撤回的只给标识与时间，正文不展示。",
        }
