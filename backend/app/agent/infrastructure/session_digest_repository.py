"""会话摘要与在历史原话里检索的 PostgreSQL adapter。

两张表（`agent_session_digest` / `agent_session_digest_item`）只存任务状态与索引，
摘要正文同时写进 `agent_memory_file`（`memory/session/**.md`），所以用户端记忆文件视图、
版本与删除传播都能直接复用。这里**不判断权限**：调用方（application）先用身份/会话
作用域确认「这个人/这条线可见」，再把 `agent_id` + `line` 传进来；每条查询都带
`agent_id` 与 `line`/`room_id`，没有跨 agent 的入口。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.memory_query import query_terms
from app.agent.domain.session_digest import (
    MAX_DIGEST_MESSAGES,
    DigestMessage,
    DigestRecord,
    DigestState,
    VisibleMessage,
    build_structural_digest,
    is_session_path,
)
from app.agent.infrastructure.models import (
    AgentMemoryFile as AgentMemoryFileRow,
)
from app.agent.infrastructure.models import (
    AgentSessionDigest,
    AgentSessionDigestItem,
    ChatRoomMember,
)
from app.agent.infrastructure.models import (
    ChatMessage as ChatRow,
)
from app.agent.infrastructure.models import (
    ChatRoom as ChatRoomRow,
)
from app.agent.infrastructure.models import (
    ChatRoomMessage as MessageRow,
)
from app.shared.events.infrastructure.models import RunRecord as RunRecordRow

VISIBLE_ROLES = ("user", "agent")
DEFAULT_LEASE_SECONDS = 90


def _like(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _state(row: AgentSessionDigest) -> DigestState:
    return DigestState(
        agent_id=row.agent_id,
        line=row.line,
        room_id=row.room_id,
        visibility=row.visibility,
        last_seq=row.last_seq,
        pending_to_seq=row.pending_to_seq,
        state=row.state,
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        lease_until=row.lease_until,
        last_error=row.last_error,
        last_digest_path=row.last_digest_path,
        last_digest_at=row.last_digest_at,
        skipped_count=row.skipped_count,
        failure_count=row.failure_count,
        superseded_count=row.superseded_count,
    )


def _record(row: AgentSessionDigestItem) -> DigestRecord:
    return DigestRecord(
        id=row.id,
        agent_id=row.agent_id,
        line=row.line,
        room_id=row.room_id,
        visibility=row.visibility,
        start_seq=row.start_seq,
        end_seq=row.end_seq,
        path=row.path,
        content=row.content,
        status=row.status,
        generator=row.generator,
        dedupe_key=row.dedupe_key,
        created_at=row.created_at,
    )


def _visible(row: Any, *, room: bool) -> VisibleMessage:
    return VisibleMessage(
        seq=row.id,
        role=(row.sender_type if room else row.role),
        content=row.content,
        created_at=row.created_at,
        recalled=row.recalled_at is not None,
        conversation_id=None,
        room_id=row.room_id if room else None,
    )


class SqlSessionDigestRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 水位 -------------------------------------------------------------

    async def latest_provider_context_tokens(self, agent_id: UUID) -> int | None:
        """该 agent 最近一轮运行实报的 provider 上下文窗口（`run_record.context_size`）。

        只读运行时上报的非空正数，不按 agent/cli 猜默认窗口；NULL = 未观测到，交回
        domain 的 `DEFAULT_DIGEST_TOKENS` 兜底。
        """
        value = (
            await self.session.execute(
                select(RunRecordRow.context_size)
                .where(
                    RunRecordRow.agent_id == agent_id,
                    RunRecordRow.context_size.is_not(None),
                    RunRecordRow.context_size > 0,
                )
                .order_by(RunRecordRow.started_at.desc(), RunRecordRow.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return int(value) if value is not None else None

    async def get_state(self, agent_id: UUID, line: str) -> DigestState | None:
        row = (
            await self.session.execute(
                select(AgentSessionDigest).where(
                    AgentSessionDigest.agent_id == agent_id,
                    AgentSessionDigest.line == line,
                )
            )
        ).scalar_one_or_none()
        return _state(row) if row is not None else None

    async def list_states(self, agent_id: UUID) -> list[DigestState]:
        rows = (
            await self.session.execute(
                select(AgentSessionDigest)
                .where(AgentSessionDigest.agent_id == agent_id)
                .order_by(AgentSessionDigest.line)
            )
        ).scalars()
        return [_state(row) for row in rows]

    async def ensure_state(
        self,
        *,
        agent_id: UUID,
        line: str,
        room_id: int | None,
        visibility: str,
        now: datetime,
    ) -> DigestState:
        """缺行就建（idle，水位 0）；已有行不改。唯一键兜并发。"""
        await self.session.execute(
            pg_insert(AgentSessionDigest)
            .values(
                agent_id=agent_id,
                line=line,
                room_id=room_id,
                visibility=visibility,
                state="idle",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_agent_session_digest_agent_line")
        )
        state = await self.get_state(agent_id, line)
        if state is None:  # pragma: no cover - 唯一键冲突后必然能读到
            raise RuntimeError("agent_session_digest 行创建失败")
        return state

    async def mark_pending(
        self,
        *,
        agent_id: UUID,
        line: str,
        room_id: int | None,
        visibility: str,
        cutoff_seq: int,
        now: datetime,
    ) -> DigestState:
        """登记「有新区间要摘要」。水位只进不退：`pending_to_seq` 取最大值。"""
        await self.ensure_state(
            agent_id=agent_id,
            line=line,
            room_id=room_id,
            visibility=visibility,
            now=now,
        )
        await self.session.execute(
            update(AgentSessionDigest)
            .where(
                AgentSessionDigest.agent_id == agent_id,
                AgentSessionDigest.line == line,
            )
            .values(
                pending_to_seq=func.greatest(
                    func.coalesce(AgentSessionDigest.pending_to_seq, 0), cutoff_seq
                ),
                state=case(
                    (AgentSessionDigest.state == "running", "running"),
                    else_="pending",
                ),
                next_attempt_at=func.coalesce(
                    AgentSessionDigest.next_attempt_at, now
                ),
                updated_at=now,
            )
        )
        state = await self.get_state(agent_id, line)
        assert state is not None
        return state

    async def list_due(self, now: datetime, *, limit: int = 20) -> list[DigestState]:
        """可跑的线：有待办、到了重试时间、没被别人租着。按登记顺序（旧的先跑）。"""
        rows = (
            await self.session.execute(
                select(AgentSessionDigest)
                .where(
                    AgentSessionDigest.pending_to_seq.is_not(None),
                    AgentSessionDigest.state.in_(("pending", "failed")),
                    or_(
                        AgentSessionDigest.next_attempt_at.is_(None),
                        AgentSessionDigest.next_attempt_at <= now,
                    ),
                    or_(
                        AgentSessionDigest.lease_until.is_(None),
                        AgentSessionDigest.lease_until < now,
                    ),
                )
                .order_by(AgentSessionDigest.updated_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
        return [_state(row) for row in rows]

    async def claim(
        self, agent_id: UUID, line: str, now: datetime, *, lease_seconds: int = DEFAULT_LEASE_SECONDS
    ) -> DigestState | None:
        """加租约并置 running；已被别人租着/已完成则返回 None（不抢）。"""
        row = (
            await self.session.execute(
                select(AgentSessionDigest)
                .where(
                    AgentSessionDigest.agent_id == agent_id,
                    AgentSessionDigest.line == line,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.pending_to_seq is None:
            return None
        if row.state == "running" and row.lease_until is not None and row.lease_until >= now:
            return None
        row.state = "running"
        row.lease_until = now + timedelta(seconds=lease_seconds)
        row.updated_at = now
        await self.session.flush()
        return _state(row)

    async def finish(
        self,
        *,
        agent_id: UUID,
        line: str,
        room_id: int | None,
        visibility: str,
        start_seq: int,
        end_seq: int,
        path: str,
        content: str,
        generator: str,
        dedupe_key: str,
        now: datetime,
    ) -> tuple[DigestRecord, bool]:
        """写水位 + 摘要文件 + 条目；返回 `(record, superseded)`。

        `superseded=True` 表示这条摘要已经过期（同线已有更远的摘要落库）：保留为
        `outdated` 证据，但不回退水位、不替代新摘要（乱序/迟到不覆盖）。
        """
        state = (
            await self.session.execute(
                select(AgentSessionDigest)
                .where(
                    AgentSessionDigest.agent_id == agent_id,
                    AgentSessionDigest.line == line,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        stale = state is not None and state.last_seq >= end_seq
        existing = (
            await self.session.execute(
                select(AgentSessionDigestItem).where(
                    AgentSessionDigestItem.dedupe_key == dedupe_key
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if state is not None:
                state.state = "idle" if state.pending_to_seq is None else "pending"
                state.lease_until = None
                state.attempts = 0
                state.last_error = None
                state.updated_at = now
            return _record(existing), stale
        status = "outdated" if stale else "active"
        row = AgentSessionDigestItem(
            agent_id=agent_id,
            line=line,
            room_id=room_id,
            visibility=visibility,
            start_seq=start_seq,
            end_seq=end_seq,
            path=path,
            content=content,
            status=status,
            generator=generator,
            dedupe_key=dedupe_key,
            created_at=now,
            updated_at=now,
        )
        self.session.add(row)
        await self.session.flush()
        if not stale:
            await self._write_memory_file(agent_id=agent_id, path=path, content=content, now=now)
            # 只有**区间重叠**才替代；按页推进出来的 [1,400]、[401,800] 是两段
            # 互不重叠的新内容，必须同时有效，不能被后一段顶成 superseded。
            superseded = await self.session.execute(
                update(AgentSessionDigestItem)
                .where(
                    AgentSessionDigestItem.agent_id == agent_id,
                    AgentSessionDigestItem.line == line,
                    AgentSessionDigestItem.id != row.id,
                    AgentSessionDigestItem.status == "active",
                    AgentSessionDigestItem.path != path,
                    AgentSessionDigestItem.start_seq <= end_seq,
                    AgentSessionDigestItem.end_seq >= start_seq,
                )
                .values(status="superseded", updated_at=now)
                .returning(AgentSessionDigestItem.id, AgentSessionDigestItem.path)
            )
            superseded_rows = list(superseded)
            # 条目状态与 `agent_memory_file` 的 frontmatter 必须同步：`memory_search`
            # 读的是文件头，只改条目会让旧摘要继续以 status: active 被当成现行。
            for old_path in {item.path for item in superseded_rows}:
                if old_path != path:
                    await self._set_memory_file_status(
                        agent_id=agent_id, path=old_path, status="superseded", now=now
                    )
            superseded_count = len(superseded_rows)
            if state is not None:
                state.last_seq = max(state.last_seq, end_seq)
                # 任务跑的时候可能又登记了更远的区间（cutoff 冻结在 claim 时刻）：
                # 只清掉已覆盖的部分，剩下的留给下一轮，别丢消息。
                behind = state.pending_to_seq is not None and state.pending_to_seq > end_seq
                state.pending_to_seq = state.pending_to_seq if behind else None
                state.state = "pending" if behind else "idle"
                state.next_attempt_at = now if behind else None
                state.lease_until = None
                state.attempts = 0
                state.next_attempt_at = None
                state.last_error = None
                state.last_digest_path = path
                state.last_digest_at = now
                state.last_dedupe_key = dedupe_key
                state.superseded_count = state.superseded_count + superseded_count
                state.updated_at = now
        elif state is not None:
            state.state = "idle" if state.pending_to_seq is None else "pending"
            state.lease_until = None
            state.attempts = 0
            state.updated_at = now
        await self.session.flush()
        return _record(row), stale

    async def mark_skipped(
        self, *, agent_id: UUID, line: str, cutoff_seq: int, now: datetime
    ) -> None:
        """空区间（没有可见 user/agent 消息）：水位前移、计一次 skipped，不生成文件。"""
        await self.session.execute(
            update(AgentSessionDigest)
            .where(
                AgentSessionDigest.agent_id == agent_id,
                AgentSessionDigest.line == line,
            )
            .values(
                last_seq=func.greatest(AgentSessionDigest.last_seq, cutoff_seq),
                pending_to_seq=None,
                state="idle",
                lease_until=None,
                attempts=0,
                next_attempt_at=None,
                last_error=None,
                skipped_count=AgentSessionDigest.skipped_count + 1,
                updated_at=now,
            )
        )

    async def mark_failed(
        self,
        *,
        agent_id: UUID,
        line: str,
        error: str,
        now: datetime,
        retry_at: datetime,
    ) -> None:
        """保留水位，记失败原因与重试时间；`pending_to_seq` 不清，下一轮还能捡起来。"""
        await self.session.execute(
            update(AgentSessionDigest)
            .where(
                AgentSessionDigest.agent_id == agent_id,
                AgentSessionDigest.line == line,
            )
            .values(
                state="failed",
                attempts=AgentSessionDigest.attempts + 1,
                next_attempt_at=retry_at,
                lease_until=None,
                last_error=error[:500],
                failure_count=AgentSessionDigest.failure_count + 1,
                updated_at=now,
            )
        )

    # -- 摘要条目 ----------------------------------------------------------

    async def latest_seq(self, *, agent_id: UUID, line: str) -> int:
        """这条线当前最新一条可见消息的 seq（摘要 cutoff 用它，不用触发消息 id）。"""
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            value = await self.session.scalar(
                select(func.max(MessageRow.id)).where(
                    MessageRow.room_id == room_id,
                    MessageRow.sender_type.in_(VISIBLE_ROLES),
                )
            )
        else:
            value = await self.session.scalar(
                select(func.max(ChatRow.id)).where(
                    ChatRow.agent_id == agent_id,
                    ChatRow.role.in_(VISIBLE_ROLES),
                )
            )
        return int(value or 0)

    async def list_all_states(self, *, limit: int = 50) -> list[DigestState]:
        """Admin 视角：最近有动静的会话线（含失败的），不返回私聊正文。"""
        rows = (
            await self.session.execute(
                select(AgentSessionDigest)
                .order_by(AgentSessionDigest.updated_at.desc())
                .limit(limit)
            )
        ).scalars()
        return [_state(row) for row in rows]

    async def retry_now(self, agent_id: UUID, line: str, now: datetime) -> bool:
        result = await self.session.execute(
            update(AgentSessionDigest)
            .where(
                AgentSessionDigest.agent_id == agent_id,
                AgentSessionDigest.line == line,
                AgentSessionDigest.pending_to_seq.is_not(None),
            )
            .values(
                state="pending",
                next_attempt_at=now,
                lease_until=None,
                last_error=None,
                updated_at=now,
            )
            .returning(AgentSessionDigest.id)
        )
        return result.scalars().first() is not None

    async def list_items(
        self,
        agent_id: UUID,
        *,
        line: str | None = None,
        status: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> list[DigestRecord]:
        stmt = select(AgentSessionDigestItem).where(
            AgentSessionDigestItem.agent_id == agent_id
        )
        if line is not None:
            stmt = stmt.where(AgentSessionDigestItem.line == line)
        if status is not None:
            stmt = stmt.where(AgentSessionDigestItem.status == status)
        stmt = (
            stmt.order_by(AgentSessionDigestItem.end_seq.desc())
            .limit(limit)
            .offset(offset)
        )
        return [_record(row) for row in (await self.session.execute(stmt)).scalars()]

    async def get_item(self, agent_id: UUID, path: str) -> DigestRecord | None:
        if not is_session_path(path):
            return None
        row = (
            await self.session.execute(
                select(AgentSessionDigestItem).where(
                    AgentSessionDigestItem.agent_id == agent_id,
                    AgentSessionDigestItem.path == path,
                )
            )
        ).scalar_one_or_none()
        return _record(row) if row is not None else None

    async def latest_item(
        self, agent_id: UUID, *, line: str | None = None
    ) -> DigestRecord | None:
        items = await self.list_items(agent_id, line=line, limit=1)
        return items[0] if items else None

    # -- 原话检索 ----------------------------------------------------------

    async def count_visible(
        self, *, agent_id: UUID, line: str, start_seq: int, end_seq: int
    ) -> int:
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            stmt = select(func.count(MessageRow.id)).where(
                MessageRow.room_id == room_id,
                MessageRow.sender_type.in_(VISIBLE_ROLES),
                MessageRow.id > start_seq,
                MessageRow.id <= end_seq,
            )
        else:
            stmt = select(func.count(ChatRow.id)).where(
                ChatRow.agent_id == agent_id,
                ChatRow.role.in_(VISIBLE_ROLES),
                ChatRow.id > start_seq,
                ChatRow.id <= end_seq,
            )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def visible_messages(
        self,
        *,
        agent_id: UUID,
        line: str,
        start_seq: int,
        end_seq: int,
        limit: int = MAX_DIGEST_MESSAGES,
    ) -> list[VisibleMessage]:
        """区间内**调用方可见**的 user/agent 消息；system/progress 一律不进摘要。"""
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            room_rows = (
                await self.session.execute(
                    select(MessageRow)
                    .where(
                        MessageRow.room_id == room_id,
                        MessageRow.sender_type.in_(VISIBLE_ROLES),
                        MessageRow.id > start_seq,
                        MessageRow.id <= end_seq,
                    )
                    .order_by(MessageRow.id)
                    .limit(limit)
                )
            ).scalars()
            return [_visible(row, room=True) for row in room_rows]
        chat_rows = (
            await self.session.execute(
                select(ChatRow)
                .where(
                    ChatRow.agent_id == agent_id,
                    ChatRow.role.in_(VISIBLE_ROLES),
                    ChatRow.id > start_seq,
                    ChatRow.id <= end_seq,
                )
                .order_by(ChatRow.id)
                .limit(limit)
            )
        ).scalars()
        return [_visible(row, room=False) for row in chat_rows]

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
    ) -> list[VisibleMessage]:
        """子串检索（ILIKE，中文直接可用）。只查这一条线，绝不跨 agent/房间。

        `queries` 缺省时按 `memory_query.query_terms(query)` 展开（去口语虚词 + 小同义短语）；
        多个候选只是同一内容列的 OR，角色/时间/房间范围过滤与权限边界不变。
        """
        terms = tuple(queries) if queries is not None else query_terms(query)
        terms = tuple(dict.fromkeys(term for term in terms if term))
        if not terms:
            terms = (query,)
        patterns = [_like(term) for term in terms]
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            room_stmt = select(MessageRow).where(
                MessageRow.room_id == room_id,
                MessageRow.sender_type.in_(VISIBLE_ROLES),
                or_(
                    *(
                        MessageRow.content.ilike(pattern, escape="\\")
                        for pattern in patterns
                    )
                ),
            )
            if role is not None:
                room_stmt = room_stmt.where(MessageRow.sender_type == role)
            if since is not None:
                room_stmt = room_stmt.where(MessageRow.created_at >= since)
            if until is not None:
                room_stmt = room_stmt.where(MessageRow.created_at <= until)
            room_rows = (
                await self.session.execute(
                    room_stmt.order_by(MessageRow.id.desc()).limit(limit).offset(offset)
                )
            ).scalars()
            return [_visible(row, room=True) for row in room_rows]
        chat_stmt = select(ChatRow).where(
            ChatRow.agent_id == agent_id,
            ChatRow.role.in_(VISIBLE_ROLES),
            or_(
                *(ChatRow.content.ilike(pattern, escape="\\") for pattern in patterns)
            ),
        )
        if role is not None:
            chat_stmt = chat_stmt.where(ChatRow.role == role)
        if since is not None:
            chat_stmt = chat_stmt.where(ChatRow.created_at >= since)
        if until is not None:
            chat_stmt = chat_stmt.where(ChatRow.created_at <= until)
        chat_rows = (
            await self.session.execute(
                chat_stmt.order_by(ChatRow.id.desc()).limit(limit).offset(offset)
            )
        ).scalars()
        return [_visible(row, room=False) for row in chat_rows]

    async def recent_messages(
        self, *, agent_id: UUID, line: str, limit: int = 8
    ) -> list[VisibleMessage]:
        """这条线最近的可见消息（升序）：问句抽不出词时按时间兜底，照样给原话。"""
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            room_rows = (
                await self.session.execute(
                    select(MessageRow)
                    .where(
                        MessageRow.room_id == room_id,
                        MessageRow.sender_type.in_(VISIBLE_ROLES),
                    )
                    .order_by(MessageRow.id.desc())
                    .limit(limit)
                )
            ).scalars()
            return [_visible(row, room=True) for row in reversed(list(room_rows))]
        chat_rows = (
            await self.session.execute(
                select(ChatRow)
                .where(
                    ChatRow.agent_id == agent_id,
                    ChatRow.role.in_(VISIBLE_ROLES),
                )
                .order_by(ChatRow.id.desc())
                .limit(limit)
            )
        ).scalars()
        return [_visible(row, room=False) for row in reversed(list(chat_rows))]

    async def neighbors(
        self,
        *,
        agent_id: UUID | None,
        line: str,
        seq: int,
        before: int = 1,
        after: int = 1,
    ) -> list[VisibleMessage]:
        """命中消息的邻近上下文（同一条线、同样只取可见角色）。"""
        if line.startswith("room:"):
            room_id = int(line.split(":", 1)[1])
            room_rows = (
                await self.session.execute(
                    select(MessageRow)
                    .where(
                        MessageRow.room_id == room_id,
                        MessageRow.sender_type.in_(VISIBLE_ROLES),
                        MessageRow.id >= seq - before,
                        MessageRow.id <= seq + after,
                        MessageRow.id != seq,
                    )
                    .order_by(MessageRow.id)
                )
            ).scalars()
            return [_visible(row, room=True) for row in room_rows]
        chat_rows = (
            await self.session.execute(
                select(ChatRow)
                .where(
                    ChatRow.agent_id == agent_id,
                    ChatRow.role.in_(VISIBLE_ROLES),
                    ChatRow.id >= seq - before,
                    ChatRow.id <= seq + after,
                    ChatRow.id != seq,
                )
                .order_by(ChatRow.id)
            )
        ).scalars()
        return [_visible(row, room=False) for row in chat_rows]

    async def find_private_message(
        self, *, agent_id: UUID, message_id: int
    ) -> VisibleMessage | None:
        row = (
            await self.session.execute(
                select(ChatRow).where(
                    ChatRow.id == message_id, ChatRow.agent_id == agent_id
                )
            )
        ).scalar_one_or_none()
        if row is None or row.role not in VISIBLE_ROLES:
            return None
        return _visible(row, room=False)

    async def find_room_message(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID,
        room_id: int,
        message_id: int,
    ) -> VisibleMessage | None:
        """按 id 取本房间的一条可见原话；owner + 成员双校验，别群/非成员一律 None。"""
        row = (
            await self.session.execute(
                select(MessageRow)
                .join(ChatRoomRow, ChatRoomRow.id == MessageRow.room_id)
                .join(ChatRoomMember, ChatRoomMember.room_id == ChatRoomRow.id)
                .where(
                    MessageRow.id == message_id,
                    MessageRow.room_id == room_id,
                    MessageRow.sender_type.in_(VISIBLE_ROLES),
                    ChatRoomRow.owner_user_id == owner_user_id,
                    ChatRoomMember.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        return _visible(row, room=True) if row is not None else None

    async def room_visible_to_agent(
        self, *, room_id: int, agent_id: UUID, owner_user_id: UUID
    ) -> bool:
        """房间属于该 owner、且 agent 是成员——群聊作用域的服务端判定。"""
        stmt = (
            select(ChatRoomRow.id)
            .join(ChatRoomMember, ChatRoomMember.room_id == ChatRoomRow.id)
            .where(
                ChatRoomRow.id == room_id,
                ChatRoomRow.owner_user_id == owner_user_id,
                ChatRoomMember.agent_id == agent_id,
            )
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def room_owned_by_user(self, *, room_id: int, owner_user_id: UUID) -> bool:
        """房间属于该 owner（owner 自己查房间历史用；不要求 agent 成员身份）。"""
        stmt = select(ChatRoomRow.id).where(
            ChatRoomRow.id == room_id, ChatRoomRow.owner_user_id == owner_user_id
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    # -- 撤回/失权后的派生摘要清理 ----------------------------------------

    async def redact_private_message(
        self, *, agent_id: UUID, seq: int, now: datetime
    ) -> int:
        """单聊消息撤回后重写含它的摘要：原话不再留在摘要文件/条目里。"""
        return await self._redact_line(agent_id=agent_id, line="", seq=seq, now=now)

    async def redact_room_message(
        self, *, room_id: int, seq: int, now: datetime
    ) -> int:
        """群消息撤回后重写所有 agent 在该房间线上的摘要（调用方已校验房间归属）。"""
        line = f"room:{room_id}"
        agents = (
            await self.session.execute(
                select(AgentSessionDigestItem.agent_id)
                .where(
                    AgentSessionDigestItem.line == line,
                    AgentSessionDigestItem.start_seq <= seq,
                    AgentSessionDigestItem.end_seq >= seq,
                )
                .distinct()
            )
        ).scalars()
        total = 0
        for agent_id in list(agents):
            total += await self._redact_line(
                agent_id=agent_id, line=line, seq=seq, now=now
            )
        return total

    async def revoke_line(
        self, *, agent_id: UUID, line: str, now: datetime
    ) -> int:
        """成员被移出房间/房间解散：删掉该线的摘要文件，条目只留无正文占位。"""
        rows = list(
            (
                await self.session.execute(
                    select(AgentSessionDigestItem)
                    .where(
                        AgentSessionDigestItem.agent_id == agent_id,
                        AgentSessionDigestItem.line == line,
                    )
                    .with_for_update()
                )
            ).scalars()
        )
        for row in rows:
            row.content = self._revoked_content(row, now)
            row.status = "outdated"
            row.updated_at = now
            await self.session.execute(
                delete(AgentMemoryFileRow).where(
                    AgentMemoryFileRow.agent_id == agent_id,
                    AgentMemoryFileRow.path == row.path,
                )
            )
        await self.session.flush()
        return len(rows)

    async def _redact_line(
        self, *, agent_id: UUID, line: str, seq: int, now: datetime
    ) -> int:
        rows = list(
            (
                await self.session.execute(
                    select(AgentSessionDigestItem)
                    .where(
                        AgentSessionDigestItem.agent_id == agent_id,
                        AgentSessionDigestItem.line == line,
                        AgentSessionDigestItem.start_seq <= seq,
                        AgentSessionDigestItem.end_seq >= seq,
                    )
                    .with_for_update()
                )
            ).scalars()
        )
        if not rows:
            return 0
        provider_context_tokens = await self.latest_provider_context_tokens(agent_id)
        for row in rows:
            messages = await self.visible_messages(
                agent_id=agent_id,
                line=line,
                start_seq=row.start_seq - 1,
                end_seq=row.end_seq,
                limit=MAX_DIGEST_MESSAGES,
            )
            status = "outdated" if not messages else (
                "superseded" if row.status == "superseded" else "active"
            )
            content = build_structural_digest(
                [
                    DigestMessage(
                        seq=message.seq,
                        role=message.role,
                        content=message.content,
                        created_at=message.created_at,
                        recalled=message.recalled,
                    )
                    for message in messages
                ],
                line=line,
                visibility=row.visibility,
                start_seq=row.start_seq,
                end_seq=row.end_seq,
                generated_at=now,
                status=status,
                provider_context_tokens=provider_context_tokens,
            )
            if content == row.content and row.status == status:
                continue
            row.content = content
            row.status = status
            row.updated_at = now
            await self._write_memory_file(
                agent_id=agent_id, path=row.path, content=content, now=now
            )
        await self.session.flush()
        return len(rows)

    @staticmethod
    def _revoked_content(row: AgentSessionDigestItem, now: datetime) -> str:
        return (
            "---\n"
            f"title: 会话摘要（{row.line or 'main'} {row.start_seq}-{row.end_seq}）\n"
            "description: 该会话已不可见\n"
            "tags: [session, digest]\n"
            "status: outdated\n"
            f"updated: {now.strftime('%Y-%m-%dT%H:%M:%S')}\n"
            "source: session_digest\n"
            f"visibility: {row.visibility}\n"
            f"line: {row.line or 'main'}\n"
            f"range: {row.start_seq}-{row.end_seq}\n"
            "generator: structural\n"
            "---\n\n"
            "## 摘要\n- 该会话已不可见（成员移除/房间解散），正文已清理；原话不可再检索。\n"
        )

    # -- 记忆文件 ----------------------------------------------------------

    async def _write_memory_file(
        self, *, agent_id: UUID, path: str, content: str, now: datetime
    ) -> None:
        """摘要正文写进 `agent_memory_file`（与主题快照同一份存储，版本自增）。"""
        raw = content.encode("utf-8")
        stmt = (
            pg_insert(AgentMemoryFileRow)
            .values(
                agent_id=agent_id,
                path=path,
                content=content,
                sha256=hashlib.sha256(raw).hexdigest(),
                version=1,
                size=len(raw),
                updated_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_agent_memory_file_agent_path",
                set_={
                    "content": content,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                    "version": AgentMemoryFileRow.version + 1,
                    "updated_at": now,
                },
            )
        )
        await self.session.execute(stmt)

    async def _set_memory_file_status(
        self, *, agent_id: UUID, path: str, status: str, now: datetime
    ) -> None:
        """把已被替代摘要的文件头改成 `status: superseded`，与条目状态保持一致。"""
        row = (
            await self.session.execute(
                select(AgentMemoryFileRow)
                .where(
                    AgentMemoryFileRow.agent_id == agent_id,
                    AgentMemoryFileRow.path == path,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return
        content = re.sub(
            r"(?m)^status:\s*\S+\s*$", f"status: {status}", row.content, count=1
        )
        if content == row.content:
            return
        raw = content.encode("utf-8")
        row.content = content
        row.sha256 = hashlib.sha256(raw).hexdigest()
        row.size = len(raw)
        row.version = row.version + 1
        row.updated_at = now
        await self.session.flush()
