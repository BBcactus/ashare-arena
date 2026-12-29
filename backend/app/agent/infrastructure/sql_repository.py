"""`AgentRepositoryPort` 的 PostgreSQL 实现。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Select, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.chat_queue import ChatQueueScope, ChatQueueStatus
from app.agent.domain.commitment import (
    Cadence,
    Commitment,
    CommitmentScope,
    TimeWindow,
)
from app.agent.domain.memory_files import MemoryFile
from app.agent.domain.models import (
    ActiveTurn,
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    AgentConversation,
    ChatAttachment,
    ChatMessage,
    ChatRole,
    ConversationEvent,
    ConversationEventKind,
    Desk,
    Note,
    Plan,
    PlanStatus,
    PlanStatusChange,
    WatchItem,
    WatchOnTrigger,
    WatchSource,
)
from app.agent.domain.outputs import AgentOutput
from app.agent.domain.ports import BatchScope
from app.agent.infrastructure.models import (
    AgendaItem as AgendaRow,
)
from app.agent.infrastructure.models import (
    AgentCommitment as CommitmentRow,
)
from app.agent.infrastructure.models import (
    AgentConversation as ConversationRow,
)
from app.agent.infrastructure.models import (
    AgentConversationEvent as EventRow,
)
from app.agent.infrastructure.models import (
    AgentMemoryFile as MemoryFileRow,
)
from app.agent.infrastructure.models import (
    AgentOutput as OutputRow,
)
from app.agent.infrastructure.models import (
    AgentReadOnlyTool as ReadOnlyToolRow,
)
from app.agent.infrastructure.models import (
    ChatDmRead as ChatDmReadRow,
)
from app.agent.infrastructure.models import (
    ChatMessage as ChatRow,
)
from app.agent.infrastructure.models import (
    ChatQueueItemRow,
)
from app.agent.infrastructure.models import (
    Desk as DeskRow,
)
from app.agent.infrastructure.models import (
    DmAttachment as DmAttachmentRow,
)
from app.agent.infrastructure.models import (
    Note as NoteRow,
)
from app.agent.infrastructure.models import (
    Plan as PlanRow,
)
from app.agent.infrastructure.models import (
    RunPrompt as RunPromptRow,
)
from app.agent.infrastructure.models import (
    WatchItem as WatchRow,
)
from app.agent.infrastructure.queue_history import visible_history_message
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.models import RunState
from app.shared.events.domain.turn_batch import turn_batch_for_wake
from app.shared.events.infrastructure.models import Event as WakeEventRow
from app.shared.events.infrastructure.models import RunRecord, WakeQueue
from app.shared.infra.advisory import lock_attachment_keys
from app.shared.infra.models import AuditLog as AuditLogRow
from app.shared.kernel.time import now_utc

_PLAN_STATUS_VALUES = frozenset(status.value for status in PlanStatus)

_WAKE_SESSION_PREFIX = "wake:"


def _wake_id_of(session_id: str) -> int | None:
    """`run_record.session_id` 形如 `wake:{wake_id}`（`session_of`），解析回唤醒 id。"""
    if not session_id.startswith(_WAKE_SESSION_PREFIX):
        return None
    try:
        return int(session_id[len(_WAKE_SESSION_PREFIX) :])
    except ValueError:
        return None


def _turn_count_stmt(
    *, agent_id: UUID, room_id: int | None, before_run_id: int
) -> Select:
    """当前对话里、本轮 run 之前已经开了几轮（`run_record` 一行 = 一轮）。

    计数域跟着 run 的 `room_id` 走：群聊轮只数同一房间，DM / 自主轮数
    `room_id IS NULL`（人工指令与平台主动唤醒都落在 DM 这一条对话里）。
    失败 / 超时的轮同样有一行——用户在对话里看得到那一轮，所以照算。

    索引用法：`ix_run_record_agent_started (agent_id, started_at)`（群聊也走
    `ix_run_record_room_started (room_id, started_at)`）先把范围收窄到一个 agent /
    房间；`id < :before_run_id` 与 `room_id` 在已收窄的行内过滤，不做全表聚合。
    """
    stmt = (
        select(func.count())
        .select_from(RunRecord)
        .where(
            RunRecord.agent_id == agent_id,
            RunRecord.id < before_run_id,
        )
    )
    if room_id is None:
        return stmt.where(RunRecord.room_id.is_(None))
    return stmt.where(RunRecord.room_id == room_id)


def _desk(row: DeskRow) -> Desk:
    return Desk(
        agent_id=row.agent_id,
        thesis=row.thesis or "",
        watchlist=list(row.watchlist or []),
        open_questions=list(row.open_questions or []),
        constraints=dict(row.constraints or {}),
        last_review=row.last_review,
        updated_at=row.updated_at,
    )


def _agenda(row: AgendaRow) -> AgendaItem:
    return AgendaItem(
        id=row.id,
        agent_id=row.agent_id,
        kind=AgendaKind(row.kind),
        question=row.question,
        due_at=row.due_at,
        priority=int(row.priority),
        status=AgendaStatus(row.status),
        created_by=row.created_by,
        result_note_id=row.result_note_id,
        created_at=row.created_at,
        body=row.body,
        commitment_id=row.commitment_id,
        trigger_event_id=row.trigger_event_id,
        dispatched_at=row.dispatched_at,
        overdue_reminder_count=int(row.overdue_reminder_count or 0),
        last_overdue_reminded_at=row.last_overdue_reminded_at,
        auto_closed_at=row.auto_closed_at,
    )


def _commitment(row: CommitmentRow) -> Commitment:
    data_window = None
    if row.data_window_start is not None and row.data_window_end is not None:
        data_window = TimeWindow(
            start=row.data_window_start, end=row.data_window_end
        )
    return Commitment(
        commitment_id=row.id,
        scope=CommitmentScope(
            owner_user_id=row.owner_user_id,
            agent_id=row.agent_id,
            room_id=row.room_id,
        ),
        due_at=row.due_at,
        execution_window=timedelta(seconds=int(row.execution_window_seconds)),
        cadence=Cadence(row.cadence),
        cadence_weekday=row.cadence_weekday,
        required_tools=tuple(row.required_tools or ()),
        required_artifacts=tuple(row.required_artifacts or ()),
        data_window=data_window,
        source_message_id=row.source_message_id,
        reply_message_id=row.reply_message_id,
        canceled_at=row.canceled_at,
        superseded_by=row.superseded_by,
        superseded_at=row.superseded_at,
        title=row.title,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _note(row: NoteRow) -> Note:
    return Note(
        id=row.id,
        agent_id=row.agent_id,
        subject=row.subject,
        claim=row.claim,
        evidence=row.evidence,
        confidence=float(Decimal(str(row.confidence))),
        as_of=row.as_of,
        created_at=row.created_at,
    )


def _memory_file(row: MemoryFileRow) -> MemoryFile:
    return MemoryFile(
        agent_id=row.agent_id,
        path=row.path,
        content=row.content,
        sha256=row.sha256,
        version=int(row.version),
        size=int(row.size),
        updated_at=row.updated_at,
    )


def _output(row: OutputRow) -> AgentOutput:
    return AgentOutput(
        id=row.id,
        agent_id=row.agent_id,
        kind=row.kind,
        title=row.title,
        slug=row.slug,
        content_md=row.content_md,
        content_sha256=row.content_sha256,
        content_path=row.content_path,
        source_path=row.source_path,
        visibility=row.visibility,
        room_id=row.room_id,
        as_of=row.as_of,
        trace_id=row.trace_id,
        version=int(row.version),
        size_bytes=int(row.size_bytes),
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted_at=row.deleted_at,
        run_id=row.run_id,
    )


def _plan(row: PlanRow) -> Plan:
    return Plan(
        plan_id=row.plan_id,
        agent_id=row.agent_id,
        thesis=row.thesis,
        evidence=row.evidence or "",
        triggers=dict(row.triggers or {}),
        sizing=dict(row.sizing or {}),
        stop=dict(row.stop or {}),
        invalidations=list(row.invalidations or []),
        expiry=row.expiry,
        status=PlanStatus(row.status),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _chat(row: ChatRow) -> ChatMessage:
    return ChatMessage(
        id=row.id,
        agent_id=row.agent_id,
        role=ChatRole(row.role),
        content=row.content,
        trace_id=row.trace_id,
        batch_id=row.batch_id,
        client_message_id=row.client_message_id,
        meta=dict(row.meta or {}),
        created_at=row.created_at,
        recalled_at=row.recalled_at,
        recalled_by=row.recalled_by,
        recalled_reason=row.recalled_reason,
    )


def _streamable(row: ChatRow) -> bool:
    """流式写（chunk/finish）的准入：agent 自己开的、未撤回、还没收尾的 agent 气泡。

    `streaming` 用严格布尔：`POST /chat/messages/agent` 的 `meta` 由调用方自带，
    真值判断会把字符串 `"false"` 当成仍在流式。
    """
    return (
        row.role == ChatRole.AGENT.value
        and row.recalled_at is None
        and (row.meta or {}).get("streaming") is True
    )


def _dm_attachment(row: DmAttachmentRow) -> ChatAttachment:
    return ChatAttachment(
        id=row.id,
        message_id=row.message_id,
        kind=row.kind,
        name=row.name,
        size_bytes=int(row.size_bytes),
        mime=row.mime,
        storage_key=row.storage_key,
        created_at=row.created_at,
    )


def _watch(row: WatchRow) -> WatchItem:
    return WatchItem(
        id=row.id,
        agent_id=row.agent_id,
        code=row.code,
        name=row.name or "",
        source=WatchSource(row.source),
        note=row.note or "",
        created_at=row.created_at,
        conditions=list(row.conditions or []),
        on_trigger=WatchOnTrigger(row.on_trigger),
        expires_at=row.expires_at,
        add_price=row.add_price,
        add_change_pct=row.add_change_pct,
        add_quote_at=row.add_quote_at,
    )


class SqlAgentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
    async def commit(self) -> None:
        await self.session.commit()

    # -- desk -------------------------------------------------------------

    async def get_desk(self, agent_id: UUID) -> Desk | None:
        row = await self.session.get(DeskRow, agent_id)
        return _desk(row) if row is not None else None

    async def upsert_desk(
        self,
        *,
        agent_id: UUID,
        thesis: str | None = None,
        watchlist: list[str] | None = None,
        open_questions: list[str] | None = None,
        constraints: dict | None = None,
        last_review: date | None = None,
    ) -> Desk:
        """只更新传了的字段（`desk.set` 是部分更新）。"""
        values: dict[str, Any] = {"agent_id": agent_id}
        if thesis is not None:
            values["thesis"] = thesis
        if watchlist is not None:
            values["watchlist"] = watchlist
        if open_questions is not None:
            values["open_questions"] = open_questions
        if constraints is not None:
            values["constraints"] = constraints
        if last_review is not None:
            values["last_review"] = last_review
        stmt = (
            pg_insert(DeskRow)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[DeskRow.agent_id],
                set_={k: v for k, v in values.items() if k != "agent_id"} | {"updated_at": func.now()},
            )
            .returning(DeskRow)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return _desk(row)

    # -- commitment -------------------------------------------------------

    async def create_commitment(
        self,
        *,
        commitment_id: str,
        agent_id: UUID,
        owner_user_id: UUID | None,
        room_id: int | None,
        title: str,
        cadence: Cadence | str,
        due_at: datetime,
        execution_window_seconds: int,
        required_tools: Sequence[str] = (),
        required_artifacts: Sequence[str] = (),
        data_window_start: datetime | None = None,
        data_window_end: datetime | None = None,
        source_message_id: int | None = None,
        reply_message_id: int | None = None,
        created_by: str = "agent",
        cadence_weekday: int | None = None,
    ) -> Commitment:
        row = CommitmentRow(
            id=commitment_id,
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            room_id=room_id,
            title=title,
            cadence=str(cadence),
            cadence_weekday=cadence_weekday,
            due_at=due_at,
            execution_window_seconds=execution_window_seconds,
            required_tools=list(required_tools),
            required_artifacts=list(required_artifacts),
            data_window_start=data_window_start,
            data_window_end=data_window_end,
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
            created_by=created_by,
        )
        self.session.add(row)
        await self.session.flush()
        return _commitment(row)

    async def get_commitment(self, commitment_id: str) -> Commitment | None:
        row = await self.session.get(CommitmentRow, commitment_id)
        return _commitment(row) if row is not None else None

    async def list_commitments(
        self, *, agent_id: UUID, limit: int = 50
    ) -> list[Commitment]:
        stmt = (
            select(CommitmentRow)
            .where(CommitmentRow.agent_id == agent_id)
            .order_by(CommitmentRow.due_at.desc(), CommitmentRow.id)
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_commitment(row) for row in rows]

    async def link_commitment_reply(
        self, commitment_id: str, *, reply_message_id: int
    ) -> None:
        await self.session.execute(
            update(CommitmentRow)
            .where(CommitmentRow.id == commitment_id)
            .values(reply_message_id=reply_message_id)
        )

    async def cancel_commitment(
        self, commitment_id: str, *, canceled_at: datetime
    ) -> None:
        await self.session.execute(
            update(CommitmentRow)
            .where(CommitmentRow.id == commitment_id, CommitmentRow.canceled_at.is_(None))
            .values(canceled_at=canceled_at)
        )

    async def supersede_commitment(
        self,
        commitment_id: str,
        *,
        superseded_by: str,
        superseded_at: datetime,
    ) -> None:
        await self.session.execute(
            update(CommitmentRow)
            .where(CommitmentRow.id == commitment_id)
            .values(superseded_by=superseded_by, superseded_at=superseded_at)
        )

    async def list_readonly_tool_names(self, agent_id: UUID) -> list[str]:
        stmt = (
            select(ReadOnlyToolRow.name)
            .where(
                ReadOnlyToolRow.agent_id == agent_id,
                ReadOnlyToolRow.revoked_at.is_(None),
            )
            .order_by(ReadOnlyToolRow.name)
        )
        return list((await self.session.execute(stmt)).scalars())

    async def grant_readonly_tool(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        name: str,
        label: str = "",
    ) -> None:
        stmt = (
            pg_insert(ReadOnlyToolRow)
            .values(
                agent_id=agent_id,
                owner_user_id=owner_user_id,
                name=name,
                label=label,
            )
            .on_conflict_do_update(
                constraint="uq_agent_readonly_tool_agent_name",
                set_={"label": label, "revoked_at": None},
            )
        )
        await self.session.execute(stmt)

    async def revoke_readonly_tool(
        self, agent_id: UUID, name: str, *, revoked_at: datetime
    ) -> None:
        await self.session.execute(
            update(ReadOnlyToolRow)
            .where(
                ReadOnlyToolRow.agent_id == agent_id,
                ReadOnlyToolRow.name == name,
                ReadOnlyToolRow.revoked_at.is_(None),
            )
            .values(revoked_at=revoked_at)
        )

    # -- agenda -----------------------------------------------------------

    async def create_agenda(
        self,
        *,
        agent_id: UUID,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
        commitment_id: str | None = None,
    ) -> AgendaItem:
        row = AgendaRow(
            agent_id=agent_id,
            kind=str(kind),
            question=question,
            due_at=due_at,
            priority=priority,
            status=AgendaStatus.PENDING.value,
            created_by=created_by,
            body=body,
            commitment_id=commitment_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _agenda(row)

    async def find_commitment_agenda(
        self, *, commitment_id: str, due_at: datetime
    ) -> AgendaItem | None:
        """同一承诺同一次触发的已有行；用于派发补行时的幂等回查。"""
        stmt = select(AgendaRow).where(
            AgendaRow.commitment_id == commitment_id, AgendaRow.due_at == due_at
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _agenda(row) if row is not None else None

    async def ensure_commitment_agenda(
        self,
        *,
        agent_id: UUID,
        commitment_id: str,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
    ) -> AgendaItem:
        """为「这一次」落议程行；已存在则原样返回。

        `ON CONFLICT DO NOTHING` 走部分唯一索引 `uq_agenda_item_commitment_due`：
        并发派发 / 重启 / 重复请求都只会有一行，且不会把事务打挂。
        """
        stmt = (
            pg_insert(AgendaRow)
            .values(
                agent_id=agent_id,
                kind=str(kind),
                question=question,
                due_at=due_at,
                priority=priority,
                status=AgendaStatus.PENDING.value,
                created_by=created_by,
                body=body,
                commitment_id=commitment_id,
            )
            .on_conflict_do_nothing(
                index_elements=[AgendaRow.commitment_id, AgendaRow.due_at],
                index_where=text("commitment_id IS NOT NULL"),
            )
        )
        await self.session.execute(stmt)
        found = await self.find_commitment_agenda(
            commitment_id=commitment_id, due_at=due_at
        )
        if found is None:  # 理论上不可能；宁可直接报错，不返回一条假行
            raise RuntimeError("commitment agenda insert conflicted without a row")
        return found

    async def mark_agenda_dispatched(
        self,
        agenda_id: int,
        *,
        trigger_event_id: int,
        dispatched_at: datetime,
    ) -> None:
        await self.session.execute(
            update(AgendaRow)
            .where(AgendaRow.id == agenda_id)
            .values(
                trigger_event_id=trigger_event_id,
                dispatched_at=dispatched_at,
                status=AgendaStatus.DUE.value,
            )
        )

    async def get_agenda(self, agenda_id: int) -> AgendaItem | None:
        row = await self.session.get(AgendaRow, agenda_id)
        return _agenda(row) if row is not None else None

    async def list_agenda(
        self,
        *,
        agent_id: UUID,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
    ) -> list[AgendaItem]:
        """列议程：未结按 `due_at` 升序（最近到点的在前），**`done` 按收尾时间倒排**。

        为什么 done 要单独排：`agenda_item` 没有 `done_at` 列（本片不加迁移），收尾时间只能取
        `result_note_id` 关联结论 note 的 `created_at`，没挂结论的用 `due_at` 兜底。若照旧按
        `due_at` 升序再 `limit`，「已收尾」永远冻结在最老的一页上（owner 反馈「收尾数量几天
        不变」），新收尾的议程一辈子进不了快照。
        """
        status_value = None if status is None else str(status)
        stmt = select(AgendaRow).where(AgendaRow.agent_id == agent_id)
        if status_value is not None:
            stmt = stmt.where(AgendaRow.status == status_value)
        if status_value == AgendaStatus.DONE.value:
            closed_at = func.coalesce(NoteRow.created_at, AgendaRow.due_at)
            stmt = stmt.outerjoin(
                NoteRow, NoteRow.id == AgendaRow.result_note_id
            ).order_by(closed_at.desc(), AgendaRow.id.desc())
        else:
            stmt = stmt.order_by(AgendaRow.due_at, AgendaRow.id)
        rows = (await self.session.execute(stmt.limit(limit))).scalars()
        return [_agenda(r) for r in rows]

    async def count_agenda(
        self, *, agent_id: UUID, status: AgendaStatus | str | None = None
    ) -> int:
        """议程总数：独立 `count(*)`，不受 `list_agenda` 的 `limit` 截断。

        快照里的「已收尾 N 条」必须用这个数——拿一页 10 条的长度当总数会把限流说成业务下降。
        """
        stmt = (
            select(func.count())
            .select_from(AgendaRow)
            .where(AgendaRow.agent_id == agent_id)
        )
        if status is not None:
            stmt = stmt.where(AgendaRow.status == str(status))
        return int((await self.session.execute(stmt)).scalar_one())

    async def count_pending_agenda(self, agent_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(AgendaRow)
            .where(
                AgendaRow.agent_id == agent_id,
                AgendaRow.status.in_(
                    [AgendaStatus.PENDING.value, AgendaStatus.DUE.value]
                ),
            )
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
        auto_closed_at: datetime | None = None,
    ) -> None:
        values: dict[str, Any] = {}
        if status is not None:
            values["status"] = str(status)
        if result_note_id is not None:
            values["result_note_id"] = result_note_id
        if auto_closed_at is not None:
            values["auto_closed_at"] = auto_closed_at
        if values:
            await self.session.execute(
                update(AgendaRow).where(AgendaRow.id == agenda_id).values(**values)
            )

    async def due_agenda(self, now: datetime) -> list[AgendaItem]:
        stmt = select(AgendaRow).where(
            AgendaRow.status == AgendaStatus.PENDING.value, AgendaRow.due_at <= now
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_agenda(r) for r in rows]

    async def overdue_agenda(
        self,
        *,
        due_before: datetime,
        last_reminded_before: datetime,
        max_reminders: int,
        limit: int = 100,
    ) -> list[AgendaItem]:
        """已投出、到点超过宽限、未超提醒上限且不在间隔内的 `due` 议程。"""
        stmt = (
            select(AgendaRow)
            .where(
                AgendaRow.status == AgendaStatus.DUE.value,
                AgendaRow.due_at <= due_before,
                AgendaRow.overdue_reminder_count < max_reminders,
                or_(
                    AgendaRow.last_overdue_reminded_at.is_(None),
                    AgendaRow.last_overdue_reminded_at <= last_reminded_before,
                ),
            )
            .order_by(AgendaRow.due_at, AgendaRow.id)
            .limit(limit)
            # 锁行到本次事务提交：并发扫描 / 同时 agenda_done 都串行化，不会对同一行重复提醒。
            .with_for_update(skip_locked=True)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_agenda(r) for r in rows]

    async def unfulfilled_commitment_agenda(
        self,
        *,
        now: datetime,
        lookback_start: datetime,
        limit: int = 200,
    ) -> list[AgendaItem]:
        """绑定承诺且已过执行窗（due_at + execution_window_seconds）的议程行。

        新截止的排前面：回看窗里已经通知过的旧行（事件去重后不重复发）不会把
        刚超窗的新行挤到 limit 之外。通知去重键含 occurrence + 状态，见
        `VerifyCommitments`。
        """
        deadline = AgendaRow.due_at + func.make_interval(
            0, 0, 0, 0, 0, 0, CommitmentRow.execution_window_seconds
        )
        stmt = (
            select(AgendaRow)
            .join(CommitmentRow, CommitmentRow.id == AgendaRow.commitment_id)
            .where(
                AgendaRow.commitment_id.is_not(None),
                AgendaRow.status.in_(
                    (
                        AgendaStatus.PENDING.value,
                        AgendaStatus.DUE.value,
                        AgendaStatus.DONE.value,
                    )
                ),
                CommitmentRow.canceled_at.is_(None),
                CommitmentRow.superseded_by.is_(None),
                deadline <= now,
                deadline >= lookback_start,
            )
            .order_by(deadline.desc(), AgendaRow.id.desc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_agenda(r) for r in rows]

    async def record_overdue_reminder(
        self,
        agenda_id: int,
        *,
        expected_count: int,
        reminded_at: datetime,
    ) -> bool:
        """乐观推进提醒计数：并发重复扫描只有一次能写成功，避免同一序号重复提醒。"""
        stmt = (
            update(AgendaRow)
            .where(
                AgendaRow.id == agenda_id,
                AgendaRow.status == AgendaStatus.DUE.value,
                AgendaRow.overdue_reminder_count == expected_count,
            )
            .values(
                overdue_reminder_count=expected_count + 1,
                last_overdue_reminded_at=reminded_at,
            )
            .returning(AgendaRow.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def delete_agenda(self, agenda_id: int) -> None:
        """硬删一条议程：只给 owner 撤自己留的事项用（审计表留痕）。

        没有外键指着 `agenda_item`，删行不会带走 note / plan；`result_note_id` 指向的
        note 属于 agent 的记忆，保留不动（人撤的是「提醒」，不是它写下的判断）。
        """
        await self.session.execute(delete(AgendaRow).where(AgendaRow.id == agenda_id))

    # -- note -------------------------------------------------------------

    async def create_note(
        self,
        *,
        agent_id: UUID,
        subject: str,
        claim: str,
        evidence: str,
        confidence: float,
        as_of: datetime,
    ) -> Note:
        row = NoteRow(
            agent_id=agent_id,
            subject=subject,
            claim=claim,
            evidence=evidence,
            confidence=confidence,
            as_of=as_of,
        )
        self.session.add(row)
        await self.session.flush()
        return _note(row)

    async def get_note(self, note_id: int) -> Note | None:
        row = await self.session.get(NoteRow, note_id)
        return _note(row) if row is not None else None

    async def list_notes(
        self, *, agent_id: UUID, subject: str | None = None, limit: int = 50
    ) -> list[Note]:
        stmt = (
            select(NoteRow)
            .where(NoteRow.agent_id == agent_id)
            .order_by(NoteRow.id.desc())
            .limit(limit)
        )
        if subject:
            stmt = stmt.where(NoteRow.subject == subject)
        rows = (await self.session.execute(stmt)).scalars()
        return [_note(r) for r in rows]

    async def page_notes(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[Note], int]:
        total = await self.count_notes(agent_id)
        rows = (
            await self.session.execute(
                select(NoteRow)
                .where(NoteRow.agent_id == agent_id)
                .order_by(NoteRow.created_at.desc(), NoteRow.id.desc())
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
        return [_note(row) for row in rows], total

    async def count_notes(self, agent_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(NoteRow)
            .where(NoteRow.agent_id == agent_id)
        )
        return int((await self.session.execute(stmt)).scalar_one() or 0)

    # -- plan -------------------------------------------------------------

    async def create_plan(
        self,
        *,
        plan_id: str,
        agent_id: UUID,
        thesis: str,
        evidence: str,
        triggers: dict,
        sizing: dict,
        stop: dict,
        invalidations: list,
        expiry: datetime | None,
        status: PlanStatus | str,
    ) -> Plan:
        row = PlanRow(
            plan_id=plan_id,
            agent_id=agent_id,
            thesis=thesis,
            evidence=evidence,
            triggers=triggers,
            sizing=sizing,
            stop=stop,
            invalidations=invalidations,
            expiry=expiry,
            status=str(status),
        )
        self.session.add(row)
        await self.session.flush()
        return _plan(row)

    async def get_plan(self, plan_id: str) -> Plan | None:
        row = await self.session.get(PlanRow, plan_id)
        return _plan(row) if row is not None else None

    async def list_plans(
        self,
        *,
        agent_id: UUID,
        status: PlanStatus | str | None = None,
        limit: int = 50,
    ) -> list[Plan]:
        stmt = (
            select(PlanRow)
            .where(PlanRow.agent_id == agent_id)
            .order_by(PlanRow.created_at.desc())
            .limit(limit)
        )
        if status is not None:
            stmt = stmt.where(PlanRow.status == str(status))
        rows = (await self.session.execute(stmt)).scalars()
        return [_plan(r) for r in rows]

    async def update_plan(self, plan_id: str, fields: dict) -> Plan | None:
        if fields:
            await self.session.execute(
                update(PlanRow)
                .where(PlanRow.plan_id == plan_id)
                .values(**fields, updated_at=func.now())
            )
        row = await self.session.get(PlanRow, plan_id)
        return _plan(row) if row is not None else None

    async def expire_plans(self, now: datetime) -> int:
        stale = (
            PlanRow.status.in_(
                [PlanStatus.DRAFT.value, PlanStatus.ACTIVE.value, PlanStatus.TRIGGERED.value]
            ),
            PlanRow.expiry.is_not(None),
            PlanRow.expiry <= now,
        )
        # 先取待过期的行，UPDATE 之后再逐条留痕：审计要知道每条计划**从哪个状态**过来的，
        # 只拿 rowcount 补不出 from。到期收口没有 agent 会话，触发者记 system。
        rows = (
            await self.session.execute(
                select(PlanRow.plan_id, PlanRow.status).where(*stale)
            )
        ).all()
        if not rows:
            return 0
        result = await self.session.execute(
            update(PlanRow)
            .where(*stale)
            .values(status=PlanStatus.EXPIRED.value, updated_at=func.now())
        )
        for plan_id, from_status in rows:
            await audit_record(
                self.session,
                AuditRecord(
                    actor_type="system",
                    actor_id="plan-expiry",
                    action="plan.update",
                    subject_type="plan",
                    subject_id=plan_id,
                    result="success",
                    detail={
                        "from": from_status,
                        "to": PlanStatus.EXPIRED.value,
                        "reason": "到期自动收口",
                    },
                ),
            )
        return int(result.rowcount or 0)

    async def list_plan_status_changes(
        self, plan_ids: Sequence[str], *, limit_per_plan: int = 50
    ) -> list[PlanStatusChange]:
        wanted = [plan_id for plan_id in plan_ids if plan_id]
        if not wanted:
            return []
        rows = (
            await self.session.execute(
                select(AuditLogRow)
                .where(
                    AuditLogRow.subject_type == "plan",
                    AuditLogRow.subject_id.in_(wanted),
                    AuditLogRow.action.in_(("plan.create", "plan.update")),
                )
                .order_by(AuditLogRow.subject_id, AuditLogRow.created_at, AuditLogRow.id)
            )
        ).scalars()
        by_plan: dict[str, list[PlanStatusChange]] = {plan_id: [] for plan_id in wanted}
        for row in rows:
            detail = row.detail if isinstance(row.detail, dict) else {}
            to_status = detail.get("to")
            if to_status not in _PLAN_STATUS_VALUES:
                # 本片之前写的老审计只有 fields，没有 from/to；不猜，跳过。
                continue
            from_status = detail.get("from")
            if from_status == to_status:
                continue
            by_plan[row.subject_id].append(
                PlanStatusChange(
                    plan_id=row.subject_id,
                    from_status=from_status,
                    to_status=to_status,
                    at=row.created_at,
                    reason=detail.get("reason"),
                    actor_type=row.actor_type,
                    actor_id=row.actor_id,
                    session_id=detail.get("session_id"),
                )
            )
        return [
            change
            for plan_id in wanted
            for change in by_plan[plan_id][-limit_per_plan:]
        ]

    # -- memory files -----------------------------------------------------

    async def list_memory_files(self, agent_id: UUID) -> list[MemoryFile]:
        stmt = (
            select(MemoryFileRow)
            .where(MemoryFileRow.agent_id == agent_id)
            .order_by(MemoryFileRow.path)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_memory_file(row) for row in rows]

    async def get_memory_file(self, agent_id: UUID, path: str) -> MemoryFile | None:
        stmt = select(MemoryFileRow).where(
            MemoryFileRow.agent_id == agent_id, MemoryFileRow.path == path
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _memory_file(row) if row is not None else None

    async def memory_files_size(
        self, agent_id: UUID, *, exclude_path: str | None = None
    ) -> int:
        stmt = select(func.coalesce(func.sum(MemoryFileRow.size), 0)).where(
            MemoryFileRow.agent_id == agent_id
        )
        if exclude_path:
            stmt = stmt.where(MemoryFileRow.path != exclude_path)
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def write_memory_file(
        self,
        *,
        agent_id: UUID,
        path: str,
        content: str,
        sha256: str,
        size: int,
        base_version: int,
    ) -> tuple[MemoryFile | None, str]:
        """乐观锁写入，返回 `(服务端当前行, created|updated|unchanged|conflict)`。

        `SELECT ... FOR UPDATE` 锁住这一行再比 `base_version`：同一 agent 的两个
        写入（listener 重投 / 手动调接口）不会互相覆盖。冲突**不写**，行原样返回。
        插入用 `ON CONFLICT DO NOTHING` 兜并发首传，抢输的一方再按冲突逻辑走一遍。
        """
        stmt = (
            select(MemoryFileRow)
            .where(MemoryFileRow.agent_id == agent_id, MemoryFileRow.path == path)
            .with_for_update()
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None:
            now = now_utc()
            inserted = (
                await self.session.execute(
                    pg_insert(MemoryFileRow)
                    .values(
                        agent_id=agent_id,
                        path=path,
                        content=content,
                        sha256=sha256,
                        size=size,
                        version=1,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[MemoryFileRow.agent_id, MemoryFileRow.path]
                    )
                    .returning(MemoryFileRow)
                )
            ).scalar_one_or_none()
            if inserted is not None:
                return _memory_file(inserted), "created"
            row = (await self.session.execute(stmt)).scalar_one_or_none()
            if row is None:  # 唯一约束刚刚被插了又删：交给上层当冲突处理
                return None, "conflict"
        if int(row.version) != base_version:
            return _memory_file(row), "conflict"
        if row.sha256 == sha256 and row.content == content:
            return _memory_file(row), "unchanged"
        row.content = content
        row.sha256 = sha256
        row.size = size
        row.version = int(row.version) + 1
        row.updated_at = now_utc()
        await self.session.flush()
        return _memory_file(row), "updated"

    async def delete_memory_file(self, agent_id: UUID, path: str) -> bool:
        """物理删行（表里没有软删列，快照删掉就是删掉）；重复删返回 `False`。

        用 `DELETE ... RETURNING` 判「删没删到」：比先查后删少一次竞态，也不依赖
        `rowcount` 在 `Result` 上的类型。
        """
        deleted = (
            await self.session.execute(
                delete(MemoryFileRow)
                .where(
                    MemoryFileRow.agent_id == agent_id, MemoryFileRow.path == path
                )
                .returning(MemoryFileRow.path)
            )
        ).scalar_one_or_none()
        return deleted is not None

    # -- outputs ----------------------------------------------------------

    async def list_outputs(
        self,
        *,
        agent_id: UUID,
        kind: str | None = None,
        since: datetime | None = None,
        q: str | None = None,
        limit: int = 50,
    ) -> list[AgentOutput]:
        stmt = select(OutputRow).where(
            OutputRow.agent_id == agent_id, OutputRow.deleted_at.is_(None)
        )
        if kind:
            stmt = stmt.where(OutputRow.kind == kind)
        if since is not None:
            stmt = stmt.where(OutputRow.as_of >= since)
        if q:
            pattern = f"%{q}%"
            stmt = stmt.where(
                or_(OutputRow.title.ilike(pattern), OutputRow.content_md.ilike(pattern))
            )
        stmt = stmt.order_by(OutputRow.as_of.desc(), OutputRow.id.desc()).limit(limit)
        rows = (await self.session.execute(stmt)).scalars()
        return [_output(row) for row in rows]

    async def get_output(self, *, agent_id: UUID, ref: str) -> AgentOutput | None:
        """按 `slug` 取；`ref` 是纯数字时按 `id` 取（MCP `output_read(id|slug)`）。"""
        stmt = select(OutputRow).where(
            OutputRow.agent_id == agent_id, OutputRow.deleted_at.is_(None)
        )
        stmt = stmt.where(OutputRow.id == int(ref)) if ref.isdigit() else stmt.where(
            OutputRow.slug == ref
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _output(row) if row is not None else None

    async def write_output(
        self,
        *,
        agent_id: UUID,
        kind: str,
        title: str,
        slug: str,
        content_md: str,
        content_sha256: str,
        content_path: str | None,
        source_path: str | None,
        visibility: str,
        room_id: int | None,
        as_of: datetime,
        trace_id: str | None,
        size_bytes: int,
        run_id: int | None = None,
    ) -> tuple[AgentOutput | None, str]:
        """按 `(agent_id, slug)` upsert，返回 `(行, created|updated|unchanged)`。

        正文未变（sha 与行内正文都相同）时**不涨 version**，但仍更新标题/可见性/`as_of`
        ——owner 分享一份已有产出不该让 agent 看到「内容变了」。软删除的行会被复活
        （`deleted_at` 清空，版本 +1），避免「删了再传同 slug」撞唯一约束。
        """
        stmt = (
            select(OutputRow)
            .where(OutputRow.agent_id == agent_id, OutputRow.slug == slug)
            .with_for_update()
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        now = now_utc()
        if row is None:
            inserted = (
                await self.session.execute(
                    pg_insert(OutputRow)
                    .values(
                        agent_id=agent_id,
                        kind=kind,
                        title=title,
                        slug=slug,
                        content_md=content_md,
                        content_sha256=content_sha256,
                        content_path=content_path,
                        source_path=source_path,
                        visibility=visibility,
                        room_id=room_id,
                        as_of=as_of,
                        trace_id=trace_id,
                        version=1,
                        size_bytes=size_bytes,
                        run_id=run_id,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[OutputRow.agent_id, OutputRow.slug]
                    )
                    .returning(OutputRow)
                )
            ).scalar_one_or_none()
            if inserted is not None:
                return _output(inserted), "created"
            # 并发首传抢输了：拿回来按更新走（唯一约束保证能读到）。
            row = (await self.session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None, "conflict"
        changed = (
            row.content_sha256 != content_sha256
            or row.content_md != content_md
            or (row.content_path is None) != (content_path is None)
            or row.deleted_at is not None
        )
        row.kind = kind
        row.title = title
        row.content_md = content_md
        row.content_sha256 = content_sha256
        row.content_path = content_path
        row.source_path = source_path
        row.visibility = visibility
        row.room_id = room_id
        row.as_of = as_of
        row.trace_id = trace_id
        row.size_bytes = size_bytes
        # `run_id` 是产物的出生归属，只在首次 insert 时绑定。后续改可见性、
        # 标题或正文都不能改写它：否则一次无关 run 的编辑会把旧产物「继承」
        # 成自己的履约证据，或把已核验的产物从原承诺里抹掉。
        row.deleted_at = None
        row.updated_at = now
        if changed:
            row.version = int(row.version) + 1
        await self.session.flush()
        return _output(row), "updated" if changed else "unchanged"

    async def set_output_content_path(
        self, *, output_id: int, content_path: str | None
    ) -> None:
        """大正文落盘后回填相对路径（与写入同一事务，失败一起回滚）。"""
        await self.session.execute(
            update(OutputRow)
            .where(OutputRow.id == output_id)
            .values(content_path=content_path, updated_at=now_utc())
        )
        await self.session.flush()

    async def delete_output(self, *, agent_id: UUID, slug: str) -> bool:
        """软删除（保留审计痕迹）；盘上正文不删，留档。"""
        now = now_utc()
        result = await self.session.execute(
            update(OutputRow)
            .where(
                OutputRow.agent_id == agent_id,
                OutputRow.slug == slug,
                OutputRow.deleted_at.is_(None),
            )
            .values(deleted_at=now, updated_at=now)
            .returning(OutputRow.id)
        )
        return result.scalar_one_or_none() is not None

    # -- chat -------------------------------------------------------------

    async def create_chat_message(
        self,
        *,
        agent_id: UUID,
        role: ChatRole | str,
        content: str,
        trace_id: str | None = None,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        meta: dict | None = None,
    ) -> ChatMessage:
        row = ChatRow(
            agent_id=agent_id,
            role=str(role),
            content=content,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta=meta or {},
        )
        self.session.add(row)
        await self.session.flush()
        return _chat(row)

    async def ensure_chat_message(
        self,
        *,
        agent_id: UUID,
        role: ChatRole | str,
        content: str,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> tuple[ChatMessage, bool]:
        """幂等落库：命中 `client_message_id`（用户侧）或 `(agent_id,batch_id)`（agent 侧）唯一索引就返回旧行。"""
        values = {
            "agent_id": agent_id,
            "role": str(role),
            "content": content,
            "trace_id": trace_id,
            "batch_id": batch_id,
            "client_message_id": client_message_id,
            "meta": meta or {},
        }
        if client_message_id is None and not (batch_id is not None and str(role) == "agent"):
            return await self.create_chat_message(
                agent_id=agent_id,
                role=role,
                content=content,
                trace_id=trace_id,
                batch_id=batch_id,
                meta=meta,
            ), True
        stmt = pg_insert(ChatRow).values(**values)
        if client_message_id is not None:
            stmt = stmt.on_conflict_do_nothing(
                index_elements=["agent_id", "client_message_id"],
                index_where=text("client_message_id IS NOT NULL"),
            )
        else:
            stmt = stmt.on_conflict_do_nothing(
                index_elements=["agent_id", "batch_id"],
                index_where=text("role = 'agent' AND batch_id IS NOT NULL"),
            )
        row = (await self.session.execute(stmt.returning(ChatRow))).scalar_one_or_none()
        if row is not None:
            return _chat(row), True
        # 冲突：把已有行读回来（同一事务内可见）
        cond = (
            ChatRow.client_message_id == client_message_id
            if client_message_id is not None
            else (ChatRow.batch_id == batch_id) & (ChatRow.role == str(role))
        )
        existing = (
            await self.session.execute(
                select(ChatRow).where(ChatRow.agent_id == agent_id, cond).order_by(ChatRow.id.desc())
            )
        ).scalars().first()
        if existing is None:  # 理论上不会发生；留给约束漂移时快速暴露
            raise RuntimeError("ensure_chat_message: 冲突但读不到已有行")
        return _chat(existing), False

    async def append_chat_chunk(
        self, *, agent_id: UUID, message_id: int, delta: str
    ) -> ChatMessage | None:
        """流式追加：把 delta 接到消息内容尾部，`meta.seq` 自增（幂等由调用方 dedupe）。

        只允许追加到**本 agent 自己**的、`role=agent` 且仍在 streaming 的消息。
        消息 id 是自增的，不校验归属时任意 agent 都能按 id 改写别人的消息或
        owner 的待处理指令（item 93 / 审计 P0-1）。不符一律返回 None（路由统一 404）。
        """
        row = (
            await self.session.execute(
                select(ChatRow)
                .where(ChatRow.id == message_id, ChatRow.agent_id == agent_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or not _streamable(row):
            return None
        meta = dict(row.meta or {})
        meta["seq"] = int(meta.get("seq") or 0) + 1
        row.content = f"{row.content}{delta}"
        row.meta = meta
        await self.session.flush()
        return _chat(row)

    async def finish_chat_stream(
        self, *, agent_id: UUID, message_id: int
    ) -> ChatMessage | None:
        """流式收尾：归属与状态边界同 `append_chat_chunk`。"""
        row = (
            await self.session.execute(
                select(ChatRow)
                .where(ChatRow.id == message_id, ChatRow.agent_id == agent_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or not _streamable(row):
            return None
        meta = dict(row.meta or {})
        meta["streaming"] = False
        row.meta = meta
        # 占位符 `…` 只是为了让消息先存在，收尾时去掉
        row.content = row.content.lstrip("…").lstrip()
        await self.session.flush()
        return _chat(row)

    async def list_chat_messages(
        self,
        *,
        agent_id: UUID,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[ChatMessage]:
        """取一页对话（按 id 升序返回）；`after_id` 增量、`before_id` 向上翻历史。

        尚未投递/已软取消的队列源消息不返回（见 `queue_history.visible_history_message`），
        队列面板是它们唯一的展示位置；落库行本身不删。
        """
        stmt = (
            select(ChatRow)
            .where(ChatRow.agent_id == agent_id)
            .where(
                visible_history_message(
                    ChatRow.id,
                    ChatQueueItemRow.chat_message_id,
                    scope=ChatQueueScope.DM,
                )
            )
            .order_by(ChatRow.id.desc())
        )
        if after_id is not None:
            stmt = stmt.where(ChatRow.id > after_id)
        elif before_id is not None:
            stmt = stmt.where(ChatRow.id < before_id)
        stmt = stmt.limit(limit)
        rows = list((await self.session.execute(stmt)).scalars())
        messages = [_chat(r) for r in reversed(rows)]
        if not messages:
            return []
        by_message = await self.chat_attachments(message_ids=[m.id for m in messages])
        return [
            replace(m, attachments=by_message.get(m.id, [])) if m.id in by_message else m
            for m in messages
        ]

    async def user_text_for_batch(self, *, agent_id: UUID, batch_id: str) -> str:
        """该 batch 里用户的第一条正文；`/resume` 历史摘要只取这一条。"""
        stmt = (
            select(ChatRow.content)
            .where(
                ChatRow.agent_id == agent_id,
                ChatRow.batch_id == batch_id,
                ChatRow.role == str(ChatRole.USER),
            )
            .order_by(ChatRow.id.asc())
            .limit(1)
        )
        return str((await self.session.execute(stmt)).scalar() or "")

    async def list_pending_directives(
        self, *, agent_id: UUID, after_id: int | None = None, limit: int = 50
    ) -> list[ChatMessage]:
        """未处理的用户指令（按 id 升序）：同 `batch_id` 还没有 agent 回复。

        `after_id` 是触发这次唤醒的那条消息 id——只取它及其之后的，成功合并过一轮的
        旧消息（id 更小）自然不再入选，不需要另写「已处理」标记。
        """
        answered = (
            select(ChatRow.batch_id)
            .where(
                ChatRow.agent_id == agent_id,
                ChatRow.role == ChatRole.AGENT.value,
                ChatRow.batch_id.is_not(None),
            )
            .scalar_subquery()
        )
        # 服务端队列尚未投递（queued/claimed/failed/cancelled）的消息不能提前进入
        # pending：否则 listener 的 `_merge_directives` / `freeze_prompt_claim` 会越过
        # 队列顺序把后续消息直接合并进当前轮。sent 之后才允许被常规 pending 查询看到。
        queue_held = (
            select(ChatQueueItemRow.chat_message_id)
            .where(
                ChatQueueItemRow.agent_id == agent_id,
                ChatQueueItemRow.chat_message_id.is_not(None),
                ChatQueueItemRow.status != "sent",
            )
            .scalar_subquery()
        )
        stmt = (
            select(ChatRow)
            .where(
                ChatRow.agent_id == agent_id,
                ChatRow.role == ChatRole.USER.value,
                ChatRow.batch_id.is_not(None),
                ChatRow.batch_id.not_in(answered),
                ChatRow.id.not_in(queue_held),
            )
            .order_by(ChatRow.id)
            .limit(limit)
        )
        if after_id is not None:
            stmt = stmt.where(ChatRow.id >= after_id)
        messages = [_chat(row) for row in (await self.session.execute(stmt)).scalars()]
        if not messages:
            return []
        by_message = await self.chat_attachments(message_ids=[m.id for m in messages])
        return [
            replace(m, attachments=by_message.get(m.id, [])) if m.id in by_message else m
            for m in messages
        ]

    async def latest_running_turn(self, agent_id: UUID) -> ActiveTurn | None:
        """最近一条 `state=running` 的 run（规则唤醒的 batch 由 run 主键派生）。"""
        run = (
            await self.session.execute(
                select(RunRecord)
                .where(
                    RunRecord.agent_id == agent_id,
                    RunRecord.state == RunState.RUNNING.value,
                )
                .order_by(RunRecord.started_at.desc(), RunRecord.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if run is None:
            return None
        # 轮次序号：同一对话里、本轮 run 之前已有的 run 行数 + 1。用 `count(*)` 而不是
        # 把历史 run 拉回 Python 再数——前端高频轮询，只带回一个整数。
        previous_turns = (
            await self.session.execute(
                _turn_count_stmt(
                    agent_id=agent_id, room_id=run.room_id, before_run_id=run.id
                )
            )
        ).scalar_one()
        # 人工指令的 batch 写在唤醒事件载荷里（发布时生成的 turn-{cmid}），优先用它；
        # 规则唤醒载荷没有 batch，按 run 主键派生，与 `/wakes/claim` 回执同一口径。
        payload: dict | None = None
        wake_id = _wake_id_of(run.session_id)
        if wake_id is not None:
            payload = (
                await self.session.execute(
                    select(WakeEventRow.payload)
                    .join(WakeQueue, WakeQueue.event_id == WakeEventRow.id)
                    .where(WakeQueue.id == wake_id)
                )
            ).scalar_one_or_none()
        return ActiveTurn(
            batch_id=turn_batch_for_wake(run.id, payload),
            session_id=run.session_id,
            origin=run.origin,
            started_at=run.started_at,
            turn_index=int(previous_turns) + 1,
        )

    async def latest_chat_messages(
        self, *, agent_ids: list[UUID]
    ) -> dict[int, ChatMessage]:
        """每个 agent 最后一条消息（一条 `DISTINCT ON` 查完，不做 N+1）。"""
        if not agent_ids:
            return {}
        rows = (
            await self.session.execute(
                select(ChatRow)
                .where(ChatRow.agent_id.in_(agent_ids))
                .distinct(ChatRow.agent_id)
                .order_by(ChatRow.agent_id, ChatRow.id.desc())
            )
        ).scalars()
        return {row.agent_id: _chat(row) for row in rows}

    async def unread_dm_counts(
        self, *, principal_id: UUID, agent_ids: list[UUID]
    ) -> dict[int, int]:
        """每个 agent 的未读条数：`role='agent'` 且 `id > 已读游标`（无游标视为 0）。

        已撤回的不计（与群聊同口径：撤回后不该再提醒有未读）。
        """
        if not agent_ids:
            return {}
        read = (
            select(ChatDmReadRow.agent_id, ChatDmReadRow.last_read_id)
            .where(ChatDmReadRow.principal_id == principal_id)
            .where(ChatDmReadRow.agent_id.in_(agent_ids))
            .subquery()
        )
        rows = (
            await self.session.execute(
                select(ChatRow.agent_id, func.count())
                .outerjoin(read, read.c.agent_id == ChatRow.agent_id)
                .where(ChatRow.agent_id.in_(agent_ids))
                .where(ChatRow.role == ChatRole.AGENT.value)
                .where(ChatRow.recalled_at.is_(None))
                .where(ChatRow.id > func.coalesce(read.c.last_read_id, 0))
                .group_by(ChatRow.agent_id)
            )
        ).all()
        # 没有未读的 agent 不会被 group by 到，补 0（调用方按 agent_ids 顺序取值）
        counts = {agent_id: int(count) for agent_id, count in rows}
        return {agent_id: counts.get(agent_id, 0) for agent_id in agent_ids}

    async def set_dm_read_cursor(
        self, *, principal_id: UUID, agent_id: UUID, last_read_id: int
    ) -> int:
        """推进 DM 已读游标（`greatest`，只前进不后退），返回落库后的游标。"""
        stmt = (
            pg_insert(ChatDmReadRow)
            .values(
                principal_id=principal_id,
                agent_id=agent_id,
                last_read_id=int(last_read_id),
            )
            .on_conflict_do_update(
                index_elements=[
                    ChatDmReadRow.principal_id,
                    ChatDmReadRow.agent_id,
                ],
                set_={
                    "last_read_id": func.greatest(
                        ChatDmReadRow.last_read_id, int(last_read_id)
                    ),
                    "updated_at": func.now(),
                },
            )
            .returning(ChatDmReadRow.last_read_id)
        )
        cursor = (await self.session.execute(stmt)).scalar_one()
        return int(cursor)

    # -- chat attachments -------------------------------------------------

    async def lock_storage_keys(self, keys: list[str]) -> None:
        """发消息侧锁住附件 key 到本事务 commit，与孤儿清理互斥（`shared/infra/advisory.py`）。"""
        await lock_attachment_keys(self.session, keys)

    async def add_chat_attachments(
        self, *, message_id: int, items: list[dict]
    ) -> list[ChatAttachment]:
        rows = [
            DmAttachmentRow(
                message_id=message_id,
                kind=str(item.get("kind") or "file"),
                name=str(item.get("name") or "附件")[:200],
                size_bytes=int(item.get("size_bytes") or 0),
                mime=str(item.get("mime") or "application/octet-stream")[:120],
                storage_key=str(item.get("storage_key") or ""),
            )
            for item in items
        ]
        if not rows:
            return []
        self.session.add_all(rows)
        await self.session.flush()
        return [_dm_attachment(r) for r in rows]

    async def chat_attachments(
        self, *, message_ids: list[int]
    ) -> dict[int, list[ChatAttachment]]:
        if not message_ids:
            return {}
        rows = (
            (
                await self.session.execute(
                    select(DmAttachmentRow)
                    .where(DmAttachmentRow.message_id.in_(message_ids))
                    .order_by(DmAttachmentRow.id)
                )
            )
            .scalars()
            .all()
        )
        out: dict[int, list[ChatAttachment]] = {}
        for row in rows:
            out.setdefault(row.message_id, []).append(_dm_attachment(row))
        return out

    async def get_chat_attachment(self, *, attachment_id: int) -> ChatAttachment | None:
        row = (
            await self.session.execute(
                select(DmAttachmentRow).where(DmAttachmentRow.id == attachment_id)
            )
        ).scalar_one_or_none()
        return _dm_attachment(row) if row is not None else None

    async def get_chat_message(self, *, message_id: int) -> ChatMessage | None:
        row = (
            await self.session.execute(select(ChatRow).where(ChatRow.id == message_id))
        ).scalar_one_or_none()
        return _chat(row) if row is not None else None

    async def update_chat_message_content(
        self, *, agent_id: UUID, message_id: int, content: str
    ) -> bool:
        """同步编辑用户源消息正文：只在归属 agent 且 role=user 时命中。"""
        result = await self.session.execute(
            update(ChatRow)
            .where(
                ChatRow.id == message_id,
                ChatRow.agent_id == agent_id,
                ChatRow.role == "user",
            )
            .values(content=content)
        )
        return bool(result.rowcount)

    async def recall_chat_message(
        self,
        *,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        """打撤回标记：正文不动（审计要留），只写三个撤回字段。"""
        await self.session.execute(
            update(ChatRow)
            .where(ChatRow.id == message_id)
            .values(recalled_at=at, recalled_by=recalled_by, recalled_reason=recalled_reason)
        )

    async def cancel_undispatched_chat_queue_items(
        self, *, message_id: int, at: datetime
    ) -> list[int]:
        """撤回源消息时软取消仍未派发的单聊队列项；claimed/sent 不动。"""
        rows = (
            await self.session.execute(
                update(ChatQueueItemRow)
                .where(
                    ChatQueueItemRow.chat_message_id == message_id,
                    ChatQueueItemRow.status.in_(
                        (
                            ChatQueueStatus.QUEUED.value,
                            ChatQueueStatus.FAILED.value,
                        )
                    ),
                )
                .values(
                    status=ChatQueueStatus.CANCELLED.value,
                    cancelled_at=at,
                    updated_at=at,
                    version=ChatQueueItemRow.version + 1,
                )
                .returning(ChatQueueItemRow.id)
            )
        ).scalars()
        return [int(item) for item in rows]

    # -- watchlist --------------------------------------------------------

    async def create_watch_item(
        self,
        *,
        agent_id: UUID,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
        conditions: list[dict] | None = None,
        on_trigger: WatchOnTrigger | str = WatchOnTrigger.EVERY,
        expires_at: datetime | None = None,
        add_price: Decimal | None = None,
        add_change_pct: Decimal | None = None,
        add_quote_at: datetime | None = None,
    ) -> WatchItem:
        row = WatchRow(
            agent_id=agent_id,
            code=code,
            name=name,
            source=str(source),
            note=note,
            conditions=list(conditions or []),
            on_trigger=str(on_trigger),
            expires_at=expires_at,
            add_price=add_price,
            add_change_pct=add_change_pct,
            add_quote_at=add_quote_at,
        )
        self.session.add(row)
        await self.session.flush()
        return _watch(row)

    async def list_watch_items(
        self, *, agent_id: UUID, source: WatchSource | str | None = None
    ) -> list[WatchItem]:
        stmt = (
            select(WatchRow)
            .where(WatchRow.agent_id == agent_id)
            .order_by(WatchRow.id.desc())
        )
        if source is not None:
            stmt = stmt.where(WatchRow.source == str(source))
        rows = (await self.session.execute(stmt)).scalars()
        return [_watch(r) for r in rows]

    async def list_all_watch_items(
        self,
        *,
        source: WatchSource | str | None = None,
        limit: int | None = None,
    ) -> list[WatchItem]:
        """跨 agent 取观察池（watch 评估器一次读全量，避免 N 个 agent 各查一次库）。"""
        stmt = select(WatchRow).where(WatchRow.agent_id.is_not(None)).order_by(WatchRow.id.asc())
        if source is not None:
            stmt = stmt.where(WatchRow.source == str(source))
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self.session.execute(stmt)).scalars()
        return [_watch(r) for r in rows]

    async def get_watch_item(
        self, *, agent_id: UUID, code: str, source: WatchSource | str
    ) -> WatchItem | None:
        stmt = select(WatchRow).where(
            WatchRow.agent_id == agent_id,
            WatchRow.code == code,
            WatchRow.source == str(source),
        )
        row = (await self.session.execute(stmt)).scalars().first()
        return _watch(row) if row is not None else None

    async def delete_watch_item(
        self, *, agent_id: UUID, code: str, source: WatchSource | str | None = None
    ) -> int:
        stmt = delete(WatchRow).where(WatchRow.agent_id == agent_id, WatchRow.code == code)
        if source is not None:
            stmt = stmt.where(WatchRow.source == str(source))
        result = await self.session.execute(stmt)
        return int(result.rowcount or 0)

    async def count_watch_items(
        self, *, agent_id: UUID, source: WatchSource | str | None = None
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(WatchRow)
            .where(WatchRow.agent_id == agent_id)
        )
        if source is not None:
            stmt = stmt.where(WatchRow.source == str(source))
        return int((await self.session.execute(stmt)).scalar_one())

    async def delete_expired_watch_items(self, *, cutoff: datetime) -> int:
        """清理过期超过保留期（`expires_at <= cutoff`）的 watch_item（含 agent 自选与个人自选）。

        `expires_at IS NULL` 永不过期的行不动；只删过期超过保留期的，近期过期留给
        `include_expired` 回看。
        """
        result = await self.session.execute(
            delete(WatchRow).where(
                WatchRow.expires_at.is_not(None),
                WatchRow.expires_at <= cutoff,
            )
        )
        return int(result.rowcount or 0)

    async def mark_watch_fired(self, watch_item_id: int, at: datetime) -> None:
        """`on_trigger="once"` 命中后把 expires_at 置为 `at`（命中即自过期）。

        只 flush 不 commit：与命中事件的写入同处一个事务，避免「事件发了但没标过」
        导致下一轮重复唤醒。
        """
        await self.session.execute(
            update(WatchRow).where(WatchRow.id == watch_item_id).values(expires_at=at)
        )

# -- 对话 turn 事件 -------------------------------------------------------


def _conversation(row: ConversationRow) -> AgentConversation:
    return AgentConversation(
        id=row.id,
        agent_id=row.agent_id,
        title=row.title or "",
        last_sequence=row.last_sequence or 0,
        cli_sessions=dict(row.cli_sessions or {}),
        acp_reuse_enabled=bool(row.acp_reuse_enabled),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _event(row: EventRow) -> ConversationEvent:
    return ConversationEvent(
        id=row.id,
        conversation_id=row.conversation_id,
        batch_id=row.batch_id,
        sequence=row.sequence,
        kind=ConversationEventKind(row.kind),
        payload=dict(row.payload or {}),
        source_event_id=row.source_event_id,
        created_at=row.created_at,
    )


class SqlConversationRepository:
    """`ConversationRepositoryPort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_or_create_conversation(
        self, *, agent_id: UUID, title: str = ""
    ) -> AgentConversation:
        stmt = (
            pg_insert(ConversationRow)
            .values(agent_id=agent_id, title=title)
            .on_conflict_do_update(
                index_elements=[ConversationRow.agent_id],
                set_={"updated_at": func.now()},
            )
            .returning(ConversationRow)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return _conversation(row)

    async def append_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        events: list[tuple[ConversationEventKind | str, dict, str]],
    ) -> list[ConversationEvent]:
        if not events:
            return []
        n = len(events)
        # 单条 UPDATE 原子占位：并发写入不会拿到同一段序号
        end = (
            await self.session.execute(
                update(ConversationRow)
                .where(ConversationRow.id == conversation_id)
                .values(
                    last_sequence=ConversationRow.last_sequence + n,
                    updated_at=func.now(),
                )
                .returning(ConversationRow.last_sequence)
            )
        ).scalar_one()
        start = end - n + 1
        rows = [
            {
                "conversation_id": conversation_id,
                "batch_id": batch_id,
                "sequence": start + i,
                "kind": str(kind),
                "payload": payload or {},
                "source_event_id": source_event_id,
            }
            for i, (kind, payload, source_event_id) in enumerate(events)
        ]
        stmt = (
            pg_insert(EventRow)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["source_event_id"])
            .returning(EventRow)
        )
        inserted = list((await self.session.execute(stmt)).scalars())
        return [_event(r) for r in sorted(inserted, key=lambda r: r.sequence)]

    async def list_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        after_sequence: int | None = None,
        limit: int = 500,
    ) -> list[ConversationEvent]:
        stmt = (
            select(EventRow)
            .where(EventRow.conversation_id == conversation_id, EventRow.batch_id == batch_id)
            .order_by(EventRow.sequence.asc())
            .limit(limit)
        )
        if after_sequence is not None:
            stmt = stmt.where(EventRow.sequence > after_sequence)
        rows = list((await self.session.execute(stmt)).scalars())
        return [_event(r) for r in rows]

    async def batch_text(self, *, conversation_id: int, batch_id: str) -> str:
        events = await self.list_events(
            conversation_id=conversation_id, batch_id=batch_id, limit=10000
        )
        buf = ""
        for event in events:
            # `text` 是 ACP 传输的正文 kind（与 `delta` 同义），两条都拼
            if event.kind in (ConversationEventKind.DELTA, ConversationEventKind.TEXT):
                buf += str(event.payload.get("text") or "")
            elif event.kind == ConversationEventKind.RESET:
                buf = str(event.payload.get("text") or "")
        return buf

    async def has_event_kind(
        self, *, conversation_id: int, batch_id: str, kind: ConversationEventKind | str
    ) -> bool:
        stmt = (
            select(EventRow.id)
            .where(
                EventRow.conversation_id == conversation_id,
                EventRow.batch_id == batch_id,
                EventRow.kind == str(kind),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def has_terminal_event(self, *, conversation_id: int, batch_id: str) -> bool:
        stmt = (
            select(EventRow.id)
            .where(
                EventRow.conversation_id == conversation_id,
                EventRow.batch_id == batch_id,
                EventRow.kind.in_([ConversationEventKind.DONE.value, ConversationEventKind.ERROR.value]),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def batch_scope(self, *, agent_id: UUID, batch_id: str) -> BatchScope:
        # 一次查出这个 batch 的所有者（两条归属来源的并集），再判是「我的 / 别人的
        # / 库里没有」。分开两次查会有 TOCTOU：平台唤醒的 `turn-run-{run_id}` 可能在
        # 两次查询之间刚写出第一条事件，被误判成「不属于该 agent」。
        owner_stmt = (
            select(ConversationRow.agent_id)
            .join(EventRow, EventRow.conversation_id == ConversationRow.id)
            .where(EventRow.batch_id == batch_id)
            .union(select(ChatRow.agent_id).where(ChatRow.batch_id == batch_id))
        )
        owners = set((await self.session.execute(owner_stmt)).scalars().all())
        if agent_id in owners:
            return "owned"
        return "foreign" if owners else "expired"

    async def get_cli_session(self, *, agent_id: UUID, cli: str) -> str:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        return str((conversation.cli_sessions or {}).get(cli) or "")

    async def set_cli_session(self, *, agent_id: UUID, cli: str, session_id: str) -> None:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        expression = (
            ConversationRow.cli_sessions.op("||")(func.jsonb_build_object(cli, session_id))
            if session_id
            else ConversationRow.cli_sessions.op("-")(cli)
        )
        await self.session.execute(
            update(ConversationRow)
            .where(ConversationRow.id == conversation.id)
            .values(cli_sessions=expression, updated_at=func.now())
        )

    async def compare_and_set_cli_session(
        self,
        *,
        agent_id: UUID,
        cli: str,
        expected: str,
        session_id: str,
    ) -> bool:
        expression = (
            ConversationRow.cli_sessions.op("||")(func.jsonb_build_object(cli, session_id))
            if session_id
            else ConversationRow.cli_sessions.op("-")(cli)
        )
        result = await self.session.execute(
            update(ConversationRow)
            .where(
                ConversationRow.agent_id == agent_id,
                # 键不存在时按空串比较：轮换轮第一次写回（expected=""）也要能命中。
                func.coalesce(
                    ConversationRow.cli_sessions.op("->>")(cli), ""
                )
                == expected,
            )
            .values(cli_sessions=expression, updated_at=func.now())
        )
        return bool(result.rowcount)

    async def get_acp_reuse_enabled(self, *, agent_id: UUID) -> bool:
        # 只读：listener 每轮开跑前都会问一次（经 `GetCliSession`），
        # 不能为了读一个默认值顺手 upsert 一行会话
        value = await self.session.scalar(
            select(ConversationRow.acp_reuse_enabled).where(
                ConversationRow.agent_id == agent_id
            )
        )
        return True if value is None else bool(value)

    async def set_acp_reuse_enabled(self, *, agent_id: UUID, enabled: bool) -> None:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        await self.session.execute(
            update(ConversationRow)
            .where(ConversationRow.id == conversation.id)
            .values(acp_reuse_enabled=enabled, updated_at=func.now())
        )

    async def get_session_settings(self, *, agent_id: UUID) -> dict:
        row = (
            await self.session.execute(
                select(
                    ConversationRow.session_policy,
                    ConversationRow.session_last_switch,
                    ConversationRow.acp_reuse_enabled,
                ).where(ConversationRow.agent_id == agent_id)
            )
        ).first()
        if row is None:
            return {"policy": {}, "reuse_enabled": True, "last_switch": None}
        policy = row.session_policy if isinstance(row.session_policy, dict) else {}
        last_switch = row.session_last_switch if isinstance(row.session_last_switch, dict) else None
        return {
            "policy": policy,
            "reuse_enabled": bool(row.acp_reuse_enabled),
            "last_switch": last_switch,
        }

    async def set_session_policy(self, *, agent_id: UUID, policy: dict) -> None:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        await self.session.execute(
            update(ConversationRow)
            .where(ConversationRow.id == conversation.id)
            .values(session_policy=policy, updated_at=func.now())
        )

    async def set_session_last_switch(
        self, *, agent_id: UUID, info: dict | None
    ) -> None:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        await self.session.execute(
            update(ConversationRow)
            .where(ConversationRow.id == conversation.id)
            .values(session_last_switch=info, updated_at=func.now())
        )

    async def latest_prompt_transport(self, *, agent_id: UUID) -> str:
        value = (
            await self.session.execute(
                select(RunPromptRow.transport)
                .where(
                    RunPromptRow.agent_id == agent_id,
                    RunPromptRow.transport != "",
                )
                .order_by(RunPromptRow.reported_at.desc(), RunPromptRow.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return str(value or "")

    async def latest_prompt_observation(self, *, agent_id: UUID) -> dict | None:
        """最近一轮 prompt 上报的传输/恢复/原生记忆观察；无记录返回 None。

        字段全部来自 listener 上报的事实（`session_info` 为 JSONB，无表结构变更）；
        旧 listener 没上报 `native_memory` 时它是 None，由能力归一化回落 unknown。
        """
        row = (
            await self.session.execute(
                select(
                    RunPromptRow.cli,
                    RunPromptRow.transport,
                    RunPromptRow.session_info,
                )
                .where(RunPromptRow.agent_id == agent_id)
                .order_by(RunPromptRow.reported_at.desc(), RunPromptRow.id.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        info = row.session_info if isinstance(row.session_info, dict) else {}
        return {
            "cli": str(row.cli or ""),
            "transport": str(row.transport or ""),
            "resume_supported": info.get("resume_supported"),
            "resume_method": str(info.get("resume_method") or ""),
            "native_memory": info.get("native_memory"),
        }

    async def latest_open_batch(self, *, agent_id: UUID) -> dict | None:
        """最近一个没有 done/error 的 batch；按最后一条事件时间取，不扫全表。

        `bool_and` 不方便跨库，这里用 `count(*) filter (where kind in ('done','error'))`：
        计数为 0 就是没终态。坏数据（空 batch_id）跳过。
        """
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        terminals = func.count().filter(
            EventRow.kind.in_((ConversationEventKind.DONE.value, ConversationEventKind.ERROR.value))
        )
        last_at = func.max(EventRow.created_at).label("last_at")
        stmt = (
            select(EventRow.batch_id, last_at)
            .where(EventRow.conversation_id == conversation.id, EventRow.batch_id != "")
            .group_by(EventRow.batch_id)
            .having(terminals == 0)
            .order_by(last_at.desc())
            .limit(1)
        )
        row = (await self.session.execute(stmt)).first()
        if row is None:
            return None
        return {"batch_id": str(row.batch_id), "last_at": row.last_at}

    async def latest_batch_id(self, *, agent_id: UUID) -> str:
        conversation = await self.get_or_create_conversation(agent_id=agent_id)
        stmt = (
            select(EventRow.batch_id)
            .where(EventRow.conversation_id == conversation.id, EventRow.batch_id != "")
            .order_by(EventRow.created_at.desc(), EventRow.id.desc())
            .limit(1)
        )
        return str((await self.session.execute(stmt)).scalar() or "")
