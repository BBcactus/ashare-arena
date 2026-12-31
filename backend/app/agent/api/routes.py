"""编排领域 REST（前端「对话/我的」与 MCP 工具共用同一批用例）。

身份一律来自认证依赖（`agent_id` 不取请求体）；写操作落审计。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.agent.api.uploads import read_single_upload
from app.agent.application.acp_sessions import (
    ConsumeSessionRotate,
    GetAcpReuse,
    ListAcpSessions,
    RequestSessionRotate,
    ResetAcpSession,
    ResumeAcpSession,
    SetAcpReuse,
    parse_chat_command,
)
from app.agent.application.activity import GetActivity
from app.agent.application.attachments import (
    AttachmentStore,
    chat_scope,
)
from app.agent.application.chat import (
    CHAT_MESSAGES_DEFAULT_LIMIT,
    CHAT_MESSAGES_MAX_LIMIT,
    AppendAgentReply,
    GetActiveTurn,
    ListMessages,
    ListPendingDirectives,
    RecallDirectMessage,
)
from app.agent.application.chat_queue import (
    CHAT_QUEUE_DEFAULT_LIMIT,
    CHAT_QUEUE_MAX_LIMIT,
    CancelChatQueueItem,
    EditChatQueueItem,
    EnqueueDirectMessage,
    ListChatQueue,
    PromoteChatQueueItem,
    RetryChatQueueItem,
    advance_chat_queue,
)
from app.agent.application.content_guard import ensure_plain_text
from app.agent.application.conversation_search import SearchConversations
from app.agent.application.disciplines import (
    ListDisciplines,
    PrepareSceneMemory,
    ProposeDiscipline,
    RecordDisciplineFeedback,
    UpdateDiscipline,
)
from app.agent.application.memory_files import (
    DeleteMemoryFile,
    ListMemoryFiles,
    WriteMemoryFile,
)
from app.agent.application.memory_graph_search import SearchMemoryGraph
from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.application.model_selection import (
    ClearModelSelection,
    GetModelSelection,
    ReportModelOptions,
    RequestModelRefresh,
    SetModelSelection,
)
from app.agent.application.outputs import (
    DEFAULT_OUTPUT_LIMIT,
    MAX_OUTPUT_LIMIT,
    DeleteOutput,
    ListOutputs,
    ReadOutput,
    WriteOutput,
)
from app.agent.application.prompt_report import ReportPrompt
from app.agent.application.prompt_snapshot import issue_prompt, record_delivery
from app.agent.application.rooms import CreateRoomMention
from app.agent.application.session_digest import ListSessionDigests
from app.agent.application.session_settings import (
    GetSessionPolicy,
    ReportSessionSwitch,
    SetSessionPolicy,
)
from app.agent.application.turns import (
    WEB_EGRESS_NOTE,
    AppendTurnEvents,
    GetCliSession,
    GetTurnCancel,
    ListTurnEvents,
    RequestTurnCancel,
    SetCliSession,
    web_egress_calls,
)
from app.agent.application.utterance_actions import (
    action_metrics,
    open_actions_for_prompt,
    record_reply_actions,
    resolve_actions,
)
from app.agent.application.wake import CreateSelfTrigger, ExpirePlans, ScheduleWake
from app.agent.application.wake_skips import (
    DEFAULT_LIMIT as DEFAULT_SKIP_LIMIT,
)
from app.agent.application.wake_skips import (
    MAX_LIMIT as MAX_SKIP_LIMIT,
)
from app.agent.application.wake_skips import (
    ListWakeSkips,
)
from app.agent.application.watchlist import (
    AddWatch,
    ListWatch,
    ListWatchForAgents,
    RemoveWatch,
)
from app.agent.application.workspace import (
    AddAgenda,
    CloseAgenda,
    CreatePlan,
    DropAgenda,
    GetDesk,
    ListAgenda,
    ListNotes,
    ListPlans,
    SetDesk,
    UpdatePlan,
    WriteNote,
)
from app.agent.domain.discipline import load_discipline_items
from app.agent.domain.memory_files import MAX_MEMORY_PATH_CHARS
from app.agent.domain.models import (
    AgendaKind,
    AgendaStatus,
    ChatRole,
    PlanStatus,
    RecallActor,
    WatchSource,
)
from app.agent.domain.outputs import MAX_OUTPUT_TITLE_CHARS, OUTPUT_KINDS, OUTPUT_VISIBILITIES
from app.agent.domain.verbal_commitment import verbal_commitment_signal
from app.agent.infrastructure.chat_queue_repository import SqlChatQueueRepository
from app.agent.infrastructure.feed_repository import SqlAgentActionRepository
from app.agent.infrastructure.model_selection import SqlModelSelectionRepository
from app.agent.infrastructure.output_store import OutputFileStore
from app.agent.infrastructure.prompt_repository import SqlPromptStore
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import (
    SqlAgentRepository,
    SqlConversationRepository,
)
from app.agent.infrastructure.watch_quotes import MarketWatchQuoteAdapter
from app.analysis.infrastructure.limit_up_history_repository import (
    SqlLimitUpHistoryMarket,
)
from app.identity.api.deps import (
    SSE_AUTH_RECHECK_SECONDS,
    AgentIdentityDep,
    AgentScope,
    AgentScopeDep,
    OwnerIdentityDep,
    OwnerOrServiceDep,
    ReadAgentIdentityDep,
    UserDep,
    identity_credentials_current,
)
from app.identity.application.capability_upgrade import SettleCapabilityNotices
from app.identity.application.users import ListMyAgents
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.capability_upgrade_repository import (
    SqlCapabilityUpgradeRepository,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.access import SESSION_HEADER
from app.shared.events.infrastructure.directory import (
    SqlAgentDirectory,
    SqlDeliveryScope,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict, DomainError, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok
from app.shared.kernel.schemas import AwareDateTime
from app.shared.kernel.time import now_utc
from app.shared.kernel.trace import get_trace_id
from app.shared.kernel.uuid_values import json_dumps
from app.strategy.application.role_cards import GetAgentRoleCard
from app.strategy.infrastructure.repository import SqlRoleRepository

_SSE_NL = chr(10)
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1", tags=["agent"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


def ok(fact=None, **kwargs) -> dict:
    """本地薄封装：`{fact,gap,evidence,as_of}` 塞进 REST envelope 的 data。"""
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


def _require_own_agent(identity: AgentIdentity, agent_id: UUID) -> None:
    """路径里的 `agent_id` 必须就是凭据对应的 agent；越权一律 404（不泄露存在性）。"""
    if identity.agent.id != agent_id:
        raise NotFound("agent 不存在", code="agent.not_found")


def _apply_dispatch_to_fact(fact: dict, dispatch: dict) -> dict:
    """把 `DispatchChatQueue` 结果回写到入队响应（仅匹配本条队列项时才覆盖 event_id）。"""
    items = list(dispatch.get("items") or [])
    queue = fact.get("queue")
    current_id = queue.get("id") if isinstance(queue, dict) else None
    matched = next(
        (item for item in items if item.get("id") == current_id), None
    ) if current_id is not None else None
    if matched is not None:
        fact["queue"] = matched
        fact["event_id"] = matched.get("event_id") or dispatch.get("event_id")
        fact["woken_agents"] = list(dispatch.get("woken_agents") or [])
        if dispatch.get("batch_id"):
            fact["batch_id"] = dispatch["batch_id"]
        fact["merged"] = bool(dispatch.get("merged"))
        fact["dispatched"] = True
    elif dispatch.get("dispatched"):
        fact["dispatched"] = False
        fact["queue_advanced"] = True
    else:
        fact["dispatched"] = False
        if dispatch.get("reason"):
            fact["dispatch_reason"] = dispatch["reason"]
        if dispatch.get("blocked_by"):
            fact["blocked_by"] = dispatch["blocked_by"]
        if dispatch.get("error"):
            fact["dispatch_error"] = dispatch["error"]
    return fact


async def _safe_advance_queue(agent_id: UUID) -> dict:
    try:
        return await advance_chat_queue(agent_id)
    except Exception as exc:
        logger.exception("chat queue advance failed agent_id=%s", agent_id)
        return {
            "dispatched": False,
            "reason": "dispatch_error",
            "error": {"code": "chat.queue_dispatch_failed", "message": str(exc)},
        }


async def _send_directive_queued(
    *,
    agent_id: UUID,
    content: str,
    trace_id: str | None,
    client_message_id: str | None,
    attachments: list[dict],
    queue_mode: str | None,
    audit_always: bool,
) -> dict:
    async with session_scope() as session:
        fact = await EnqueueDirectMessage(
            SqlAgentRepository(session), SqlChatQueueRepository(session)
        ).execute(
            agent_id=agent_id,
            content=content,
            trace_id=trace_id,
            client_message_id=client_message_id,
            attachments=attachments,
            queue_mode=queue_mode,
        )
        await session.commit()
    dispatch = await _safe_advance_queue(agent_id)
    _apply_dispatch_to_fact(fact, dispatch)
    if audit_always or not fact.get("deduped"):
        queue = fact.get("queue") if isinstance(fact.get("queue"), dict) else {}
        async with session_scope() as session:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(agent_id),
                    action="chat.directive",
                    subject_type="chat_message",
                    subject_id=str(fact["message"]["id"]),
                    result="success",
                    detail={
                        "event_id": fact.get("event_id"),
                        "woken": fact.get("woken_agents") or [],
                        "batch_id": fact.get("batch_id"),
                        "queue_id": queue.get("id"),
                        "queue_status": queue.get("status"),
                    },
                ),
            )
            await session.commit()
    return fact


def _queue_dispatch_summary(dispatch: dict) -> dict:
    summary = {
        "dispatched": bool(dispatch.get("dispatched")),
        "reason": dispatch.get("reason"),
    }
    for key in ("event_id", "batch_id", "woken_agents", "queue_item_ids"):
        if key in dispatch:
            summary[key] = dispatch[key]
    if dispatch.get("error"):
        summary["error"] = dispatch["error"]
    if dispatch.get("blocked_by"):
        summary["blocked_by"] = dispatch["blocked_by"]
    return summary


class DeskBody(BaseModel):
    thesis: str | None = Field(None, max_length=2000)
    watchlist: list[str] | None = None
    open_questions: list[str] | None = None
    constraints: dict | None = None
    last_review: date | None = None


class AgendaBody(BaseModel):
    kind: AgendaKind = AgendaKind.PLAN
    question: str = Field(..., min_length=1, max_length=500)
    #: naive 按上海墙上时间补时区（`AwareDateTime`）：agent 常忘带 `+08:00`，
    #: 原样透传会让 `due_at <= now` 抛 TypeError 变成 500。
    due_at: AwareDateTime
    priority: int = Field(2, ge=0, le=2)


class CloseAgendaBody(BaseModel):
    """`/close` 保留 done|dropped 两档（老契约）；`/done` 只收尾为 done。"""

    status: AgendaStatus = AgendaStatus.DONE
    result_note_id: int | None = None


class DoneAgendaBody(BaseModel):
    """收尾议程：可选挂一条自己写过的结论 note。"""

    result_note_id: int | None = None


class NoteBody(BaseModel):
    subject: str = Field(..., min_length=1, max_length=200)
    claim: str = Field(..., min_length=1, max_length=2000)
    evidence: str = Field(..., min_length=1, max_length=4000)
    confidence: float = Field(..., ge=0.0, le=1.0)
    as_of: datetime | None = None


class PlanBody(BaseModel):
    plan_id: str = Field(..., min_length=1, max_length=64)
    thesis: str = Field(..., min_length=1, max_length=2000)
    evidence: str = ""
    triggers: dict
    sizing: dict
    stop: dict
    invalidations: list
    expiry: datetime | None = None


class PlanPatch(BaseModel):
    status: PlanStatus | None = None
    #: 改状态时的一句话原因（可空；落进审计，owner 在时间线上能看见为什么变）
    reason: str | None = Field(None, max_length=500)
    thesis: str | None = None
    triggers: dict | None = None
    sizing: dict | None = None
    stop: dict | None = None
    invalidations: list | None = None
    expiry: datetime | None = None


class ScheduleWakeBody(BaseModel):
    #: 同 `AgendaBody.due_at`：naive 按上海墙上时间补时区。
    due_at: AwareDateTime
    reason: str = Field(..., min_length=1, max_length=500)
    kind: AgendaKind = AgendaKind.PLAN
    priority: int = Field(2, ge=0, le=2)
    #: 盘后调度（agent 自决）：填 catalog 里已注册的 `schedule.*` 事件名，到点发这条事件；
    #: 不填 = 普通议程（到点发 `agent.agenda_due`）
    event_type: str | None = Field(None, max_length=32)


class SelfTriggerBody(BaseModel):
    subject_type: str = Field(..., min_length=1, max_length=32)
    subject_id: str = Field(..., min_length=1, max_length=64)
    payload: dict = Field(default_factory=dict)
    reason: str = Field("", max_length=200)
    #: 填了就改走群聊社交通道（`room.mention`）：正文里 @ 房内其他成员，定向叫醒他们。
    #: 这条通道不占 self_trigger 的每日 3 条额度（改用每房间每小时的社交配额）。
    room_id: int | None = Field(None, ge=1)
    #: 社交通道的正文（要 @ 到人；`room_id` 为空时忽略）
    content: str = Field("")


class PromptReportBody(BaseModel):
    """listener 每轮上报的实际 prompt（`docs/prompt-management.md` §6.2）。

    派生字段（`content_sha256` / `content_chars`）故意不接收：服务端自己算，客户端上报的
    一律不信。`sections` 是区间列表，正文只存一份。
    """

    run_id: int | None = Field(None, ge=1)
    session_id: str = Field(..., min_length=1, max_length=200)
    batch_id: str = Field("", max_length=200)
    variant: Literal["full", "resume"]
    attempt: int = Field(0, ge=0, le=32767)
    used: bool = False
    transport: str = Field("", max_length=32)
    cli: str = Field("", max_length=64)
    listener_version: str = Field("", max_length=32)
    origin: str = Field("", max_length=200)
    access: str = Field("held", max_length=16)
    trigger_event_id: int | None = None
    content: str
    sections: list[dict] | None = None
    session: dict | None = None
    reported_at: datetime | None = None
    #: 静态段实际走的通道（item 227）。**可空**：老 listener 不传就是 NULL，不能
    #: 因为加字段让升级前的老客户端 422（上线的先后顺序不归我们控制）。
    system_channel: Literal[
        "acp_session_new", "cli_flag", "inline", "reused"
    ] | None = None
    system_chars: int | None = Field(None, ge=0)
    #: 本轮**实际使用**的 CLI 会话 id（item 243 S1b）。**可空**：inline / 起进程就
    #: 失败时真的没有会话；老 listener 也不传——落 NULL，读侧显示「未分组」，
    #: 不拿 8 位 prefix 编一个（那个前缀只够定位、不够分组）。
    context_session_id: str | None = Field(None, max_length=200)


class ChatAttachmentBody(BaseModel):
    storage_key: str = Field(..., max_length=200)
    name: str = Field("附件", max_length=200)
    size_bytes: int = Field(0, ge=0)
    mime: str = Field("application/octet-stream", max_length=120)


class ChatBody(BaseModel):
    content: str = Field("")  # 只发附件时可为空（服务端落 `[附件]`）
    client_message_id: str | None = Field(None, min_length=1, max_length=200)
    queue_mode: Literal["one-by-one", "merged"] | None = None
    trace_id: str | None = Field(None, max_length=64)
    attachments: list[ChatAttachmentBody] = Field(default_factory=list)


class QueueEditBody(BaseModel):
    """编辑 queued 队列项正文；`expected_version` 做乐观并发 CAS。"""

    content: str = Field(default="")
    expected_version: int = Field(ge=0)


class QueuePromoteBody(BaseModel):
    """「立即发送」：设为当前轮结束后的优先下一项（可选版本 CAS）。"""

    expected_version: int | None = Field(default=None, ge=0)


class ChatChunkBody(BaseModel):
    delta: str = Field(..., min_length=1)


class AgentReplyBody(BaseModel):
    content: str = Field(..., min_length=1)
    role: ChatRole = ChatRole.AGENT
    trace_id: str | None = Field(None, max_length=64)
    meta: dict = Field(default_factory=dict)


class WatchBody(BaseModel):
    code: str = Field(..., min_length=1, max_length=16)
    name: str = Field("", max_length=32)
    source: WatchSource = WatchSource.USER
    note: str = Field("", max_length=200)
    #: 阈值条件 `[{"metric","op","value"}]`（AND）与事件条件 `[{"event": "..."}]`（OR）；
    #: 混用时阈值全满足且至少一个事件成立。`[]` 表示只判客观涨跌停。
    conditions: list[dict] | None = Field(
        None,
        description="阈值/事件条件列表：阈值如 [{'metric':'change_pct','op':'>=','value':0.05}]，"
        "事件如 [{'event':'first_seal'}]（first_seal/re_seal/broken_board/seal_ratio_drop，仅个股）",
    )
    on_trigger: str = Field("every", description="every 每交易日再发 / once 只发一次")
    expires_at: str | None = Field(
        None, description="ISO 时间，过期后不再评估（如 2026-11-30T15:00:00+08:00）"
    )


# --------------------------------------------------------------------- desk


@router.get("/desk")
async def get_desk(identity: AgentIdentityDep):
    async with session_scope() as session:
        desk = await GetDesk(SqlAgentRepository(session)).execute(identity.agent.id)
    return ok(
        fact={
            "thesis": desk.thesis,
            "watchlist": desk.watchlist,
            "open_questions": desk.open_questions,
            "constraints": desk.constraints,
            "last_review": desk.last_review.isoformat() if desk.last_review else None,  # date：date 列没有时区概念
        },
        evidence="desk 表（agent 当前立场）",
    )


@router.put("/desk")
async def set_desk(body: DeskBody, identity: AgentIdentityDep):
    async with session_scope() as session:
        agent_id = identity.agent.id
        desk = await SetDesk(SqlAgentRepository(session)).execute(
            agent_id=agent_id,
            thesis=body.thesis,
            watchlist=body.watchlist,
            open_questions=body.open_questions,
            constraints=body.constraints,
            last_review=body.last_review,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="desk.set",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"fields": [k for k, v in body.model_dump().items() if v is not None]},
            ),
        )
        await session.commit()
    return ok(
        fact={
            "thesis": desk.thesis,
            "watchlist": desk.watchlist,
            "open_questions": desk.open_questions,
            "constraints": desk.constraints,
        },
        evidence="desk 表已更新",
    )


# ------------------------------------------------------------------- agenda


@router.get("/agenda")
async def list_agenda(
    identity: AgentIdentityDep,
    status: Annotated[AgendaStatus | None, Query()] = None,
    include_closed: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    compact: Annotated[bool, Query()] = False,
):
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        items = await ListAgenda(repo).execute(
            agent_id=identity.agent.id,
            status=status,
            limit=limit,
            offset=offset,
            include_closed=include_closed,
            compact=compact,
        )
        if status is not None:
            total = await repo.count_agenda(agent_id=identity.agent.id, status=status)
        elif include_closed:
            total = await repo.count_agenda(agent_id=identity.agent.id)
        else:
            total = offset + len(items)
            # 只有一页且返回数等于请求上限时，无法确定是否还有更多。
            if len(items) >= limit:
                total = None  # type: ignore[assignment]
        fact = {
            "items": items,
            "count": len(items),
            "total": total,
            "include_closed": include_closed,
            "has_more": len(items) >= limit,
        }
        if not items:
            closed_done = await repo.count_agenda(agent_id=identity.agent.id, status="done")
            closed_dropped = await repo.count_agenda(
                agent_id=identity.agent.id, status="dropped"
            )
            closed_total = closed_done + closed_dropped
            fact["closed_count"] = closed_total
            if status is None and not include_closed and closed_total:
                fact["hint"] = (
                    f"没有待办议程；另有 {closed_total} 条已关闭（done {closed_done} / "
                    f"dropped {closed_dropped}），需要历史用 include_closed=true（建议配 limit/offset）。"
                )
    return ok(fact=fact, evidence="agenda_item 表")


@router.post("/agenda")
async def add_agenda(body: AgendaBody, identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await AddAgenda(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            kind=body.kind,
            question=body.question,
            due_at=body.due_at,
            priority=body.priority,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="agenda.add",
                subject_type="agenda",
                subject_id=str(fact["agenda_id"]),
                result="success",
                detail={"question": body.question, "due_at": body.due_at.isoformat()},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agenda_item 表已插入")


@router.post("/agenda/{agenda_id}/close")
async def close_agenda(agenda_id: int, body: CloseAgendaBody, identity: AgentIdentityDep):
    """议程收口：`done`（可挂结论 note）或 `dropped`（决定不做）。

    新代码优先用 `/done`；`/close?status=dropped` 保留给「不做了」这一档。
    """
    if body.status not in (AgendaStatus.DONE, AgendaStatus.DROPPED):
        raise InvalidArgument("只能收口为 done 或 dropped")
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        if body.status == AgendaStatus.DROPPED:
            fact = await DropAgenda(repo).execute(
                agent_id=identity.agent.id, agenda_id=agenda_id
            )
        else:
            fact = await CloseAgenda(repo).execute(
                agent_id=identity.agent.id,
                agenda_id=agenda_id,
                result_note_id=body.result_note_id,
            )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="agenda.close",
                subject_type="agenda",
                subject_id=str(agenda_id),
                result="success",
                detail={"status": fact["status"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agenda_item 状态已更新")


@router.post("/agenda/{agenda_id}/done")
async def done_agenda(agenda_id: int, body: DoneAgendaBody, identity: AgentIdentityDep):
    """收尾一件惦记的事：pending/due → done，重复调用幂等。

    不调它议程会一直挂在 `due`：首轮 `agent.agenda_due` 之后，逾期扫描会在宽限期后
    按间隔再次投递 `agent.agenda_due`（有上限），直到这里收尾或议程被取消/撤权。
    """
    async with session_scope() as session:
        fact = await CloseAgenda(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            agenda_id=agenda_id,
            result_note_id=body.result_note_id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="agenda.done",
                subject_type="agenda",
                subject_id=str(agenda_id),
                result="success",
                detail={
                    "result_note_id": fact["result_note_id"],
                    "changed": fact["changed"],
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agenda_item 状态已更新")


# --------------------------------------------------------------------- note


@router.get("/notes")
async def list_notes(
    identity: AgentIdentityDep,
    subject: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    async with session_scope() as session:
        items = await ListNotes(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id, subject=subject, limit=limit
        )
    return ok(fact={"items": items, "count": len(items)}, evidence="note 表（append-only）")


@router.post("/notes")
async def add_note(body: NoteBody, identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await WriteNote(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            subject=body.subject,
            claim=body.claim,
            evidence=body.evidence,
            confidence=body.confidence,
            as_of=body.as_of,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="note.write",
                subject_type="note",
                subject_id=str(fact["note_id"]),
                result="success",
                detail={"subject": body.subject, "confidence": body.confidence},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="note 表已追加")


# --------------------------------------------------------------------- plan


@router.get("/plans")
async def list_plans(
    identity: AgentIdentityDep,
    status: Annotated[PlanStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    async with session_scope() as session:
        items = await ListPlans(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(agent_id=identity.agent.id, status=status, limit=limit)
    return ok(fact={"items": items, "count": len(items)}, evidence="plan 表")


@router.post("/plans")
async def create_plan(body: PlanBody, identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await CreatePlan(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            plan_id=body.plan_id,
            thesis=body.thesis,
            evidence=body.evidence,
            triggers=body.triggers,
            sizing=body.sizing,
            stop=body.stop,
            invalidations=body.invalidations,
            expiry=body.expiry,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="plan.create",
                subject_type="plan",
                subject_id=body.plan_id,
                result="success",
                # to=draft 让历史时间线从创建开始；from 为空表示起点
                detail={"thesis": body.thesis[:200], "to": PlanStatus.DRAFT.value},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="plan 表已插入（draft）")


@router.patch("/plans/{plan_id}")
async def update_plan(
    plan_id: str,
    body: PlanPatch,
    request: Request,
    identity: AgentIdentityDep,
):
    async with session_scope() as session:
        fact = await UpdatePlan(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            plan_id=plan_id,
            status=body.status,
            thesis=body.thesis,
            triggers=body.triggers,
            sizing=body.sizing,
            stop=body.stop,
            invalidations=body.invalidations,
            expiry=body.expiry,
        )
        # 执行过程：listener 唤起时注入 `X-Arena-Session`（`wake:{id}`），记下来才能
        # 从「计划什么时候变的」回到「哪一轮醒着时变的」。会话号可枚举，必须校验归属，
        # 免得 A agent 把变更挂到别人的轮次上。
        session_id = request.headers.get(SESSION_HEADER) or None
        if session_id:
            run = await SqlEventStore(session).get_run_by_session(session_id)
            if run is None or run.agent_id != identity.agent.id:
                session_id = None
        detail: dict = {"fields": fact["updated_fields"]}
        if fact["previous_status"] != fact["status"]:
            detail.update(
                {
                    "from": fact["previous_status"],
                    "to": fact["status"],
                    "reason": body.reason,
                }
            )
        if session_id:
            detail["session_id"] = session_id
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="plan.update",
                subject_type="plan",
                subject_id=plan_id,
                result="success",
                detail=detail,
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="plan 表状态已更新")


# --------------------------------------------------------------------- wake


@router.post("/wake/schedule")
async def schedule_wake(body: ScheduleWakeBody, identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await ScheduleWake(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            due_at=body.due_at,
            reason=body.reason,
            kind=body.kind,
            priority=body.priority,
            event_type=body.event_type,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="wake.schedule",
                subject_type="agenda",
                subject_id=str(fact["agenda_id"]),
                result="success",
                detail={
                    "due_at": body.due_at.isoformat(),
                    "reason": body.reason,
                    "event_type": fact["event_type"],
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="已排入 agenda_item，到点由调度器投递")


@router.post("/events/self-trigger")
async def self_trigger(body: SelfTriggerBody, identity: AgentIdentityDep):
    """`event.create`：agent 自建触发事件（每天 3 条上限，防自激）。

    带 `room_id` 时改走群聊社交通道：落一条房间消息 + 给正文里 @ 到的房内其他成员逐人
    投 `room.mention`（P0 定向）。@ 别人是社交而不是自激，所以这条通道**不占**每日 3 条
    自建额度，改用「每 agent 每房间每小时」的社交配额（`settings.room_mentions_per_hour`）。
    """
    async with session_scope() as session:
        if body.room_id is not None:
            fact = await CreateRoomMention(
                SqlRoomRepository(session),
                PublishEvent(
                    SqlEventStore(session),
                    delivery_scope=SqlDeliveryScope(session),
                ),
                SqlAgentDirectory(session),
            ).execute(
                room_id=body.room_id,
                agent_id=identity.agent.id,
                content=body.content,
                reason=body.reason,
            )
            await audit_record(
                session,
                AuditRecord(
                    actor_type="agent",
                    actor_id=str(identity.agent.id),
                    action="event.create",
                    subject_type="room",
                    subject_id=str(body.room_id),
                    result="success",
                    detail={
                        "event_type": "room.mention",
                        "message_id": fact["message"]["id"],
                        "targets": fact["targets"],
                        "delivered": fact["delivered"],
                        "skipped": fact["skipped"],
                    },
                ),
            )
            await session.commit()
            return ok(
                fact=fact,
                evidence="chat_room_message(agent) 已落库 + room.mention 已定向投递（社交配额，不占自激日限）",
            )
        fact = await CreateSelfTrigger(SqlEventStore(session)).execute(
            agent_id=identity.agent.id,
            subject_type=body.subject_type,
            subject_id=body.subject_id,
            payload=body.payload,
            reason=body.reason,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="event.create",
                subject_type=body.subject_type,
                subject_id=body.subject_id,
                result="success",
                detail={"event_id": fact["event_id"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="event 表已追加（agent.self_trigger）")


class PromptInputs(BaseModel):
    owner_notes: str = Field("", max_length=131072)
    candidate_record: str = Field("", max_length=1024)
    rotation_reason: str = Field("", max_length=256)
    handoff_limit: int = Field(8, ge=0, le=50)
    last_notes_hash: str = Field("", max_length=64)
    candidate_key: str = Field("", max_length=64)
    event_cursor: int | None = Field(None, ge=0)
    memory_enabled: bool = True
    memory_notices: list[Annotated[str, Field(max_length=512)]] = Field(default_factory=list, max_length=32)
    #: 本轮生效的会话策略（listener 已解析好的稳定形状）；老 listener 不发 → 空 dict，
    #: 服务端只少一个「跨日刷新」判断，不编造策略。
    session_policy: dict = Field(default_factory=dict)
    #: 上一会话摘要（CLI 没有 ACP 记录对象时由 listener 给：session_id/turns/total_tokens/
    #: stop_reason/ended_at/rebuild_key/owner_scope）。服务端据此生成交接卡与判定跨日刷新。
    previous_session: dict = Field(default_factory=dict)
    #: 本轮执行端工作目录摘要（`workdir_key()`，与记录里的 `workdir` 同口径）。listener
    #: 一直在发；漏了这个字段时 FastAPI 会静默丢弃，服务端退化成「与记录同路径」，
    #: 换机/换目录永远判不出重建，只能让 adapter 去恢复一个本机不存在的会话。
    workdir: str = Field("", max_length=200)
    #: 轮换意图协议版本：1=旧 listener 只读记录 `ra/rr`；2=读独立 `rt:` 短键，快照
    #: 额外带 `rotate_requested_at/rotate_request_id`（item 534，记录临近 200 字符也可轮换）。
    rotate_protocol: int = Field(1, ge=1, le=10)
    #: 模型重置协议：0=老 listener（不支持在线重置本地默认）；1=listener 能按
    #: `session_decision.model_reset` 在同会话 `session/set_config_option` 重置并核对。
    model_reset_protocol: int = Field(0, ge=0, le=10)


@router.post("/agent/runs/{run_id}/prompt")
async def run_prompt(run_id: int, body: PromptInputs, identity: AgentIdentityDep):
    async with session_scope() as session:
        snapshot = await issue_prompt(session, identity, run_id, **body.model_dump())
    return api_ok(snapshot)


class PromptDelivery(BaseModel):
    snapshot_id: UUID
    variant: Literal["full", "resume"]
    attempt: int = Field(ge=0, le=32767)
    transport: Literal["cli", "acp", "native"]
    cli: str = Field(max_length=64)
    listener_version: str = Field(max_length=32)
    system_channel: Literal["inline", "cli_flag", "acp_session_new", "reused"] | None = None
    outcome: Literal["completed", "failed", "timeout", "cancelled", "token_cutoff"]
    context_session_id: str | None = Field(None, max_length=200)
    session: dict = Field(default_factory=dict)


@router.post("/agent/runs/{run_id}/prompt/delivery")
async def prompt_delivery(run_id: int, body: PromptDelivery, identity: AgentIdentityDep):
    async with session_scope() as session:
        report = await record_delivery(
            session, identity, run_id, session_info=body.session, **body.model_dump(exclude={"session"})
        )
        if body.outcome == "completed" and report.get("created"):
            # item 632：本轮 prompt 真正送达并跑完 → 同事务标记随轮下发的平台能力升级
            # 告知已送达（后续唤醒不再重复注入）；失败/取消/超时不标，由 wake.done 释放重投。
            await SettleCapabilityNotices(
                SqlCapabilityUpgradeRepository(session)
            ).execute(run_id=run_id, now=now_utc())
    return api_ok(report)


@router.post("/agent/prompts")
async def report_prompt(body: PromptReportBody, identity: AgentIdentityDep):
    """prompt 审计上报（listener 调用）。

    **旁路语义**：这不是交易链路的一环，落库失败也只影响审计——listener 侧 catch 后继续
    唤醒。重复上报走 `ON CONFLICT DO NOTHING`，返回 200 + `created=false`，不报 409。
    """
    async with session_scope() as session:
        fact = await ReportPrompt(SqlPromptStore(session)).execute(
            agent_id=identity.agent.id, **body.model_dump()
        )
    return ok(
        fact=fact,
        evidence="run_prompt 表；幂等键 agent_id+session_id+variant+attempt",
    )


@router.post("/system/expire-plans")
async def expire_plans(_actor: OwnerOrServiceDep):
    """运维/调度：把到期计划置 expired（幂等）。运维通道（owner / service）。"""
    async with session_scope() as session:
        count = await ExpirePlans(SqlAgentRepository(session)).execute()
    return api_ok({"expired": count})


# --------------------------------------------------------------------- chat


@router.get("/activity")
async def get_activity(
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    category: Annotated[
        str | None,
        Query(description="trade / market / risk / plan / memory / system"),
    ] = None,
):
    """agent 活动流：唤醒 / 笔记 / 计划 / 议程合成一条倒序时间线（只读）。

    `category` 只做服务端筛选（前端 Tab 也本地过滤，这里是给「更多」翻页用的）。
    """
    async with session_scope() as session:
        result = await GetActivity(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(identity.agent.id, limit=limit, category=category)
    return api_ok(result.to_dict())  # 已是四段结构，别再包一层


@router.get("/chat/messages")
async def list_chat_messages(
    identity: ReadAgentIdentityDep,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    before_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=CHAT_MESSAGES_MAX_LIMIT)] = CHAT_MESSAGES_DEFAULT_LIMIT,
):
    """对话消息（升序）：无游标=最新一页；`after_id` 增量；`before_id` 向上翻历史。

    信封 `{items, count, has_more}`，`has_more` 指该方向还有更早的（对齐 rooms 消息）。
    只读历史入口：用户 JWT 可以带 `X-Arena-Agent: <软删 agent>` 查看旧对话（`chat_message`
    在软删保留清单里），写路径仍只认活 agent。
    """
    async with session_scope() as session:
        fact = await ListMessages(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            after_id=after_id,
            before_id=before_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="chat_message 表（append-only）")


@router.get("/chat/active-turn")
async def get_active_turn(identity: AgentIdentityDep):
    """当前正在跑的一轮（agent 通道，前端据此决定要不要订阅 turn 事件流）。

    规则唤醒没有用户消息，`/chat/messages` 里派生不出 batch；这里给平台侧的
    `run_record.state=running` 事实。跑完回 `batch_id=null`——已结束的轮次不重放。
    """
    async with session_scope() as session:
        fact = await GetActiveTurn(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id
        )
    return ok(fact=fact, evidence="run_record（state=running）+ 唤醒事件载荷的 batch_id")


@router.get("/chat/pending")
async def list_pending_directives(
    identity: AgentIdentityDep,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """未处理的用户指令（agent 通道，listener 专用）：同 batch 还没有 agent 回复。

    listener 被 `human.directive` 叫醒时拿它把「离线期间连发的几条」合并成一轮 prompt；
    `after_id` 传触发这次唤醒的 message_id，已合并过的旧消息不会再被重复发送。
    """
    async with session_scope() as session:
        items = await ListPendingDirectives(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id, after_id=after_id, limit=limit
        )
    return ok(
        fact={"items": items, "count": len(items)},
        evidence="chat_message 表（同 batch 尚无 agent 回复）",
    )


@router.get("/chat/queue")
async def list_chat_queue(
    identity: OwnerIdentityDep,
    status: Annotated[
        str | None,
        Query(description="queued / claimed / sent / failed / cancelled；不传=未终结"),
    ] = None,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=CHAT_QUEUE_MAX_LIMIT)] = CHAT_QUEUE_DEFAULT_LIMIT,
):
    """单聊持久队列：按入队顺序返回服务端队列项（只读）。

    队列项只在 agent 空闲且没有未结束唤醒时才派发；运行中发送的非空消息
    留在 `queued`，等当前轮结束后由调度器/事件触发派发。**这里没有暂停、
    插话或恢复当前轮的能力**。
    """
    async with session_scope() as session:
        fact = await ListChatQueue(SqlChatQueueRepository(session)).execute(
            agent_id=identity.agent.id,
            scope="dm",
            statuses=[status] if status else None,
            after_id=after_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="chat_queue_item（持久队列；派发=当前无运行轮次）")


@router.post("/chat/queue/{item_id}/cancel")
async def cancel_chat_queue_item(item_id: int, identity: OwnerIdentityDep):
    """取消未派发的单聊队列项；已派发（claimed/sent）不可撤回（409）。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        fact = await CancelChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id, agent_id=agent_id, scope="dm"
        )
        if fact["cancelled"]:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(agent_id),
                    action="chat.queue_cancel",
                    subject_type="chat_queue_item",
                    subject_id=str(item_id),
                    result="success",
                    detail={"client_message_id": fact["item"].get("client_message_id")},
                ),
            )
        await session.commit()
    dispatch = await _safe_advance_queue(agent_id)
    fact["dispatch"] = _queue_dispatch_summary(dispatch)
    return ok(fact=fact, evidence="chat_queue_item.status=cancelled（仅未派发项可取消）")


