"""`run_prompt` 的仓储：写入幂等 + admin 读侧查询（`docs/prompt-management.md` §5–§9）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import BigInteger, Column, DateTime, Table, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.prompt import PromptSnapshot
from app.agent.infrastructure.models import RunPrompt
from app.shared.audit.store import audit_where
from app.shared.events.infrastructure.models import RunRecord
from app.shared.infra.models import AuditLog

#: 跨域只读投影：`bridge_channel` 属于 identity，agent 只读能力位，不 import 对方 ORM。
_BRIDGE_CHANNEL = Table(
    "bridge_channel",
    sa.MetaData(),
    Column("agent_id", BigInteger),
    Column("listener_version", sa.Text()),
    Column("capabilities", JSONB),
    Column("last_seen_at", DateTime(timezone=True)),
)


class SqlPromptStore:
    """写端口实现：同一轮同一变体只留第一条（`ON CONFLICT DO NOTHING`）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def insert_if_absent(self, snapshot: PromptSnapshot) -> tuple[int, bool]:
        values: dict[str, Any] = {
            "agent_id": snapshot.agent_id,
            "run_id": snapshot.run_id,
            "session_id": snapshot.session_id,
            "batch_id": snapshot.batch_id,
            "variant": snapshot.variant,
            "attempt": snapshot.attempt,
            "used": snapshot.used,
            "fallback": snapshot.fallback,
            "rotated": snapshot.rotated,
            "transport": snapshot.transport,
            "cli": snapshot.cli,
            "listener_version": snapshot.listener_version,
            "origin": snapshot.origin,
            "access": snapshot.access,
            "trigger_event_id": snapshot.trigger_event_id,
            "content": snapshot.content,
            "content_chars": snapshot.content_chars,
            "content_sha256": snapshot.content_sha256,
            "truncated": snapshot.truncated,
            "sections": [section.as_dict() for section in snapshot.sections],
            "session": snapshot.session,
            "system_channel": snapshot.system_channel,
            "system_chars": snapshot.system_chars,
            "context_session_id": snapshot.context_session_id,
            "reported_at": snapshot.reported_at,
        }
        statement = (
            pg_insert(RunPrompt)
            .values(**values)
            # 用 `index_elements` 而不是 `constraint="uq_run_prompt_turn"`：迁移
            # `20261234_prompt01` 建的是**唯一索引**（`op.create_index(..., unique=True)`），
            # 而 `ON CONFLICT ON CONSTRAINT` 只认 `pg_constraint` 里的真约束——库里
            # `pg_constraint` 只有 `pk_run_prompt`，于是每次上报都
            # `constraint "uq_run_prompt_turn" for table "run_prompt" does not exist` → 500。
            # 按列推断在「唯一索引」和「唯一约束」两种形态下都能用，故这里不依赖名字。
            .on_conflict_do_nothing(
                index_elements=["agent_id", "session_id", "variant", "attempt"]
            )
            .returning(RunPrompt.id)
        )
        created_id = (await self.session.execute(statement)).scalar_one_or_none()
        if created_id is not None:
            return int(created_id), True
        # 冲突：把已有那行的 id 还给调用方（重复上报必须成功，不能 409）
        existing = await self.session.execute(
            select(RunPrompt.id).where(
                RunPrompt.agent_id == snapshot.agent_id,
                RunPrompt.session_id == snapshot.session_id,
                RunPrompt.variant == snapshot.variant,
                RunPrompt.attempt == snapshot.attempt,
            )
        )
        row_id = existing.scalar_one_or_none()
        if row_id is None:
            # 理论上只会在并发删除时出现；重查一次让调用方拿到明确错误
            raise RuntimeError("prompt 快照写入冲突但未找到已有行")
        return int(row_id), False


class SqlPromptReader:
    """读侧：列表/详情（不含业务判断，分页与过滤都下推 SQL）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, prompt_id: int) -> RunPrompt | None:
        return await self.session.get(RunPrompt, prompt_id)

    async def list_for_agent(
        self,
        agent_id: UUID,
        *,
        page: int,
        page_size: int,
        origin: str | None = None,
        variant: str | None = None,
        session_id: str | None = None,
        run_id: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[RunPrompt], int]:
        filters = [RunPrompt.agent_id == agent_id]
        if origin:
            filters.append(RunPrompt.origin == origin)
        if variant:
            filters.append(RunPrompt.variant == variant)
        if session_id:
            filters.append(RunPrompt.session_id == session_id)
        if run_id is not None:
            filters.append(RunPrompt.run_id == run_id)
        if since is not None:
            filters.append(RunPrompt.ingested_at >= since)
        if until is not None:
            filters.append(RunPrompt.ingested_at <= until)
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(RunPrompt).where(*filters)
                )
            ).scalar_one()
        )
        statement = (
            select(RunPrompt)
            .where(*filters)
            .order_by(RunPrompt.ingested_at.desc(), RunPrompt.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = list((await self.session.execute(statement)).scalars())
        return rows, total

    async def runs_for_agent(
        self,
        agent_id: UUID,
        *,
        page: int,
        page_size: int,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[RunRecord], int]:
        """会话时间线的骨架：每轮一行 run（老 listener 也有，用来显示「本轮无记录」）。"""
        filters = [RunRecord.agent_id == agent_id]
        if since is not None:
            filters.append(RunRecord.started_at >= since)
        if until is not None:
            filters.append(RunRecord.started_at <= until)
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(RunRecord).where(*filters)
                )
            ).scalar_one()
        )
        statement = (
            select(RunRecord)
            .where(*filters)
            .order_by(RunRecord.started_at.desc(), RunRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = list((await self.session.execute(statement)).scalars())
        return rows, total

    async def prompts_for_sessions(
        self, agent_id: UUID, session_ids: list[str]
    ) -> list[RunPrompt]:
        """一次取回这一页所有会话的 prompt 行（避免 N+1）。"""
        if not session_ids:
            return []
        statement = select(RunPrompt).where(
            RunPrompt.agent_id == agent_id,
            RunPrompt.session_id.in_(session_ids),
        )
        return list((await self.session.execute(statement)).scalars())

    async def command_audits(
        self,
        agent_id: UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[AuditLog]:
        """`/new` `/resume` 审计：时间线的「人什么时候切了会话」。"""
        filters = [
            audit_where(subject_type="agent", subject_id=str(agent_id)),
            AuditLog.action.in_(("chat.command.new", "chat.command.resume")),
        ]
        if since is not None:
            filters.append(AuditLog.created_at >= since)
        if until is not None:
            filters.append(AuditLog.created_at <= until)
        statement = select(AuditLog).where(*filters).order_by(AuditLog.created_at.asc())
        return list((await self.session.execute(statement)).scalars())

    async def listener_state(self, agent_id: UUID) -> tuple[str, list[str]]:
        """最近一次心跳自报的 listener 版本与能力（判断「旧版没上报」还是「上报失败」）。"""
        statement = (
            select(_BRIDGE_CHANNEL.c.listener_version, _BRIDGE_CHANNEL.c.capabilities)
            .where(_BRIDGE_CHANNEL.c.agent_id == agent_id)
            .order_by(_BRIDGE_CHANNEL.c.last_seen_at.desc().nullslast())
            .limit(1)
        )
        row = (await self.session.execute(statement)).first()
        if row is None:
            return "", []
        return str(row.listener_version or ""), list(row.capabilities or [])
