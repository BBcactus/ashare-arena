"""上下文清理的 Postgres 实现（item 243 S5）。

读侧/写侧都在这里：用例只认 `ContextCleanupPort` 的语义，不碰 SQLAlchemy。
`run_prompt` 的正文清空用一条 UPDATE 完成（sections 去区间、session 记清理时间）；
tool_result 的截断必须按 UTF-8 字节算，SQL 算不干净，所以只把候选行取回 Python
截完再 executemany 写回——单批上限由用例控制，一次不会拉爆内存。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, bindparam, func, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.context_cleanup import PURGED_AT_KEY, truncate_utf8
from app.agent.infrastructure.models import AgentConversation, AgentConversationEvent, RunPrompt
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record

#: 正文置空 + 元数据保留。`sections` 只留 key/title/source（设计稿 §5.3），
#: 清理时间写进 `session` JSONB 的保留键（不新加列，理由见 domain 模块）。
_PURGE_RUN_PROMPTS = text(
    """
UPDATE run_prompt
SET content = '',
    truncated = true,
    sections = CASE
        WHEN jsonb_typeof(sections) = 'array' THEN COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'key', COALESCE(elem ->> 'key', ''),
                'title', COALESCE(elem ->> 'title', ''),
                'source', COALESCE(elem ->> 'source', '')
            ))
            FROM jsonb_array_elements(sections) AS elem
        ), '[]'::jsonb)
        ELSE '[]'::jsonb
    END,
    session = (CASE WHEN jsonb_typeof(session) = 'object' THEN session ELSE '{}'::jsonb END)
              || jsonb_build_object(CAST(:purged_key AS text), CAST(:purged_at AS text))
WHERE id = ANY(:ids)
  AND content <> ''
  AND ingested_at < :cutoff
"""
).bindparams(bindparam("ids", type_=ARRAY(BigInteger)))


class SqlContextCleanupRepository:
    """`ContextCleanupPort` 的 SQLAlchemy 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def scan_run_prompt_ids(
        self,
        cutoff: datetime,
        *,
        after_id: int,
        limit: int,
        agent_ids: list[UUID] | None,
    ) -> list[int]:
        stmt = select(RunPrompt.id).where(
            RunPrompt.ingested_at < cutoff,
            RunPrompt.content != "",
        )
        if after_id:
            stmt = stmt.where(RunPrompt.id > after_id)
        if agent_ids:
            stmt = stmt.where(RunPrompt.agent_id.in_(agent_ids))
        stmt = stmt.order_by(RunPrompt.id).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def purge_run_prompts(
        self, ids: list[int], *, cutoff: datetime, purged_at: datetime
    ) -> int:
        if not ids:
            return 0
        result = await self._session.execute(
            _PURGE_RUN_PROMPTS,
            {
                "ids": ids,
                "cutoff": cutoff,
                "purged_key": PURGED_AT_KEY,
                "purged_at": purged_at.isoformat(),
            },
        )
        return int(result.rowcount or 0)

    async def scan_tool_result_ids(
        self,
        cutoff: datetime,
        *,
        max_bytes: int,
        after_id: int,
        limit: int,
        agent_ids: list[UUID] | None,
    ) -> list[int]:
        content = AgentConversationEvent.payload["content"]
        stmt = select(AgentConversationEvent.id).where(
            AgentConversationEvent.created_at < cutoff,
            AgentConversationEvent.kind == "tool_result",
            func.jsonb_typeof(content) == "string",
            func.octet_length(content.astext) > max_bytes,
        )
        if after_id:
            stmt = stmt.where(AgentConversationEvent.id > after_id)
        if agent_ids:
            conversation_ids = select(AgentConversation.id).where(
                AgentConversation.agent_id.in_(agent_ids)
            )
            stmt = stmt.where(
                AgentConversationEvent.conversation_id.in_(conversation_ids)
            )
        stmt = stmt.order_by(AgentConversationEvent.id).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def truncate_tool_results(
        self,
        ids: list[int],
        *,
        cutoff: datetime,
        max_bytes: int,
        purged_at: datetime,
    ) -> int:
        if not ids:
            return 0
        content = AgentConversationEvent.payload["content"]
        rows = (
            await self._session.execute(
                select(AgentConversationEvent.id, AgentConversationEvent.payload).where(
                    AgentConversationEvent.id.in_(ids),
                    AgentConversationEvent.created_at < cutoff,
                    AgentConversationEvent.kind == "tool_result",
                    func.jsonb_typeof(content) == "string",
                    func.octet_length(content.astext) > max_bytes,
                )
            )
        ).all()
        purged_at_text = purged_at.isoformat()
        params: list[dict[str, Any]] = []
        for event_id, payload in rows:
            if not isinstance(payload, dict):
                continue
            original = str(payload.get("content") or "")
            kept, truncated = truncate_utf8(original, max_bytes)
            if not truncated:
                continue
            params.append(
                {
                    "b_id": event_id,
                    "b_payload": {
                        **payload,
                        "content": kept,
                        "truncated": True,
                        PURGED_AT_KEY: purged_at_text,
                        "purged_chars": len(original) - len(kept),
                    },
                }
            )
        if not params:
            return 0
        table = AgentConversationEvent.__table__
        stmt = (
            update(table)
            .where(table.c.id == bindparam("b_id"))
            .values(payload=bindparam("b_payload"))
        )
        await self._session.execute(stmt, params)
        return len(params)

    async def record_audit(self, *, action: str, detail: dict[str, Any]) -> None:
        await audit_record(
            self._session,
            AuditRecord(
                actor_type="system",
                actor_id="scheduler",
                action=action,
                subject_type="system",
                result="success",
                detail=detail,
            ),
        )

    async def commit(self) -> None:
        await self._session.commit()