@router.post("/chat/queue/{item_id}/retry")
async def retry_chat_queue_item(item_id: int, identity: OwnerIdentityDep):
    """把 failed 的单聊队列项重新置 `queued` 并尝试派发（幂等重试不重复投递）。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        fact = await RetryChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id, agent_id=agent_id, scope="dm"
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.queue_retry",
                subject_type="chat_queue_item",
                subject_id=str(item_id),
                result="success",
                detail={"client_message_id": fact["item"].get("client_message_id")},
            ),
        )
        await session.commit()
    dispatch = await _safe_advance_queue(agent_id)
    fact["dispatch"] = _queue_dispatch_summary(dispatch)
    matched = next(
        (
            item
            for item in (dispatch.get("items") or [])
            if item.get("id") == fact["item"]["id"]
        ),
        None,
    )
    if matched is not None:
        fact["item"] = matched
        fact["dispatched"] = True
        fact["event_id"] = dispatch.get("event_id")
        fact["batch_id"] = dispatch.get("batch_id")
        fact["woken_agents"] = list(dispatch.get("woken_agents") or [])
        fact["merged"] = bool(dispatch.get("merged"))
    else:
        fact["dispatched"] = False
        fact["dispatch_reason"] = dispatch.get("reason") or "queued"
    return ok(fact=fact, evidence="chat_queue_item.status=queued + 空闲时立即派发")


@router.post("/chat/queue/{item_id}/edit")
async def edit_chat_queue_item(
    item_id: int, body: QueueEditBody, identity: OwnerIdentityDep
):
    """编辑仍在排队的单聊消息（仅 queued；原 id/幂等键/附件保留，version CAS）。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        fact = await EditChatQueueItem(
            SqlChatQueueRepository(session),
            chat_repo=SqlAgentRepository(session),
        ).execute(
            item_id,
            agent_id=agent_id,
            scope="dm",
            content=body.content,
            expected_version=body.expected_version,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.queue_edit",
                subject_type="chat_queue_item",
                subject_id=str(item_id),
                result="success",
                detail={
                    "client_message_id": fact["item"].get("client_message_id"),
                    "version": fact["item"].get("version"),
                    "attachments_kept": fact.get("attachments_kept", 0),
                },
            ),
        )
        await session.commit()
    return ok(
        fact=fact,
        evidence="chat_queue_item.content 已更新（仅 queued；version CAS；附件保留）",
    )


