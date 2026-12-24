"""承诺履约的只读证据读取（PostgreSQL）。

只查、不判定、不合成：查不到的行返回空。`coverage` 由调用方按「这张表这次查询是否
可用」设置（本实现能正常返回就代表可用；异常会向上抛，不会悄悄吞成「没跑」）。
"""
from __future__ import annotations

import json
from collections.abc import Collection
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.commitment import (
    DECLARATION_AGENDA_DONE as _AGENDA_DONE,
)
from app.agent.domain.commitment import (
    DECLARATION_WAKE_DONE as _WAKE_DONE,
)
from app.agent.domain.commitment import (
    ArtifactEvidence,
    Commitment,
    CommitmentScope,
    Declaration,
    RunEvidence,
    ToolEvidence,
    ToolPhase,
)
from app.agent.domain.commitment_tools import canonical_tool_name
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus
from app.shared.kernel.time import to_cn


def normalize_tool_name(name: str) -> str:
    """与 listener 同口径：`mcp__server__emotion_get` → `emotion_get`。

    自建脚本的归一需要 call 的 `rawInput`，走 `canonical_tool_name`；这里保留
    只做 MCP 名字兼容的简写。
    """
    return canonical_tool_name(name)


def _as_of_from_content(content: Any) -> datetime | None:
    """从 MCP 信封 `{fact,gap,evidence,as_of}` 取 as_of；没有就 None。"""
    if content is None:
        return None
    payload = content
    if isinstance(content, str):
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
    if isinstance(payload, list):
        parts = [
            part.get("text", "")
            for part in payload
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return _as_of_from_content("".join(parts))
    if not isinstance(payload, dict):
        return None
    raw = payload.get("as_of")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip().replace("Z", "+00:00")
        try:
            return to_cn(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def _ok_from_status(status: Any) -> bool | None:
    value = str(status or "").strip().lower()
    if value in {"ok", "success", "succeeded", "completed", "done"}:
        return True
    if value in {"error", "failed", "failure", "cancelled", "canceled", "timeout"}:
        return False
    return None


def _call_id_of(payload: dict) -> str:
    for key in ("call_id", "tool_call_id", "tool_use_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


class SqlCommitmentEvidenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_commitment_agenda(self, commitment_id: str) -> list[AgendaItem]:
        from app.agent.infrastructure.models import AgendaItem as AgendaRow

        rows = (
            await self.session.execute(
                select(AgendaRow)
                .where(AgendaRow.commitment_id == commitment_id)
                .order_by(AgendaRow.due_at)
            )
        ).scalars()
        return [
            AgendaItem(
                id=row.id,
                agent_id=row.agent_id,
                kind=AgendaKind(row.kind),
                question=row.question,
                due_at=to_cn(row.due_at),
                priority=row.priority,
                status=AgendaStatus(row.status),
                created_by=row.created_by,
                body=row.body,
                result_note_id=row.result_note_id,
                created_at=to_cn(row.created_at),
                commitment_id=row.commitment_id,
                trigger_event_id=row.trigger_event_id,
                dispatched_at=to_cn(row.dispatched_at) if row.dispatched_at else None,
            )
            for row in rows
        ]

    async def runs_for_triggers(
        self,
        *,
        agent_id: UUID,
        trigger_event_ids: list[int],
        scope: CommitmentScope,
        room_id: int | None = None,
    ) -> list[RunEvidence]:
        if not trigger_event_ids:
            return []
        from app.shared.events.infrastructure.models import RunRecord as RunRow

        stmt = select(RunRow).where(
            RunRow.agent_id == agent_id,
            RunRow.trigger_event_id.in_(trigger_event_ids),
        )
        rows = (await self.session.execute(stmt.order_by(RunRow.started_at))).scalars()
        return [
            RunEvidence(
                run_id=row.id,
                # scope 用 run 自己的 room，而不是承诺的 room：跨 room 的 run
                # 必须在判定时被 scope 不等拒掉，不能借查询结果冒充。
                scope=CommitmentScope(
                    owner_user_id=scope.owner_user_id,
                    agent_id=agent_id,
                    room_id=row.room_id,
                ),
                started_at=to_cn(row.started_at),
                ended_at=to_cn(row.ended_at) if row.ended_at else None,
                state=row.state,
                outcome=row.outcome,
                trigger_event_id=row.trigger_event_id,
                trigger_occurrence_at=None,
                session_id=row.session_id,
                failure_reason=row.failure_reason,
            )
            for row in rows
        ]

    async def tool_evidence_for_runs(
        self,
        *,
        agent_id: UUID,
        run_ids: list[int],
        self_built_tools: Collection[str] = (),
    ) -> tuple[list[ToolEvidence], dict[int, bool]]:
        if not run_ids:
            return [], {}
        from app.agent.infrastructure.models import AgentConversation as ConversationRow
        from app.agent.infrastructure.models import (
            AgentConversationEvent as EventRow,
        )

        rows = (
            await self.session.execute(
                select(EventRow, ConversationRow.agent_id)
                .join(
                    ConversationRow,
                    ConversationRow.id == EventRow.conversation_id,
                )
                .where(
                    ConversationRow.agent_id == agent_id,
                    EventRow.kind.in_(("tool_call", "tool_result")),
                )
                .order_by(EventRow.created_at, EventRow.sequence)
            )
        ).all()

        run_id_set = set(run_ids)
        # ACP 的 `tool_result` 只有 `call_id/status/content`，没有 `name`；工具名
        # 必须按同一 run 内的同一 `call_id` 回到对应 `tool_call` 取，不能按顺序
        # 或同轮其它调用猜。`(run_id, call_id)` 是这里的配对键。
        events: list[tuple[EventRow, int, str, dict]] = []
        call_names: dict[tuple[int, str], str] = {}
        call_inputs: dict[tuple[int, str], Any] = {}
        for event, _owner in rows:
            source = event.source_event_id or ""
            prefix, _, _rest = source.partition(":")
            try:
                run_id = int(prefix)
            except ValueError:
                continue
            if run_id not in run_id_set:
                continue
            payload = event.payload or {}
            call_id = _call_id_of(payload)
            if not call_id:
                continue
            events.append((event, run_id, call_id, payload))
            if event.kind != "tool_call":
                continue
            key = (run_id, call_id)
            raw_name = str(payload.get("name") or "").strip()
            if raw_name:
                call_names[key] = raw_name
            if payload.get("input") is not None:
                # 参数常常晚于首帧 `tool_call` 到达；保留最后一次非空 rawInput，
                # 用它把 `Bash` 归一成 `tools/<name>.py` 指向的自建工具。
                call_inputs[key] = payload.get("input")

        evidence: list[ToolEvidence] = []
        calls: set[tuple[int, str]] = set()
        results: set[tuple[int, str]] = set()
        for event, run_id, call_id, payload in events:
            key = (run_id, call_id)
            raw_name = str(payload.get("name") or call_names.get(key) or "")
            name = canonical_tool_name(
                raw_name,
                call_inputs.get(key, payload.get("input")),
                self_built_tools,
            )
            if event.kind == "tool_call":
                calls.add(key)
                evidence.append(
                    ToolEvidence(
                        call_id=call_id,
                        run_id=run_id,
                        name=name,
                        phase=ToolPhase.CALL,
                        at=to_cn(event.created_at),
                    )
                )
            else:
                results.add(key)
                content = payload.get("content")
                evidence.append(
                    ToolEvidence(
                        call_id=call_id,
                        run_id=run_id,
                        name=name,
                        phase=ToolPhase.RESULT,
                        at=to_cn(event.created_at),
                        ok=_ok_from_status(payload.get("status")),
                        error=str(payload.get("error") or "") or None,
                        data_as_of=_as_of_from_content(content),
                    )
                )
        complete = {run_id: True for run_id in run_ids}
        for run_id, call_id in calls - results:
            complete[run_id] = False
        return evidence, complete

    async def artifacts_for_runs(
        self, *, agent_id: UUID, run_ids: list[int]
    ) -> tuple[list[ArtifactEvidence], bool]:
        if not run_ids:
            return [], True
        from app.agent.infrastructure.models import AgentOutput as OutputRow

        rows = (
            await self.session.execute(
                select(OutputRow).where(
                    OutputRow.agent_id == agent_id,
                    OutputRow.run_id.in_(run_ids),
                    OutputRow.deleted_at.is_(None),
                )
            )
        ).scalars()
        return (
            [
                ArtifactEvidence(
                    artifact_id=str(row.id),
                    kind=str(row.kind),
                    run_id=int(row.run_id),
                    created_at=to_cn(row.created_at),
                )
                for row in rows
                if row.run_id is not None
            ],
            True,
        )

    async def wake_delivered_at(self, *, event_ids: list[int]) -> dict[int, datetime]:
        if not event_ids:
            return {}
        from app.shared.events.infrastructure.models import WakeQueue as WakeRow

        rows = (
            await self.session.execute(
                select(WakeRow.event_id, WakeRow.claimed_at).where(
                    WakeRow.event_id.in_(event_ids),
                    WakeRow.claimed_at.is_not(None),
                )
            )
        ).all()
        return {
            int(event_id): to_cn(claimed_at)
            for event_id, claimed_at in rows
            if claimed_at is not None
        }

    async def discard_queued_wakes(self, *, event_ids: list[int]) -> int:
        """把尚未认领的唤醒置 skipped；已 claimed/running 的不动（那一轮已经在跑）。"""
        if not event_ids:
            return 0
        from sqlalchemy import update

        from app.shared.events.infrastructure.models import WakeQueue as WakeRow

        result = await self.session.execute(
            update(WakeRow)
            .where(
                WakeRow.event_id.in_(event_ids),
                WakeRow.status == "queued",
            )
            .values(status="skipped")
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def listener_last_seen(self, agent_id: UUID) -> datetime | None:
        from sqlalchemy import Column, DateTime, Uuid, func, select, table

        channel = table(
            "bridge_channel",
            Column("agent_id", Uuid),
            Column("last_seen_at", DateTime(timezone=True)),
        )
        value = (
            await self.session.execute(
                select(func.max(channel.c.last_seen_at)).where(
                    channel.c.agent_id == agent_id
                )
            )
        ).scalar_one_or_none()
        return to_cn(value) if value is not None else None

    async def declarations_for(
        self,
        *,
        commitment: Commitment,
        agenda_ids: list[int],
        runs: list[RunEvidence],
    ) -> list[Declaration]:
        declarations: list[Declaration] = []
        for run in runs:
            if run.ended_at is not None and run.outcome:
                declarations.append(
                    Declaration(
                        kind=_WAKE_DONE,
                        at=run.ended_at,
                        run_id=run.run_id,
                        outcome=run.outcome,
                    )
                )
        if agenda_ids:
            from app.agent.infrastructure.models import AgendaItem as AgendaRow
            from app.agent.infrastructure.models import Note as NoteRow

            # 先物化成 list：下面要用它两遍（先收集 note_id，再生成声明），
            # ScalarResult 只能迭代一次，第二遍会静默变成空。
            agenda_rows = list(
                (
                    await self.session.execute(
                        select(AgendaRow).where(
                            AgendaRow.id.in_(agenda_ids),
                            AgendaRow.agent_id == commitment.scope.agent_id,
                        )
                    )
                ).scalars()
            )
            # 只有 agent 显式 `agenda_done` 收尾的行才算完成声明；系统自动收尾
            # （超窗停逾期提醒 / 静音 / 撤权 / 承诺缺失，带 `auto_closed_at`）绝不
            # 冒充自述完成，否则普通承诺会被误判 `declared_done` 而收不到 missed 通知。
            declared_rows = [
                row
                for row in agenda_rows
                if row.status == AgendaStatus.DONE.value and row.auto_closed_at is None
            ]
            note_ids = [
                row.result_note_id for row in declared_rows if row.result_note_id
            ]
            notes = (
                {
                    note.id: note
                    for note in (
                        await self.session.execute(select(NoteRow).where(NoteRow.id.in_(note_ids)))
                    ).scalars()
                }
                if note_ids
                else {}
            )
            for row in declared_rows:
                note = notes.get(row.result_note_id) if row.result_note_id else None
                at = note.created_at if note is not None else row.dispatched_at
                if at is None:
                    # 没有可验证的完成时刻：不编一个时间点塞进声明。
                    continue
                declarations.append(
                    Declaration(
                        kind=_AGENDA_DONE,
                        at=to_cn(at),
                        text=(note.claim if note is not None else ""),
                    )
                )
        return declarations


__all__ = ["SqlCommitmentEvidenceRepository", "normalize_tool_name"]