@router.post("/chat/queue/{item_id}/promote")
async def promote_chat_queue_item(
    item_id: int, body: QueuePromoteBody, identity: OwnerIdentityDep
):
    """把 queued 项设为当前轮完成后的优先下一项（不是 pause/steer/中断）。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        fact = await PromoteChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id,
            agent_id=agent_id,
            scope="dm",
            expected_version=body.expected_version,
        )
        if fact["promoted"]:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(agent_id),
                    action="chat.queue_promote",
                    subject_type="chat_queue_item",
                    subject_id=str(item_id),
                    result="success",
                    detail={
                        "client_message_id": fact["item"].get("client_message_id"),
                        "priority_order": fact["priority_order"],
                        "version": fact["item"].get("version"),
                    },
                ),
            )
        await session.commit()
    dispatch = await _safe_advance_queue(agent_id)
    fact["dispatch"] = _queue_dispatch_summary(dispatch)
    matched = next(
        (
            item
            for item in (dispatch.get("items") or [])
            if item.get("id") == fact["item"]["id"]
        ),
        None,
    )
    if matched is not None:
        fact["item"] = matched
        fact["dispatched"] = True
        fact["event_id"] = dispatch.get("event_id")
        fact["batch_id"] = dispatch.get("batch_id")
        fact["woken_agents"] = list(dispatch.get("woken_agents") or [])
        fact["merged"] = bool(dispatch.get("merged"))
    else:
        fact["dispatched"] = False
        fact["dispatch_reason"] = dispatch.get("reason") or "queued"
    return ok(
        fact=fact,
        evidence="已设为当前轮结束后的优先下一项（不打断当前轮；空闲时才立即派发）",
    )


@router.post("/chat/messages")
async def send_directive(body: ChatBody, identity: OwnerIdentityDep):
    """用户指令：持久入队（同 `client_message_id` 幂等），空闲时立即投递 `human.directive`。

    只认人的凭证（用户 JWT / dev 兜底）；agent apikey 一律 403——这条路由决定
    被唤醒会话的 `origin=human:*` → `access=full`，不能由 agent 自己触发（item 91）。
    当前轮运行中时消息留在服务端持久队列，等当前轮结束再派发（不是 pause/steer）。
    """
    agent_id = identity.agent.id
    fact = await _send_directive_queued(
        agent_id=agent_id,
        content=body.content,
        trace_id=body.trace_id,
        client_message_id=body.client_message_id,
        attachments=[item.model_dump() for item in body.attachments],
        queue_mode=body.queue_mode,
        audit_always=True,
    )
    status = (fact.get("queue") or {}).get("status")
    evidence = (
        "chat_message 已落库 + human.directive 已投递"
        if status == "sent"
        else "chat_message 已落库 + 进入持久队列（等当前轮完成）"
    )
    return ok(fact=fact, evidence=evidence)


@router.post("/chat/attachments")
async def upload_chat_attachment(
    identity: AgentIdentityDep,
    request: Request,
):
    """单聊附件（两步式）：先落盘拿 `storage_key`，发消息时带 `attachments` 关联。

    与房间附件共用一套存储与校验（白名单 / 10MB 单文件 / 单条 ≤8 个），
    只是落盘目录是 `chat_{agent_id}`、下载走 `/chat/attachments/{id}`。
    鉴权（`AgentIdentityDep`）先于 multipart 解析；`request` 入参不触发 FastAPI
    的 body 预解析，匿名请求不会让服务器先解析并落临时盘；读 form 时只接受一个
    `file` part，超 10MB 在落盘前就 413。
    """
    upload = await read_single_upload(request)
    item = AttachmentStore().save(
        scope=chat_scope(identity.agent.id),
        filename=upload.filename,
        mime=upload.content_type,
        data=upload.data,
    )
    return ok(
        fact=item,
        evidence=f"附件已落盘（{len(upload.data)} 字节），发消息时带 storage_key 关联",
    )


@router.get("/chat/attachments/{attachment_id}")
async def download_chat_attachment(attachment_id: int, identity: ReadAgentIdentityDep):
    """下载单聊附件：附件 → 消息 → 必须是当前身份这个 agent 的对话。"""
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        item = await repo.get_chat_attachment(attachment_id=attachment_id)
        if item is None:
            raise NotFound("附件不存在", code="attachment.not_found")
        message = await repo.get_chat_message(message_id=item.message_id)
        if message is None or message.agent_id != identity.agent.id:
            raise NotFound("附件不存在", code="attachment.not_found")
    path = AttachmentStore().locate(item.storage_key)
    if path is None:
        raise NotFound("附件文件已丢失", code="attachment.not_found")
    return FileResponse(
        path,
        media_type=item.mime,
        filename=item.name,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post("/chat/messages/{message_id}/chunk")
async def append_chat_chunk(message_id: int, body: ChatChunkBody, identity: AgentIdentityDep):
    """流式增量：agent/listener 边跑边追加，前端轮询或 SSE 都能看到气泡变长。

    只能追加到**本 agent 自己**的、`role=agent` 且仍在 streaming 的消息；消息 id
    是自增的，不校验归属时任意 agent 能按 id 改写别人的消息或 owner 指令
    （item 93 / 审计 P0-1）。不符一律 404，不泄露消息是否存在。
    """
    ensure_plain_text(body.delta, field="消息增量")
    async with session_scope() as session:
        row = await SqlAgentRepository(session).append_chat_chunk(
            agent_id=identity.agent.id, message_id=message_id, delta=body.delta
        )
        if row is None:
            raise NotFound("消息不存在", code="chat.message_not_found")
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="chat.chunk",
                subject_type="chat_message",
                subject_id=str(message_id),
                result="success",
                trace_id=get_trace_id(),
                detail={"delta_chars": len(body.delta)},
            ),
        )
        await session.commit()
    return ok(fact=row.to_payload(), evidence="chat_message 增量追加")


@router.post("/chat/messages/{message_id}/finish")
async def finish_chat_stream(message_id: int, identity: AgentIdentityDep):
    """流式收尾：清 streaming 标记并去掉占位符；归属与状态边界同 `chunk`。"""
    async with session_scope() as session:
        row = await SqlAgentRepository(session).finish_chat_stream(
            agent_id=identity.agent.id, message_id=message_id
        )
        if row is None:
            raise NotFound("消息不存在", code="chat.message_not_found")
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="chat.finish",
                subject_type="chat_message",
                subject_id=str(message_id),
                result="success",
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=row.to_payload(), evidence="chat_message 流式收尾")


@router.post("/chat/messages/{message_id}/recall")
async def recall_chat_message(message_id: int, identity: AgentIdentityDep):
    """撤回单聊消息：自己发的 / 自己名下 agent 发的，2 分钟内（`docs/chat-ui.md` §4.4）。

    两种凭证都能进：用户 JWT（`user_id` 有值）按「自己名下 agent」判归属，
    apikey（agent 自己）只能撤自己发的。正文保留，只打撤回标记。
    """
    async with session_scope() as session:
        if identity.user_id is not None:
            agents = await SqlIdentityRepository(session).list_agents_by_owner(identity.user_id)
            actor = RecallActor(
                user_id=identity.user_id,
                owned_agent_ids=frozenset(agent.id for agent in agents),
            )
        else:
            actor = RecallActor(agent_id=identity.agent.id)
        fact = await RecallDirectMessage(
            SqlAgentRepository(session), SqlSessionDigestRepository(session)
        ).execute(
            message_id=message_id, actor=actor
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_message.recalled_at 已置位")


@router.get("/chat/stream")
def stream_chat_messages(
    request: Request,
    identity: AgentIdentityDep,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    """SSE：把「新增 + 内容有变化」的消息推给前端；用户不在页面时消息仍在库里。"""
    agent_id = identity.agent.id

    async def generator():
        cursor = after_id or 0
        seen: dict[int, int] = {}
        idle = 0
        last_auth_check = now_utc()
        while True:
            # 客户端断开（含 dev reload 关连接）就收流，否则 uvicorn 优雅退出会一直等
            if await request.is_disconnected():
                break
            # 口令重置后旧连接不能继续推消息：固定间隔复查凭证水位，落后先收流再查询。
            if (now_utc() - last_auth_check).total_seconds() >= SSE_AUTH_RECHECK_SECONDS:
                last_auth_check = now_utc()
                problem = await identity_credentials_current(identity)
                if problem is not None:
                    payload = json.dumps({"reason": "token_version", "code": problem})
                    yield (
                        f"event: auth_revoked{_SSE_NL}"
                        f"data: {payload}{_SSE_NL}{_SSE_NL}"
                    )
                    return
            async with session_scope() as session:
                rows = await SqlAgentRepository(session).list_chat_messages(
                    agent_id=agent_id, after_id=cursor or None, limit=limit
                )
            changed = []
            for row in rows:
                payload = row.to_payload()
                seq = int((payload.get("meta") or {}).get("seq") or 0)
                if seen.get(row.id) != seq:
                    seen[row.id] = seq
                    cursor = max(cursor, row.id)
                    changed.append(payload)
            if changed:
                idle = 0
                payload = json_dumps(changed)
                yield f"event: messages{_SSE_NL}data: {payload}{_SSE_NL}{_SSE_NL}"
            else:
                idle += 1
                if idle % 15 == 0:
                    yield f": ping{_SSE_NL}{_SSE_NL}"
            await asyncio.sleep(1.0)

    return StreamingResponse(generator(), media_type="text/event-stream")


@router.post("/chat/messages/agent")
async def append_agent_message(body: AgentReplyBody, identity: AgentIdentityDep):
    """agent 侧回灌（listener / CLI 用）：可发 role=agent / system，**不能发 user**。

    `role=user` 会让前端把这句话渲染成用户自己发的消息（审计 item 92）：agent 只能
    代表自己说话，用户气泡只能由 `/chat/messages`（人的凭证）产生。
    """
    if body.role is ChatRole.USER:
        raise Forbidden(
            "agent 回灌不能用 role=user（用户消息只接受人的凭证）",
            code="chat.role_forbidden",
        )
    async with session_scope() as session:
        fact = await AppendAgentReply(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id,
            content=body.content,
            role=body.role,
            trace_id=body.trace_id,
            meta=body.meta,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="chat.reply",
                subject_type="chat_message",
                subject_id=str(fact["id"]),
                result="success",
                detail={"role": fact["role"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_message 已追加")


# ---------------------------------------------------------------- watchlist


@router.get("/watchlist")
async def list_watchlist(
    identity: AgentIdentityDep,
    source: Annotated[WatchSource | None, Query()] = None,
    include_expired: Annotated[bool, Query()] = False,
):
    """当前 agent 的自选；默认只返回未过期项（`include_expired=true` 含过期项，供回看）。"""
    async with session_scope() as session:
        items = await ListWatch(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id, source=source, include_expired=include_expired
        )
    return ok(fact={"items": items, "count": len(items)}, evidence="watch_item 表")


@router.get("/my/watchlist")
async def my_watchlist(
    user: UserDep,
    agent_id: Annotated[UUID | None, Query()] = None,
    source: Annotated[WatchSource | None, Query()] = None,
    include_expired: Annotated[bool, Query()] = False,
):
    """用户作用域：当前用户名下全部 agent 的自选，每条带 `agent_id`/`agent_name`。

    与 `GET /watchlist`（agent 身份，MCP `watchlist_get` 在用）并存：用户页面按用户看，
    agent 侧仍按单 agent 看。传 `agent_id` 只返回该 agent 的（不在用户名下 → 空列表）。
    默认只返回未过期项；`include_expired=true` 含过期项（页面「显示已过期」开关）。
    """
    async with session_scope() as session:
        agents = await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)
        items = await ListWatchForAgents(SqlAgentRepository(session)).execute(
            agents=[(agent.id, agent.name) for agent in agents if agent.deleted_at is None],
            agent_id=agent_id,
            source=source,
            include_expired=include_expired,
        )
        if agent_id is None and source in (None, WatchSource.USER):
            from app.agent.infrastructure.owner_watch_repository import OwnerWatchRepository
            items.extend(
                await OwnerWatchRepository(session, user.user.id, agents).personal_items(
                    include_expired=include_expired
                )
            )
    return ok(fact={"items": items, "count": len(items)}, evidence="watch_item 个人自选及名下 agent 自选")


@router.post("/watchlist")
async def add_watchlist(body: WatchBody, request: Request, identity: AgentIdentityDep):
    # 创建时快照行情：此时拿不到也能建 watch，只是三字段为 None
    quotes = MarketWatchQuoteAdapter(request.app.state.marketdata.quote_port)
    async with session_scope() as session:
        fact = await AddWatch(
            SqlAgentRepository(session), quotes, SqlEventStore(session)
        ).execute(
            agent_id=identity.agent.id,
            code=body.code,
            name=body.name,
            source=body.source,
            note=body.note,
            conditions=body.conditions,
            on_trigger=body.on_trigger,
            expires_at=body.expires_at,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="watch.add",
                subject_type="watch_item",
                subject_id=fact["code"],
                result="success",
                detail={
                    "source": fact["source"],
                    "conditions": fact["conditions"],
                    "on_trigger": fact["on_trigger"],
                    "expires_at": fact["expires_at"],
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="watch_item 表已插入")


@router.delete("/watchlist/{code}")
async def remove_watchlist(
    code: str,
    identity: AgentIdentityDep,
    source: Annotated[WatchSource | None, Query()] = None,
):
    async with session_scope() as session:
        fact = await RemoveWatch(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(
            agent_id=identity.agent.id, code=code, source=source
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="watch.remove",
                subject_type="watch_item",
                subject_id=fact["code"],
                result="success",
                detail={"removed": fact["removed"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="watch_item 已删除")


# ----------------------------------------------------------- memory files
#
# 本地文件为准、服务端存快照（`docs/agent-memory.md` §3）。listener 唤醒时 GET 清单
# 按 version 下发，轮末 POST 带 `base_version` 上传；对不上就 409，调用方把服务端
# 版本另存成 `*.server.md`，本地版本保留——两边都不自动覆盖。本地删掉/归档走的文件，
# 轮末 DELETE 把服务端快照行删掉，否则下次唤醒会补回来。


class MemoryFileBody(BaseModel):
    #: `AGENTS.md` / `SOUL.md` / `ROLE.md` / `MEMORY.md` 或 `memory/**/*.md`。
    path: str = Field(..., min_length=1, max_length=MAX_MEMORY_PATH_CHARS)
    content: str = Field(..., description="文件全文（UTF-8；单文件 ≤256KB、总量 ≤2MB）")
    #: 本地这份内容基于的服务端版本；0 = 本地新建/首次上传。
    base_version: int = Field(0, ge=0)


@router.get("/agents/{agent_id}/role-card")
async def get_agent_role_card(agent_id: UUID, identity: AgentIdentityDep):
    """读取 agent 当前角色卡（优先工作区 ROLE.md，其次角色 seed_files）与评估状态。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await GetAgentRoleCard(
            SqlAgentRepository(session), SqlRoleRepository(session)
        ).execute(agent_id=agent_id, role_name=identity.agent.role)
    return ok(fact=fact, evidence="agent_memory_file(ROLE.md) + strategy.role(seed_files)")


@router.get("/agents/{agent_id}/memory/files")
async def list_memory_files(agent_id: UUID, identity: AgentIdentityDep):
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await ListMemoryFiles(
            SqlAgentRepository(session),
            digests=SqlSessionDigestRepository(session),
            owner_user_id=identity.agent.owner_user_id,
        ).execute(agent_id)
    return ok(fact=fact, evidence="agent_memory_file（服务端快照；正文以本地文件为准）")


@router.get("/agents/{agent_id}/memory/search")
async def search_memory_files(
    agent_id: UUID,
    identity: AgentIdentityDep,
    q: Annotated[str, Query(min_length=1, max_length=200, description="关键词，子串匹配")],
    tags: Annotated[list[str] | None, Query(description="标签筛选，多个 AND")] = None,
    status: Annotated[
        str | None, Query(description="active / archived / outdated，缺省 active")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    source: Annotated[
        str, Query(description="topic（默认，不含会话摘要）/ session / all")
    ] = "topic",
    path_prefix: Annotated[
        str | None, Query(max_length=200, description="按路径前缀过滤，如 memory/session/")
    ] = None,
):
    """按关键词/标签/状态检索该 agent 自己的 `memory/**/*.md`（只读，不返回全文）。

    会话摘要（`memory/session/`）默认不参与普通主题检索；要查就显式 `source=session`。
    """
    _require_own_agent(identity, agent_id)
    if source not in {"topic", "session", "all"}:
        raise InvalidArgument("source 只能是 topic / session / all", code="memory.bad_source")
    async with session_scope() as session:
        fact = await SearchMemoryFiles(
            SqlAgentRepository(session),
            digests=SqlSessionDigestRepository(session),
            owner_user_id=identity.agent.owner_user_id,
        ).execute(
            agent_id,
            q=q,
            tags=tags or (),
            status=status,
            limit=limit,
            source=source,
            path_prefix=path_prefix,
        )
    return ok(
        fact=fact,
        evidence="agent_memory_file 服务端快照；只搜 memory/**/*.md（不含 MEMORY.md/AGENTS.md/SOUL.md/ROLE.md/*.server.md）",
    )


@router.get("/agents/{agent_id}/memory/graph/search")
async def search_memory_graph_files(
    agent_id: UUID,
    identity: AgentIdentityDep,
    q: Annotated[
        str, Query(min_length=1, max_length=500, description="关键词或本轮事件文本（长句自动切词）")
    ],
    max_hops: Annotated[int, Query(ge=0, le=2, description="沿互引边扩展几跳（0-2）")] = 1,
    limit: Annotated[int, Query(ge=1, le=50, description="最多返回几个主题")] = 10,
    status: Annotated[
        str | None, Query(description="active / archived / outdated / all，缺省 active")
    ] = "active",
):
    """沿该 agent 自己的记忆图谱检索：命中主题 + 0–2 跳互引邻居（只读，不返回全文）。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await SearchMemoryGraph(SqlAgentRepository(session)).execute(
            agent_id, q=q, max_hops=max_hops, limit=limit, status=status
        )
    return ok(
        fact=fact,
        evidence="agent_memory_file 记忆图谱（主题节点 + 互引边）；命中附邻域与正文片段，全文用 Read",
    )


@router.get("/agents/{agent_id}/session/search")
async def session_search(
    agent_id: UUID,
    identity: AgentIdentityDep,
    q: Annotated[str, Query(min_length=1, max_length=200, description="原话关键词，子串匹配")],
    scope: Annotated[str, Query(description="private（私聊主线）/ room（群聊房间）")] = "private",
    room_id: Annotated[int | None, Query(ge=1)] = None,
    since: Annotated[datetime | None, Query(description="起始时间（含）")] = None,
    until: Annotated[datetime | None, Query(description="结束时间（含）")] = None,
    role: Annotated[str | None, Query(description="user / agent")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: Annotated[int, Query(ge=0, le=2, description="每条命中带几条邻近上下文")] = 1,
):
    """在**你本来可见**的已保存对话里按原话检索（双方 user/agent 消息，片段不返回全文）。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await SearchConversations(SqlSessionDigestRepository(session)).execute(
            agent_id,
            owner_user_id=identity.agent.owner_user_id,
            q=q,
            scope=scope,
            room_id=room_id,
            since=since,
            until=until,
            role=role,
            limit=limit,
            offset=offset,
            context=context,
        )
    return ok(
        fact=fact,
        evidence="chat_message / chat_room_message（当前 agent 的可见会话线；已撤回标 recalled）",
    )


@router.get("/agents/{agent_id}/memory/digests")
async def list_session_digests(
    agent_id: UUID,
    identity: AgentIdentityDep,
    line: Annotated[str | None, Query(max_length=64, description="会话线，缺省全部")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """会话摘要水位与条目索引（正文按 `path` 用记忆文件接口另取；只读）。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await ListSessionDigests(SqlSessionDigestRepository(session)).execute(
            agent_id,
            line=line,
            limit=limit,
            owner_user_id=identity.agent.owner_user_id,
            enforce_room_access=True,
        )
    return ok(fact=fact, evidence="agent_session_digest / agent_session_digest_item")


@router.post("/agents/{agent_id}/memory/files")
async def write_memory_file(
    body: MemoryFileBody, agent_id: UUID, identity: AgentIdentityDep
):
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        try:
            fact = await WriteMemoryFile(SqlAgentRepository(session)).execute(
                agent_id=agent_id,
                path=body.path,
                content=body.content,
                base_version=body.base_version,
            )
        except Conflict as exc:
            current = exc.detail.get("current") or {}
            await audit_record(
                session,
                AuditRecord(
                    actor_type="agent",
                    actor_id=str(identity.agent.id),
                    action="memory.write",
                    subject_type="agent_memory_file",
                    subject_id=body.path,
                    result="rejected",
                    detail={
                        "path": body.path,
                        "base_version": body.base_version,
                        "current_version": current.get("version"),
                    },
                ),
            )
            await session.commit()
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="memory.write",
                subject_type="agent_memory_file",
                subject_id=body.path,
                result="success",
                detail={
                    "path": fact["path"],
                    "base_version": body.base_version,
                    "version": fact["version"],
                    "size": fact["size"],
                    "changed": fact["changed"],
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_memory_file 已快照（本地文件未受影响）")


@router.delete("/agents/{agent_id}/memory/files")
async def delete_memory_file(
    agent_id: UUID,
    identity: AgentIdentityDep,
    path: Annotated[str, Query(min_length=1, max_length=MAX_MEMORY_PATH_CHARS)],
):
    """删除一份服务端快照（幂等）。

    listener 轮末把「以前同步过、现在本地已删/已归档」的路径推过来；删了之后下次唤醒
    的 `sync_from_server` 不会再把原文补回本地。`deleted=false` 表示服务端本来就没有。
    """
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await DeleteMemoryFile(SqlAgentRepository(session)).execute(
            agent_id=agent_id, path=path
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="memory.delete",
                subject_type="agent_memory_file",
                subject_id=fact["path"],
                result="success",
                detail={"path": fact["path"], "deleted": fact["deleted"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_memory_file 快照已删除（本地文件未受影响）")


class DisciplineProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64)
    kind: Literal["review_suggestion", "check_habit"] = "review_suggestion"
    title: str = Field(..., min_length=1, max_length=2000)
    scenes: list[str] = Field(..., min_length=1, max_length=3)
    reason: str = Field("", max_length=2000)
    counterexample: str = Field("", max_length=2000)
    evidence: list[str] = Field(default_factory=list, max_length=20)
    check: str | None = None
    check_params: dict[str, int] = Field(default_factory=dict)
    source_ref: str = Field("", max_length=2000)
    supersedes: list[str] = Field(default_factory=list, max_length=20)
    expires_on: date | None = None
    invalid_when: str = Field("", max_length=2000)
    confidence: float | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    scope: dict[str, str] = Field(default_factory=dict)


class DisciplineFeedbackBody(BaseModel):
    """agent 观察到的事实/反例反馈：只追加过程证据，不能清除反例、修订或确认晋级。"""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["evidence", "counterexample"] = "evidence"
    summary: str = Field("", max_length=2000)
    counterexample: str = Field("", max_length=2000)
    run_id: str = Field("", max_length=200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)


class SceneMemoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene: Literal["screen", "buy", "review"]
    codes: list[str] = Field(default_factory=list, max_length=500)
    as_of: date | None = None


@router.get("/agents/{agent_id}/memory/disciplines")
async def list_disciplines(agent_id: UUID, identity: AgentIdentityDep):
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        fact = await ListDisciplines(SqlAgentRepository(session)).execute(agent_id)
    return ok(
        fact=fact,
        evidence="纪律/习惯记录来自 memory/disciplines/*.md 规范快照；effective 按 active/未过期/未被替代计算",
    )


@router.post("/agents/{agent_id}/memory/disciplines/proposals")
async def propose_discipline(
    body: DisciplineProposalBody, agent_id: UUID, identity: AgentIdentityDep
):
    """复盘产出的建议/习惯：只能写待验证提醒或检查习惯，不能建规则/有效约束。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await ProposeDiscipline(repo).execute(
            agent_id, body.model_dump(), source="review"
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="discipline.propose",
                subject_type="agent_discipline",
                subject_id=fact["id"],
                result="success",
                detail={
                    "kind": fact["kind"],
                    "title": fact["title"],
                    "scenes": fact["scenes"],
                    "version": fact["version"],
                    "check": fact["check"],
                    "source": fact["source"],
                },
            ),
        )
        await session.commit()
    return ok(
        fact=fact,
        evidence="已写入 memory/disciplines/ 待用户确认；复盘建议不会自动升级为交易禁令",
    )


@router.delete("/agents/{agent_id}/memory/disciplines/{item_id}")
async def withdraw_own_discipline(
    agent_id: UUID, item_id: str, identity: AgentIdentityDep
):
    """agent 可撤销自己提出的建议/习惯；不能撤销 owner 维护的记录。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        files = await repo.list_memory_files(agent_id)
        existing = {
            it.id: it
            for it in load_discipline_items(
                [{"path": f.path, "content": f.content} for f in files]
            )
        }.get(item_id)
        if existing is None:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        if existing.source not in {"review", "agent"} or existing.confirmed_by:
            raise Forbidden(
                "该记录由授权用户维护，agent 不能撤销", code="discipline.owner_only"
            )
        fact = await UpdateDiscipline(repo).execute(
            agent_id,
            item_id,
            {"status": "withdrawn"},
            actor=f"agent:{identity.agent.id}",
            agent_actor=True,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="discipline.withdraw",
                subject_type="agent_discipline",
                subject_id=item_id,
                result="success",
                detail={"version": fact["version"], "path": fact["path"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="已写入撤销 tombstone（更高版本）；旧笔记/旧摘要不能复活它")


@router.post("/agents/{agent_id}/memory/disciplines/{item_id}/feedback")
async def discipline_feedback(
    body: DisciplineFeedbackBody, agent_id: UUID, item_id: str, identity: AgentIdentityDep
):
    """记录一次实际运行/检查的结果或反例（过程证据）。

    agent 只能追加证据/反例：反例会让该条暂停生效，但不能自行清除反例、修订或确认晋级；
    不会把候选自动升级成硬规则，也不会生成交易禁令。"""
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await RecordDisciplineFeedback(repo).execute(
            agent_id,
            item_id,
            body.model_dump(),
            actor=f"agent:{identity.agent.id}",
            actor_type="agent",
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="discipline.feedback",
                subject_type="agent_discipline",
                subject_id=item_id,
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "outcome": fact["outcome"],
                    "version": fact["version"],
                    "run_id": body.run_id,
                    "effective_after": fact["effective_after"],
                    "evidence_refs_count": len(fact.get("evidence_refs") or []),
                    "counterexamples_count": len(fact.get("counterexamples") or []),
                },
            ),
        )
        await session.commit()
    return ok(
        fact=fact,
        evidence="反馈已写入修订记录并留审计；反例会让该条暂停生效，需授权用户确认/修订/撤销",
    )


@router.post("/agents/{agent_id}/memory/scene")
async def prepare_scene_memory(
    body: SceneMemoryBody, agent_id: UUID, identity: AgentIdentityDep
):
    """场景必取：直接返回有效核心提醒/习惯/约束，并对给定标的执行检查习惯。

    不注入全部历史；结果与原因落审计，供用户端/管理端查看最近复核结果。
    """
    _require_own_agent(identity, agent_id)
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await PrepareSceneMemory(
            repo, limit_up_history=SqlLimitUpHistoryMarket(session)
        ).execute(
            agent_id,
            scene=body.scene,
            codes=tuple(body.codes),
            as_of=body.as_of,
        )
        summary = [
            {
                "item_id": check["item_id"],
                "check": check["check"],
                "params": check["params"],
                "statuses": {
                    r["code"]: r.get("status") for r in check.get("results", [])
                },
                "results": [
                    {
                        "code": r.get("code"),
                        "status": r.get("status"),
                        "reason": r.get("reason"),
                        "gap": r.get("gap"),
                        "hit_dates": r.get("hit_dates") or [],
                    }
                    for r in check.get("results", [])
                ],
                "gap": check.get("gap"),
            }
            for check in fact.get("checks", [])
        ]
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="memory.scene_prepare",
                subject_type="agent_scene",
                subject_id=body.scene,
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "scene": body.scene,
                    "automatic": False,
                    "trigger": "manual",
                    "codes": list(body.codes),
                    "item_ids": [it["id"] for it in fact.get("items", [])],
                    "checks": summary,
                },
            ),
        )
        await session.commit()
    return ok(
        fact=fact,
        evidence="场景直取有效记录（不依赖向量/历史相似度）；检查习惯结果为提示，硬约束以交易规则闸门为准",
    )


# -------------------------------------------------------------- outputs
#
# agent 产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记，`docs/design/agent-capabilities.md`
# §3.7）。workdir 的 `outputs/<kind>/<date>-<slug>.md` 是草稿，这里是**索引 + 正文快照**。
# 两条通道共用同一批路由：apikey（agent 自己）与用户 JWT（owner）——可见性权限不同
# （agent 不能设 room，research 分享需 owner 确认），由 `WriteOutput` 的 `actor` 判定。


class OutputWriteBody(BaseModel):
    #: `diary | plan_review | daily_review | research | note`（domain 层校验）。
    kind: Literal["diary", "plan_review", "daily_review", "research", "note"]
    title: str = Field(..., min_length=1, max_length=MAX_OUTPUT_TITLE_CHARS)
    #: 正文（UTF-8）。≤256KB 存库；更大的落 `data/outputs/<agent_id>/<id>/content.md`。
    content: str = Field(..., description="产出全文（markdown，服务端按 UTF-8 计字节）")
    #: workdir 相对路径 `outputs/<kind>/<date>-<slug>.md`；给了就按它推 slug。
    path: str | None = Field(None, description="workdir 相对路径，形如 outputs/diary/2026-11-26-盘后复盘.md")
    #: 服务端索引键；path 与 slug 至少给一个。
    slug: str | None = Field(None, description="URL 索引键；不能是纯数字")
    #: `private | owner | room`；缺省新建 private、更新沿用现有。room 只有 owner 能设。
    visibility: Literal["private", "owner", "room"] | None = None
    room_id: int | None = Field(None, description="visibility=room 时的房间 id")
    #: 内容对应的市场时点；缺省为写入时刻（服务端时间）。
    as_of: AwareDateTime | None = None
    trace_id: str | None = None
    #: owner 把 research 设为 owner/room 时必须显式确认（第三方版权）。
    confirm_share: bool = False


def _output_actor(scope: AgentScope) -> tuple[str, str]:
    """审计用 `(actor_type, actor_id)`：agent 通道记 agent id，JWT 通道记用户 id。"""
    if scope.actor == "owner":
        return "owner", str(scope.user_id or "")
    return "agent", str(scope.agent_id)


@router.get("/agents/{agent_id}/outputs")
async def list_agent_outputs(
    scope: AgentScopeDep,
    kind: Annotated[str | None, Query(description="按产出类型过滤")] = None,
    since: Annotated[AwareDateTime | None, Query(description="只要 as_of >= since 的")] = None,
    q: Annotated[str | None, Query(description="标题/正文关键词")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_OUTPUT_LIMIT)] = DEFAULT_OUTPUT_LIMIT,
):
    """产出列表（不含正文，带 160 字摘要）。"""
    if kind is not None and kind not in OUTPUT_KINDS:
        raise InvalidArgument(
            f"kind 只能是 {'/'.join(OUTPUT_KINDS)}", code="output.invalid_kind"
        )
    async with session_scope() as session:
        fact = await ListOutputs(SqlAgentRepository(session)).execute(
            agent_id=scope.agent_id, kind=kind, since=since, q=q, limit=limit
        )
    return ok(
        fact=fact,
        gap="q 只搜标题与行内正文；>256KB 的产出只按标题命中" if q else None,
        evidence="agent_output 表（按 as_of 倒序；软删除的不返回）",
    )


@router.get("/agents/{agent_id}/outputs/{slug}")
async def read_agent_output(scope: AgentScopeDep, slug: str):
    """产出详情（带正文）。`slug` 是纯数字时按 `id` 取（MCP `output_read(id|slug)`）。"""
    async with session_scope() as session:
        fact = await ReadOutput(
            SqlAgentRepository(session), OutputFileStore()
        ).execute(agent_id=scope.agent_id, ref=slug)
    return ok(fact=fact, evidence="agent_output 表 + 盘上大正文（>256KB）")


@router.post("/agents/{agent_id}/outputs")
async def write_agent_output(
    request: Request, scope: AgentScopeDep, body: OutputWriteBody
):
    """写入产出（按 `(agent_id, slug)` upsert）。agent 通道也走这里。"""
    if body.visibility is not None and body.visibility not in OUTPUT_VISIBILITIES:
        raise InvalidArgument(
            f"visibility 只能是 {'/'.join(OUTPUT_VISIBILITIES)}",
            code="output.invalid_visibility",
        )
    actor_type, actor_id = _output_actor(scope)
    async with session_scope() as session:
        run_id: int | None = None
        session_id = request.headers.get(SESSION_HEADER, "").strip()
        if session_id:
            # 只认服务端会话头解析出的、属于本 agent 且仍在运行的 run；客户端不能自报 run_id。
            run = await SqlEventStore(session).get_run_by_session(session_id)
            if (
                run is not None
                and run.agent_id == scope.agent_id
                and run.state == "running"
            ):
                run_id = run.id
        try:
            fact = await WriteOutput(
                SqlAgentRepository(session), OutputFileStore()
            ).execute(
                agent_id=scope.agent_id,
                actor=scope.actor,
                kind=body.kind,
                title=body.title,
                content=body.content,
                path=body.path,
                slug=body.slug,
                visibility=body.visibility,
                room_id=body.room_id,
                as_of=body.as_of,
                trace_id=body.trace_id or get_trace_id(),
                confirm_share=body.confirm_share,
                run_id=run_id,
            )
        except DomainError as exc:
            # 拒单也是事实：可见性越权 / research 未确认，留痕给 owner 查。
            await audit_record(
                session,
                AuditRecord(
                    actor_type=actor_type,
                    actor_id=actor_id,
                    action="output.write",
                    subject_type="agent_output",
                    subject_id=body.slug or body.path or "",
                    result="rejected",
                    detail={
                        "code": exc.code,
                        "kind": body.kind,
                        "slug": body.slug or body.path or "",
                        "visibility": body.visibility,
                    },
                ),
            )
            await session.commit()
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type=actor_type,
                actor_id=actor_id,
                action="output.write",
                subject_type="agent_output",
                subject_id=fact["slug"],
                result="success",
                trace_id=str(fact["trace_id"] or ""),
                detail={
                    "id": fact["id"],
                    "kind": fact["kind"],
                    "slug": fact["slug"],
                    "version": fact["version"],
                    "visibility": fact["visibility"],
                    "size_bytes": fact["size_bytes"],
                    "changed": fact["changed"],
                    "source_path": fact["source_path"],
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_output 已快照（workdir 文件未受影响）")


@router.delete("/agents/{agent_id}/outputs/{slug}")
async def delete_agent_output(scope: AgentScopeDep, slug: str):
    """软删除（盘上正文留档，可从备份恢复）；幂等——已删过返回 404。"""
    actor_type, actor_id = _output_actor(scope)
    async with session_scope() as session:
        try:
            fact = await DeleteOutput(SqlAgentRepository(session)).execute(
                agent_id=scope.agent_id, slug=slug
            )
        except DomainError as exc:
            await audit_record(
                session,
                AuditRecord(
                    actor_type=actor_type,
                    actor_id=actor_id,
                    action="output.delete",
                    subject_type="agent_output",
                    subject_id=slug,
                    result="rejected",
                    detail={"code": exc.code},
                ),
            )
            await session.commit()
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type=actor_type,
                actor_id=actor_id,
                action="output.delete",
                subject_type="agent_output",
                subject_id=fact["slug"],
                result="success",
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_output 已软删除（deleted_at 置位）")


# ---------------------------------------------------------------- turns
#
# 一次唤醒 = 一个 batch（`turn-{client_message_id}`）。
# listener 把 CLI 输出映射成 delta/progress/done/error/reset 写库；
# 前端 GET SSE 按 sequence 回放 + live tail，服务端不再拼消息。


class TurnEventBody(BaseModel):
    # 白名单（表是 TEXT 无 CHECK，这里只挡乱码 kind）。`text/thinking/tool_call/tool_result/usage`
    # 是 ACP 传输新增的；`block` 是 CLI 传输的结构化卡片（trade/quote/thinking），别漏。
    kind: Literal[
        "delta",
        "text",
        "thinking",
        "tool_call",
        "tool_result",
        "usage",
        "block",
        "progress",
        "done",
        "error",
        "reset",
    ]
    payload: dict = Field(default_factory=dict)
    source_event_id: str = Field(min_length=1, max_length=200)


class TurnEventsBody(BaseModel):
    events: list[TurnEventBody] = Field(min_length=1, max_length=200)


class MessageBody(BaseModel):
    content: str = Field("")  # 只发附件时可为空（服务端落 `[附件]`）
    client_message_id: str | None = Field(None, min_length=1, max_length=200)
    queue_mode: Literal["one-by-one", "merged"] | None = None
    trace_id: str | None = None
    attachments: list[ChatAttachmentBody] = Field(default_factory=list)


class CliSessionBody(BaseModel):
    cli: str = Field(min_length=1, max_length=50)
    session_id: str = Field("", max_length=200)
    #: 产生这条记录的那一轮（`/resume` 历史摘要用；老 listener 不传）
    batch_id: str = Field("", max_length=200)
    #: CAS 期望的旧记录；只有 ACP 轮换写回会传。老 listener 不传 = 保持原有无条件写。
    expected: str | None = Field(None, max_length=200)


class SessionRotateBody(BaseModel):
    #: 为什么换：会截到 24 字符写进记录、在 progress/日志里给人看
    reason: str = Field("", max_length=200)
    #: 幂等键：同一请求重复投递不重复登记；缺省时按「每次都是新请求」处理
    request_id: str = Field("", max_length=64)


class SessionPolicyBody(BaseModel):
    mode: str = Field("continuous", max_length=16)
    idle_minutes: int = Field(0, ge=0, le=7 * 24 * 60)
    rotate_tokens: int = Field(0, ge=0, le=1_000_000_000)
    handoff_turns: int = Field(0, ge=0, le=50)


class SessionSwitchBody(BaseModel):
    reason: str = Field("", max_length=200)
    mode: str = Field("", max_length=16)
    transport: str = Field("", max_length=16)
    session_id: str = Field("", max_length=200)
    line: str = Field("", max_length=32)


class SessionRotateConsumeBody(BaseModel):
    request_id: str = Field("", max_length=64)
    requested_at: float = Field(0.0, ge=0)
    line: str = Field("", max_length=32)


class ChatCommandBody(BaseModel):
    text: str = Field(min_length=1, max_length=200)


class AcpReuseBody(BaseModel):
    enabled: bool


class ModelSelectionBody(BaseModel):
    value: str = Field(min_length=1, max_length=512)


class ModelOptionsReportBody(BaseModel):
    config_options: list[dict] = Field(default_factory=list, max_length=32)
    observed: bool = True
    transport: str = Field("", max_length=16)
    cli: str = Field("", max_length=32)
    at: float | None = Field(None, ge=0)
    source: Literal["turn_session", "preflight_session_options"] = "turn_session"


@router.get("/cli-session")
async def get_cli_session(
    identity: AgentIdentityDep,
    cli: Annotated[str, Query(min_length=1, max_length=50)],
):
    """listener 每轮开跑前问一次：有没有可续用的 CLI 会话（省一次上下文重灌）。"""
    async with session_scope() as session:
        fact = await GetCliSession(SqlConversationRepository(session)).execute(
            agent_id=identity.agent.id, cli=cli
        )
    return ok(fact=fact, evidence="agent_conversation.cli_sessions")


@router.put("/cli-session")
async def set_cli_session(body: CliSessionBody, identity: AgentIdentityDep):
    """listener 收尾时写回 CLI 会话号；空串 = 清掉（续用失败降级）。"""
    async with session_scope() as session:
        fact = await SetCliSession(SqlConversationRepository(session)).execute(
            agent_id=identity.agent.id,
            cli=body.cli,
            session_id=body.session_id,
            batch_id=body.batch_id,
            expected=body.expected,
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.cli_sessions 已更新")


def _agent_cli(identity: AgentIdentity) -> str | None:
    """当前 agent 绑定的执行端；未绑定 = 不知道要清理/列出哪个 cli。"""
    engine = identity.agent.engine
    return engine.value if engine is not None else None


@router.get("/chat/acp-sessions")
async def list_acp_sessions(identity: AgentIdentityDep):
    """`/resume` 的列表数据：最近若干 ACP 会话（时间 / 轮数 / 吞吐 / 首条摘要）。"""
    async with session_scope() as session:
        fact = await ListAcpSessions(
            SqlConversationRepository(session), SqlAgentRepository(session)
        ).execute(agent_id=identity.agent.id, cli=_agent_cli(identity))
    return ok(fact=fact, evidence="agent_conversation.cli_sessions")


@router.get("/chat/acp-reuse")
async def get_acp_reuse(identity: AgentIdentityDep):
    """详情页开关：服务端配置值（`ARENA_ACP_REUSE` 是 listener 本机覆盖）。"""
    async with session_scope() as session:
        fact = await GetAcpReuse(SqlConversationRepository(session)).execute(
            agent_id=identity.agent.id, cli=_agent_cli(identity)
        )
    return ok(fact=fact, evidence="agent_conversation.acp_reuse_enabled")


@router.put("/chat/acp-reuse")
async def set_acp_reuse(body: AcpReuseBody, identity: OwnerIdentityDep):
    """关掉只改下一轮行为，**不清**已存会话；重开还能接上。

    只认人的凭证（用户 JWT / dev 兜底，item 92）：agent apikey 能改这个开关等于
    替 owner 做会话级决策，审计却记 `actor_type=owner`。读接口 `GET /chat/acp-reuse`
    仍是 agent 通道（listener 也要读）。
    """
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await SetAcpReuse(SqlConversationRepository(session)).execute(
            agent_id=agent_id, enabled=body.enabled
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.acp_reuse",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"enabled": body.enabled},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.acp_reuse_enabled 已更新")


@router.get("/agent/session-policy")
async def get_session_policy(identity: AgentIdentityDep):
    """有效会话策略 + 最近一次换会话原因（用户端与 listener 共读）。

    能力区带最近一轮上报的 `native_memory` / 会话恢复观察；没有事实时仍是 unknown。
    """
    async with session_scope() as session:
        repo = SqlConversationRepository(session)
        observation = await repo.latest_prompt_observation(agent_id=identity.agent.id)
        observed = (
            {
                "transport": observation["transport"],
                "resume_supported": observation["resume_supported"],
                "resume_method": observation["resume_method"],
                "native_memory": observation["native_memory"],
            }
            if observation is not None
            else None
        )
        fact = await GetSessionPolicy(repo).execute(
            agent_id=identity.agent.id,
            cli=_agent_cli(identity) or (observation or {}).get("cli") or None,
            observed=observed,
        )
    return ok(fact=fact, evidence="agent_conversation.session_policy/session_last_switch")


@router.put("/agent/session-policy")
async def set_session_policy(body: SessionPolicyBody, identity: OwnerIdentityDep):
    """改会话重建策略：只影响下一轮，不打断当前轮，不清已存会话。

    只认人的凭证（与 `/chat/acp-reuse` 同一口径）：agent apikey 不能替 owner
    决定「何时丢上下文」，否则审计会记成 owner 的操作。
    """
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await SetSessionPolicy(SqlConversationRepository(session)).execute(
            agent_id=agent_id, payload=body.model_dump()
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.session_policy",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail=fact["policy"],
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.session_policy 已更新")


@router.get("/agent/model-selection")
async def get_model_selection(identity: AgentIdentityDep):
    """当前模型选择 + 最近一次监听器观测到的广告目录（未知/不支持如实标）。"""
    async with session_scope() as session:
        fact = await GetModelSelection(SqlModelSelectionRepository(session)).execute(
            agent_id=identity.agent.id
        )
    return ok(fact=fact, evidence="agent_model_selection")


@router.put("/agent/model-selection")
async def set_model_selection(body: ModelSelectionBody, identity: OwnerIdentityDep):
    """切换自定义模型：只认 owner 凭证，只影响后续轮次，不动会话映射/不重建。"""
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await SetModelSelection(SqlModelSelectionRepository(session)).execute(
            agent_id=agent_id, value=body.value
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.model_selection",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "selected_value": fact.get("selected_value"),
                    "status": fact.get("status"),
                    "observed_transport": fact.get("observed_transport"),
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_model_selection.selected_value 已更新")


@router.delete("/agent/model-selection")
async def clear_model_selection(identity: OwnerIdentityDep):
    """清除 owner 的显式模型覆盖，恢复跟随本地默认（幂等）；只认 owner 凭证。"""
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await ClearModelSelection(SqlModelSelectionRepository(session)).execute(
            agent_id=agent_id
        )
        observed = fact.get("observed_current")
        observed_value = observed.get("value") if isinstance(observed, dict) else None
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.model_selection.clear",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "cleared": bool(fact.get("cleared")),
                    "mode": fact.get("mode"),
                    "observed_current_value": observed_value,
                    "observed_transport": fact.get("observed_transport"),
                },
            ),
        )
        await session.commit()
    return ok(
        fact=fact,
        evidence="agent_model_selection.selected_value 已清除（跟随本地默认）",
    )


@router.post("/agent/model-selection/observed")
async def report_model_options(body: ModelOptionsReportBody, identity: AgentIdentityDep):
    """listener 握手后上报执行端广告的 configOptions；不覆盖用户选择，旧观测不覆盖新。"""
    async with session_scope() as session:
        fact = await ReportModelOptions(SqlModelSelectionRepository(session)).execute(
            agent_id=identity.agent.id,
            config_options=body.config_options,
            observed=body.observed,
            transport=body.transport,
            cli=body.cli,
            at=body.at,
            source=body.source,
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_model_selection 观测列已更新")


@router.post("/agent/model-selection/refresh")
async def request_model_selection_refresh(identity: OwnerIdentityDep):
    """owner 请求执行端预检模型目录（item 551）：只登记请求，listener 下一拍心跳领取。

    只认 owner 凭证：刷新会触发 listener 起 adapter 预检，不能由 agent apikey 自触发。
    能力门控（listener 未上报 `model_catalog_preflight` 或执行端不支持预检 → 409）
    + 60s 冷却（429 + Retry-After），不伪造刷新。
    """
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await RequestModelRefresh(SqlModelSelectionRepository(session)).execute(
            agent_id=agent_id, cli=_agent_cli(identity)
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(agent_id),
                action="chat.model_selection.refresh",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "cli": _agent_cli(identity) or "",
                    "refresh_requested_at": fact.get("refresh_requested_at"),
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_model_selection.refresh_requested_at 已登记")


@router.post("/agent/session/switch")
async def report_session_switch(body: SessionSwitchBody, identity: AgentIdentityDep):
    """listener 每次真正换会话后上报短原因（不含私聊正文），供用户端/Admin 解释。"""
    async with session_scope() as session:
        info = await ReportSessionSwitch(
            SqlConversationRepository(session)
        ).execute(
            agent_id=identity.agent.id,
            reason=body.reason,
            mode=body.mode,
            transport=body.transport,
            session_id=body.session_id,
            line=body.line,
        )
        await session.commit()
    return ok(fact=info, evidence="agent_conversation.session_last_switch 已更新")


@router.post("/agent/session/rotate/consume")
async def consume_session_rotate(
    body: SessionRotateConsumeBody, identity: AgentIdentityDep
):
    """listener 换会话成功后消费轮换标记（CAS）；重复调用返回 consumed=false。"""
    async with session_scope() as session:
        fact = await ConsumeSessionRotate(
            SqlConversationRepository(session)
        ).execute(
            agent_id=identity.agent.id,
            cli=_agent_cli(identity),
            request_id=body.request_id,
            requested_at=body.requested_at,
            line=body.line,
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.cli_sessions.rt/ra/rr/rq")


async def _session_line_from_request(session, request: Request, identity: AgentIdentity) -> str:
    """从 `X-Arena-Session` 解析当前唤醒所在会话线（群聊轮= `room:<id>`，其余默认线）。

    只信服务端自己签发的 run：run 不存在或不属于当前 agent 时回默认线，不按请求体里的
    `room_id`/`line` 猜测（agent 不能替另一个房间请求轮换）。

    会话线取 `RunRecord.room_id`（认领唤醒时从事件载荷落到 run_record 的领域字段）：
    领域对象 `RunRecord` 不携带 `prompt_claim`（那是数据库列，且只在快照模式下写入），
    读不存在的属性会让整条轮换请求 500。头两侧空白按无头处理。
    """
    from app.agent.listener.acp.session_reuse import line_key

    sid = (request.headers.get(SESSION_HEADER) or "").strip()
    if not sid:
        return ""
    run = await SqlEventStore(session).get_run_by_session(sid)
    if run is None or getattr(run, "agent_id", None) != identity.agent.id:
        return ""
    room_id = getattr(run, "room_id", None)
    if isinstance(room_id, bool) or not isinstance(room_id, int) or room_id <= 0:
        return ""
    return line_key(room_id)


@router.post("/agent/session/rotate")
async def request_session_rotate(
    body: SessionRotateBody, request: Request, identity: AgentIdentityDep
):
    """agent 请求在**下一个轮次边界**换新 ACP 会话（MCP `session_rotate` 的落点）。

    轮换意图写当前会话线的独立短键 `rt:<cli>` / `rt:<cli>:room:<id>`（记录可放时
    兼容镜像 `ra`/`rr`/`rq`）：不清理会话、不投事件、不打断当前轮；真正执行在
    listener 每轮 `active.run()` 之前的复用闸。组内轮次按 `X-Arena-Session`
    定位 `acp:<cli>:room:<id>`，不会误轮换私聊会话；非 ACP 传输返回 `applied=false` + 原因。
    """
    agent_id = identity.agent.id
    async with session_scope() as session:
        line = await _session_line_from_request(session, request, identity)
        fact = await RequestSessionRotate(
            SqlConversationRepository(session)
        ).execute(
            agent_id=agent_id,
            cli=_agent_cli(identity),
            reason=body.reason,
            request_id=body.request_id,
            line=line,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="chat.session_rotate",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success" if fact.get("applied") else "rejected",
                detail={
                    "reason": body.reason[:200],
                    "applied": bool(fact.get("applied")),
                    "note": fact.get("reason") or fact.get("rotate_reason") or "",
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.cli_sessions.rt/ra/rr")


@router.post("/chat/commands")
async def run_chat_command(body: ChatCommandBody, identity: OwnerIdentityDep):
    """chat 原生指令（`/new`、`/resume`）。

    指令在这里解析成会话操作，**绝不落成 chat_message 也不透传给 CLI**：
    claude 与 codex 的斜杠命令集不同，透传会让同一个入口行为不一致。

    只认人的凭证（item 92）：这是用户在会话面板里的操作，agent apikey 不能替 owner
    清/切会话（审计记 `actor_type=owner`，凭证类型必须对得上）。
    """
    command = parse_chat_command(body.text)
    if command.kind == "unknown":
        raise InvalidArgument(
            command.reason or "不支持的指令", code="chat.unknown_command"
        )
    agent_id = identity.agent.id
    cli = _agent_cli(identity)
    async with session_scope() as session:
        conversations = SqlConversationRepository(session)
        action = ""
        if command.kind == "new":
            fact = await ResetAcpSession(conversations).execute(
                agent_id=agent_id, cli=cli
            )
            action = "chat.command.new"
        elif command.arg:
            fact = await ResumeAcpSession(conversations).execute(
                agent_id=agent_id, cli=cli, target=command.arg
            )
            action = "chat.command.resume"
        else:
            fact = await ListAcpSessions(
                conversations, SqlAgentRepository(session)
            ).execute(agent_id=agent_id, cli=cli)
        if action and fact.get("applied"):
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(agent_id),
                    action=action,
                    subject_type="agent",
                    subject_id=str(agent_id),
                    result="success",
                    detail={
                        "command": command.name,
                        "arg": command.arg,
                        "session_id": fact.get("session_id", ""),
                    },
                ),
            )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation.cli_sessions")


@router.post("/messages")
async def post_message(body: MessageBody, identity: OwnerIdentityDep):
    """用户发消息（持久队列 + 幂等）：同一 `client_message_id` 重试不重复入队/投递。

    只认人的凭证（用户 JWT / dev 兜底）；agent apikey 一律 403（item 91，同
    `/chat/messages`）。空闲时同步派发；agent 有运行中唤醒/轮次或未终结队列项时
    消息落 `chat_queue_item(status=queued)`，等当前轮结束后再派发。
    """
    agent_id = identity.agent.id
    fact = await _send_directive_queued(
        agent_id=agent_id,
        content=body.content,
        trace_id=body.trace_id,
        client_message_id=body.client_message_id,
        attachments=[item.model_dump() for item in body.attachments],
        queue_mode=body.queue_mode,
        audit_always=False,
    )
    status = (fact.get("queue") or {}).get("status")
    if status == "sent":
        evidence = "chat_message 已落库 + human.directive 已投递"
    elif fact.get("deduped"):
        evidence = "幂等命中：chat_message/chat_queue_item 已存在（不重复投递）"
    else:
        evidence = "chat_message 已落库 + 进入持久队列（等当前轮完成）"
    return ok(fact=fact, evidence=evidence)


@router.post("/turns/{batch_id}/events")
async def append_turn_events(batch_id: str, body: TurnEventsBody, identity: AgentIdentityDep):
    """listener 写事件：`source_event_id` 幂等；`done` 触发服务端物化 agent 气泡。"""
    async with session_scope() as session:
        agent_id = identity.agent.id
        # 一份事件列表用两次：入库（会补 fallback 帧）与出网审计（只看原始帧）。
        turn_events = [(e.kind, e.payload, e.source_event_id) for e in body.events]
        egress_calls = web_egress_calls(turn_events)
        fact = await AppendTurnEvents(
            SqlConversationRepository(session),
            SqlAgentRepository(session),
            SqlRoomRepository(session),
            PublishEvent(
                SqlEventStore(session),
                delivery_scope=SqlDeliveryScope(session),
            ),
            SqlAgentDirectory(session),
        ).execute(
            agent_id=agent_id,
            batch_id=batch_id,
            events=turn_events,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="turn.events",
                subject_type="agent_conversation",
                subject_id=str(fact["conversation_id"]),
                result="success",
                detail={
                    "batch_id": batch_id,
                    "kinds": [e.kind for e in body.events],
                    "stored": fact["count"],
                },
            ),
        )
        # 口头承诺最小兜底（item 622）：助手回复里承诺了未来动作、本轮却没调登记
        # 工具（commitment_add / wake_schedule / agenda_add）时，只落一条审计 + 告警
        # 日志让 owner/Admin 可见；不拦消息、不改业务结果、不做 LLM 解析。
        reply = fact.get("message")
        reply_text = (
            str(reply.get("content") or "") if isinstance(reply, dict) else ""
        )
        # 「本轮」= 该 batch 已落库的全部事件（含先前 POST 的工具调用；reset 之后口径
        # 由 AppendTurnEvents 统一算好），不能只看本次请求的 turn_events。
        tool_names = [str(name) for name in (fact.get("tool_names") or [])]
        # 平台侧话语→动作台账：不等 agent 自觉登记，先抽出来；下一轮自动置顶，
        # wake_done 收尾阻塞直到登记或明确 dismissed。
        if reply_text.strip():
            reply_message_id = (
                reply.get("id") if isinstance(reply, dict) else None
            )
            try:
                await record_reply_actions(
                    session,
                    agent_id=agent_id,
                    message_id=int(reply_message_id)
                    if reply_message_id is not None
                    else None,
                    text=reply_text,
                    tool_names=tool_names,
                    meta={"batch_id": batch_id, "conversation_id": fact.get("conversation_id")},
                )
            except Exception:
                logger.warning(
                    "书面动作抽取失败：agent=%s batch=%s", agent_id, batch_id, exc_info=True
                )
        signal = verbal_commitment_signal(
            reply_text=reply_text,
            tool_names=tool_names,
        )
        if signal is not None:
            logger.warning(
                "口头承诺未登记：agent=%s batch=%s sentence=%s",
                agent_id,
                batch_id,
                signal["sentence"],
            )
            await audit_record(
                session,
                AuditRecord(
                    actor_type="agent",
                    actor_id=str(agent_id),
                    action="commitment.verbal_unregistered",
                    subject_type="agent_conversation",
                    subject_id=str(fact["conversation_id"]),
                    trace_id=get_trace_id(),
                    result="success",
                    detail={
                        "batch_id": batch_id,
                        "message_id": (
                            reply.get("id") if isinstance(reply, dict) else None
                        ),
                        "sentence": signal["sentence"],
                        "note": signal["note"],
                    },
                ),
            )
        # 同轮重复工具调用审计：同一 batch 内同名工具调用 > 1 次记一条，供排查
        # 「agent 在一轮里反复查同一个工具」（如 agenda_list 调 4 次）的上下文浪费。
        if tool_names:
            from collections import Counter

            tool_call_counts = Counter(tool_names)
            repeated_tools = {
                name: count for name, count in tool_call_counts.items() if count > 1
            }
            if repeated_tools:
                logger.info(
                    "同轮同名工具多次调用：agent=%s batch=%s counts=%s",
                    agent_id,
                    batch_id,
                    repeated_tools,
                )
                await audit_record(
                    session,
                    AuditRecord(
                        actor_type="agent",
                        actor_id=str(agent_id),
                        action="turn.repeated_tools",
                        subject_type="agent_conversation",
                        subject_id=str(fact["conversation_id"]),
                        trace_id=get_trace_id(),
                        result="success",
                        detail={
                            "batch_id": batch_id,
                            "repeated": repeated_tools,
                            "total_calls": len(tool_names),
                        },
                    ),
                )
        # S3：出网 = 安全事件，纯读也记（「纯读不记审计」的唯一例外）。逐次调用落一条，
        # 与 turn.events 分开，便于按 action 过滤出「所有出网记录」。
        for call in egress_calls:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="agent",
                    actor_id=str(agent_id),
                    action=call["action"],
                    subject_type="agent_conversation",
                    subject_id=str(fact["conversation_id"]),
                    trace_id=get_trace_id(),
                    result=call["result"],
                    detail={
                        "tool": call["tool"],
                        "target": call["target"],
                        "call_id": call["call_id"],
                        "batch_id": batch_id,
                        "source_event_id": call["source_event_id"],
                        "status": call["status"],
                        "note": WEB_EGRESS_NOTE,
                    },
                ),
            )
        await session.commit()
    return ok(fact=fact, evidence="agent_conversation_events 已追加")


@router.post("/turns/{batch_id}/cancel")
async def cancel_turn(batch_id: str, identity: OwnerIdentityDep):
    """用户中断当前轮：写 `cancel` 事件，listener 轮询到后杀 CLI 并落 error 终态。

    只认人的凭证（item 92）：「中断」是用户的动作，agent 不该能中断自己的轮次来
    逃避审计；listener 用同一路径的 `GET` 轮询，不受影响。
    """
    async with session_scope() as session:
        agent_id = identity.agent.id
        fact = await RequestTurnCancel(SqlConversationRepository(session)).execute(
            agent_id=agent_id, batch_id=batch_id
        )
        if fact["cancelled"]:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(agent_id),
                    action="turn.cancel",
                    subject_type="agent_conversation",
                    subject_id=batch_id,
                    result="success",
                    detail={"batch_id": batch_id},
                ),
            )
        await session.commit()
    evidence = {
        "requested": "agent_conversation_events 已写入 cancel",
        "already_requested": "cancel 事件已存在（source_event_id 幂等）",
        "finished": "batch 已有终态事件，未写 cancel",
        "expired": "batch 已过期（库里无归属凭据），幂等忽略，未写事件",
    }.get(str(fact.get("reason")), "agent_conversation_events")
    return ok(fact=fact, evidence=evidence)


@router.get("/turns/{batch_id}/cancel")
async def get_turn_cancel(batch_id: str, identity: AgentIdentityDep):
    """listener 轮询：本轮是否被要求中断（只读，不产生事件）。"""
    async with session_scope() as session:
        fact = await GetTurnCancel(SqlConversationRepository(session)).execute(
            agent_id=identity.agent.id, batch_id=batch_id
        )
    return ok(fact=fact, evidence="agent_conversation_events")


@router.get("/turns/{batch_id}/events")
async def stream_turn_events(
    batch_id: str,
    identity: AgentIdentityDep,
    request: Request,
    after_sequence: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
):
    """SSE：先按 sequence 回放（支持 `Last-Event-ID` 续传），再 live tail；done/error 后关流。"""
    agent_id = identity.agent.id
    last_event_id = request.headers.get("last-event-id")
    cursor = after_sequence
    if cursor is None and last_event_id:
        try:
            cursor = int(last_event_id)
        except ValueError:
            cursor = None

    async def generator():
        nonlocal cursor
        idle = 0
        last_auth_check = now_utc()
        while True:
            if await request.is_disconnected():
                return
            # 同 chat stream：凭证水位落后就立即收流，不再回放/推送新事件。
            if (now_utc() - last_auth_check).total_seconds() >= SSE_AUTH_RECHECK_SECONDS:
                last_auth_check = now_utc()
                problem = await identity_credentials_current(identity)
                if problem is not None:
                    payload = json.dumps({"reason": "token_version", "code": problem})
                    yield (
                        f"event: auth_revoked{_SSE_NL}"
                        f"data: {payload}{_SSE_NL}{_SSE_NL}"
                    )
                    return
            async with session_scope() as session:
                result = await ListTurnEvents(SqlConversationRepository(session)).execute(
                    agent_id=agent_id,
                    batch_id=batch_id,
                    after_sequence=cursor,
                    limit=limit,
                )
                finished = result["finished"]
            emitted = False
            for item in result["items"]:
                cursor = item["sequence"]
                emitted = True
                data = json_dumps(item)
                yield (
                    f"id: {item['sequence']}{_SSE_NL}"
                    f"event: {item['kind']}{_SSE_NL}"
                    f"data: {data}{_SSE_NL}{_SSE_NL}"
                )
                if item["kind"] in ("done", "error"):
                    yield f"event: end{_SSE_NL}data: {{}}{_SSE_NL}{_SSE_NL}"
                    return
            if emitted:
                idle = 0
            else:
                # 断线重连且已收过 done：没有新事件也不会再有了，直接收尾
                if finished and cursor is not None:
                    yield f"event: end{_SSE_NL}data: {{}}{_SSE_NL}{_SSE_NL}"
                    return
                idle += 1
                if idle % 15 == 0:
                    yield f": ping{_SSE_NL}{_SSE_NL}"
            await asyncio.sleep(0.5)

    return StreamingResponse(generator(), media_type="text/event-stream")


class OwnerWatchPatch(BaseModel):
    note: str | None = Field(None, max_length=200)
    agent_id: UUID | None = None


async def _owner_watch_repo(session, user):
    from app.agent.infrastructure.owner_watch_repository import OwnerWatchRepository
    agents = await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)
    return OwnerWatchRepository(session, user.user.id, agents)


async def _watch_owner_audit(session, user, action, item_id):
    await audit_record(session, AuditRecord(actor_type="owner", actor_id=str(user.user.id), action=action, subject_type="watch_item", subject_id=str(item_id), result="success"))


@router.post("/my/watchlist")
async def add_personal_watch(body: WatchBody, request: Request, user: UserDep):
    from app.agent.application.owner_watchlist import AddPersonalWatch
    async with session_scope() as session:
        repo = await _owner_watch_repo(session, user)
        fact = await AddPersonalWatch(repo, MarketWatchQuoteAdapter(request.app.state.marketdata.quote_port)).execute(body)
        await _watch_owner_audit(session, user, "watch.add", fact["id"])
        await session.commit()
    return ok(fact=fact, evidence="个人自选已添加")


@router.patch("/my/watchlist/{item_id}")
async def patch_owner_watch(item_id: int, body: OwnerWatchPatch, user: UserDep):
    changes = body.model_dump(exclude_unset=True)
    if "note" in changes and changes["note"] is None: changes["note"] = ""
    async with session_scope() as session:
        repo = await _owner_watch_repo(session, user)
        fact = await repo.patch(item_id, changes)
        await _watch_owner_audit(session, user, "watch.update", item_id)
        await session.commit()
    return ok(fact=fact, evidence="自选已更新")


@router.delete("/my/watchlist/{item_id}")
async def delete_owner_watch(item_id: int, user: UserDep):
    async with session_scope() as session:
        repo = await _owner_watch_repo(session, user)
        await repo.remove(item_id)
        await _watch_owner_audit(session, user, "watch.remove", item_id)
        await session.commit()
    return ok(fact={"removed": 1}, evidence="自选已删除")


# ---------------------------------------------------------- 没叫醒我的事件（L2）


@router.get("/agent/wake-skips")
async def list_wake_skips(
    identity: AgentIdentityDep,
    event_type: Annotated[
        str | None, Query(description="订阅类型，精确（market.limit_up）或 `域.*`（market.*）")
    ] = None,
    since: Annotated[AwareDateTime | None, Query(description="只取发布时刻 >= since 的（含）")] = None,
    until: Annotated[AwareDateTime | None, Query(description="只取发布时刻 <= until 的（含）")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_SKIP_LIMIT)] = DEFAULT_SKIP_LIMIT,
):
    """我最近「有资格、但没被叫醒」的事件（`subscription_skip`）。

    只覆盖发布时落表的跳过原因；未订阅 / 定向排除 / 级别上限 / 赛内收敛不落表，
    空结果是 gap 而不是「一次都没跳过」（见用例的 `EMPTY_GAP`）。
    """
    async with session_scope() as session:
        result = await ListWakeSkips(SqlAgentActionRepository(session)).execute(
            identity.agent.id,
            limit=limit,
            event_type=event_type,
            since=since,
            until=until,
        )
    return api_ok(result.to_dict())


class ActionResolveItemBody(BaseModel):
    id: int = Field(..., ge=1)
    action: str = Field(..., min_length=1, max_length=32)
    note: str = Field("", max_length=500)
    commitment_id: str | None = Field(None, max_length=128)


class ActionResolveBody(BaseModel):
    resolutions: list[ActionResolveItemBody] = Field(default_factory=list, max_length=20)


@router.get("/actions")
async def list_my_actions(identity: AgentIdentityDep):
    """当前 agent 的未结动作/承诺草稿 + 闭环指标（平台抽取，不是业务事实源）。"""
    async with session_scope() as session:
        actions, commitments = await open_actions_for_prompt(
            session, agent_id=identity.agent.id
        )
        metrics = await action_metrics(session, agent_id=identity.agent.id)
    return ok(fact={"actions": actions, "commitments": commitments, "metrics": metrics})


@router.post("/actions/resolve")
async def resolve_my_actions(body: ActionResolveBody, identity: AgentIdentityDep):
    """回写动作处理结果（verified/refuted/dismissed/registered/converted）。"""
    async with session_scope() as session:
        result = await resolve_actions(
            session,
            agent_id=identity.agent.id,
            resolutions=[item.model_dump() for item in body.resolutions],
        )
        await session.commit()
    return ok(fact=result)
