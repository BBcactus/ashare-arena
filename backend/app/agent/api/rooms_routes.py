"""群聊 REST（`docs/chat-ui.md` §5、`docs/agent-lifecycle.md` §7.5）。

用户侧一律 JWT（`UserDep`），只能操作自己名下的房间（别人的房间回 404，防枚举）；
agent 侧回灌走 apikey（`AgentIdentityDep`），与 turn 事件同一条鉴权链。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agent.api.uploads import read_single_upload
from app.agent.application.attachments import (
    AttachmentStore,
    room_scope,
)
from app.agent.application.chat import ListDmInbox, MarkDmRead
from app.agent.application.chat_queue import (
    CHAT_QUEUE_DEFAULT_LIMIT,
    CHAT_QUEUE_MAX_LIMIT,
    CancelChatQueueItem,
    EditChatQueueItem,
    ListChatQueue,
    PromoteChatQueueItem,
    RetryChatQueueItem,
    advance_chat_queue,
)
from app.agent.application.conversation_search import SearchConversations
from app.agent.application.rooms import (
    AddRoomMembers,
    AppendRoomAgentReply,
    AppendRoomNoop,
    CreateRoom,
    DissolveRoom,
    GetRoom,
    ListRoomMessages,
    ListRoomMessagesForAgent,
    ListRooms,
    MarkRoomRead,
    RecallRoomMessage,
    RemoveRoomMembers,
    RenameRoom,
    SendRoomMessage,
    SetRoomReplyMode,
)
from app.agent.domain.models import RecallActor
from app.agent.infrastructure.chat_queue_repository import SqlChatQueueRepository
from app.agent.infrastructure.models import ChatRoomMessage as ChatRoomMessageRow
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.domain.models import AgentStatus, AutoLevel
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.directory import (
    SqlAgentDirectory,
    SqlDeliveryScope,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok

router = APIRouter(
    prefix="/api/v1", tags=["rooms"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)
logger = logging.getLogger(__name__)


def ok(fact=None, **kwargs) -> dict:
    """`{fact,gap,evidence,as_of}` 塞进 REST envelope 的 data（与 agent 路由一致）。"""
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


async def _advance_room_queues(
    agent_ids: list[UUID],
) -> tuple[list[dict], dict[int, dict]]:
    """逐个 agent 串行推进群聊队列；单个失败不影响其它 agent 和已落库消息。"""
    summaries: list[dict] = []
    items_by_id: dict[int, dict] = {}
    for agent_id in dict.fromkeys(agent_ids):
        try:
            dispatch = await advance_chat_queue(agent_id)
        except Exception as exc:
            logger.exception("room chat queue advance failed agent_id=%s", agent_id)
            dispatch = {
                "dispatched": False,
                "reason": "dispatch_error",
                "error": {"code": "chat.queue_dispatch_failed", "message": str(exc)},
            }
        summary = {
            "agent_id": str(agent_id),
            "dispatched": bool(dispatch.get("dispatched")),
            "reason": dispatch.get("reason"),
        }
        if dispatch.get("event_id") is not None:
            summary["event_id"] = dispatch["event_id"]
        if dispatch.get("batch_id"):
            summary["batch_id"] = dispatch["batch_id"]
        summary["woken_agents"] = list(dispatch.get("woken_agents") or [])
        summary["merged"] = bool(dispatch.get("merged"))
        if dispatch.get("error"):
            summary["error"] = dispatch["error"]
        if dispatch.get("blocked_by"):
            summary["blocked_by"] = dispatch["blocked_by"]
        summaries.append(summary)
        for item in dispatch.get("items") or []:
            if item.get("id") is not None:
                items_by_id[item["id"]] = item
    return summaries, items_by_id


def _queue_agent_ids(fact: dict) -> list[UUID]:
    raw: list = []
    queue_items = fact.get("queue_items") or []
    if queue_items:
        raw = [item.get("agent_id") for item in queue_items]
    else:
        raw = list(fact.get("targets") or [])
    result: list[UUID] = []
    for value in raw:
        if value is None:
            continue
        try:
            result.append(value if isinstance(value, UUID) else UUID(str(value)))
        except ValueError:
            continue
    return result


class RoomCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    agent_ids: list[UUID] = Field(default_factory=list)


class RoomRenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class RoomReplyModeBody(BaseModel):
    """回复模式：`mention`（只有 @ 唤醒，默认）/ `digest`（免 @，按档位窗口合并）。

    `digest_window_seconds` 只在 `digest` 下有展示意义，但两种模式下都存库：
    切回 `mention` 再切回 `digest` 时不用重选档位。缺省不动已有档位。
    """

    reply_mode: str = Field(pattern="^(mention|digest)$")
    digest_window_seconds: int | None = Field(default=None)


class RoomMembersBody(BaseModel):
    agent_ids: list[UUID] = Field(min_length=1)


class AttachmentInput(BaseModel):
    """上传接口回传的附件元数据（服务端会重新校验归属与白名单）。"""

    storage_key: str = Field(max_length=80)
    name: str = Field(default="附件", max_length=200)
    size_bytes: int = Field(default=0, ge=0)
    mime: str = Field(default="application/octet-stream", max_length=120)


class RoomMessageBody(BaseModel):
    #: 只有附件时可为空（服务端落占位正文）
    content: str = Field(default="", max_length=2000)
    client_message_id: str | None = Field(default=None, max_length=80)
    #: 引用回复：同房间任意消息 id
    reply_to_id: int | None = Field(default=None, ge=1)
    #: 已上传的附件（两步式：先传后发）
    attachments: list[AttachmentInput] = Field(default_factory=list)


class RoomQueueEditBody(BaseModel):
    content: str = Field(default="", max_length=2000)
    expected_version: int = Field(ge=0)


class RoomQueuePromoteBody(BaseModel):
    expected_version: int | None = Field(default=None, ge=0)


class RoomReadBody(BaseModel):
    #: 已读到的消息 id（只前进不后退）
    last_read_id: int = Field(ge=0)


class DmReadBody(BaseModel):
    #: 已读到的消息 id（只前进不后退）
    last_read_id: int = Field(ge=0)


class RoomReplyBody(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    batch_id: str | None = Field(default=None, max_length=120)


class RoomNoopBody(BaseModel):
    """agent 显式跳过：收到摘要后决定不回（只写审计，不投事件）。"""

    reason: str = Field(default="", max_length=200)


async def _owned_agents(
    session, owner_user_id: UUID, *, include_deleted: bool = False
) -> dict[UUID, str]:
    """名下 agent 的 id → 名字。

    默认只含活 agent（建群 / 加成员 / @ 唤醒必须 fail-closed）；只读历史入口
    显式传 `True`，让软删 agent 的旧消息仍显示删除前的名字，而不是 `agent#<uuid>`。
    """
    agents = await SqlIdentityRepository(session).list_agents_by_owner(
        owner_user_id, include_deleted=include_deleted
    )
    return {a.id: a.name for a in agents}


async def _owned_agent_details(
    session, owner_user_id: UUID, *, include_deleted: bool = False
) -> dict[UUID, dict]:
    """成员详情：名字 / 引擎 / 在线 / 可达（群头与 @ 选择器用）。

    与 `_owned_agents` 同口径：默认活 agent；房间历史视图传 `True`，否则软删
    成员会从群头与作者名映射里消失。
    """
    agents = await SqlIdentityRepository(session).list_agents_by_owner(
        owner_user_id, include_deleted=include_deleted
    )
    return {
        a.id: {
            "agent_id": a.id,
            "name": a.name,
            "engine": a.engine.value if a.engine else None,
            "online": a.status is AgentStatus.ACTIVE,
            "reach": "full" if a.auto_level is AutoLevel.L2 else "held",
        }
        for a in agents
    }


def _with_members(fact: dict, details: dict[int, dict]) -> dict:
    fact["members"] = [details[a] for a in fact.get("agent_ids", []) if a in details]
    return fact


@router.get("/agent/inbox")
async def agent_inbox(user: UserDep):
    """DM 会话摘要：每个 agent 最后一条对话 + 未读数（`chat-ui.md` §2.2）。"""
    async with session_scope() as session:
        # DM 历史在软删后仍保留（chat_message 在 HISTORY_TABLES 里）：会话摘要要带上
        # 软删 agent，否则用户在界面上再也找不到这段对话。
        agents = await SqlIdentityRepository(session).list_agents_by_owner(
            user.user.id, include_deleted=True
        )
        fact = await ListDmInbox(SqlAgentRepository(session)).execute(
            principal_id=user.principal_id,
            agent_ids=[a.id for a in agents],
        )
    return ok(
        fact=fact,
        evidence="chat_message 表（每个 agent 最后一条）+ chat_dm_read 已读游标",
    )


@router.get("/rooms")
async def list_rooms(
    user: UserDep,
    with_: Annotated[str, Query(alias="with", description="preview=带未读与最后消息")] = "preview",
):
    """我的会话列表：未读数 + 最后一条摘要（`chat-ui.md` §2.4）。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id, include_deleted=True)
        fact = await ListRooms(SqlRoomRepository(session)).execute(
            owner_user_id=user.user.id,
            with_preview=with_ != "none",
            agent_names=names,
        )
    return ok(fact=fact, evidence="chat_room / chat_room_member / chat_room_message")


@router.post("/rooms")
async def create_room(body: RoomCreateBody, user: UserDep):
    """建房间：成员只能是自己的 agent（他人的一律 404）。"""
    async with session_scope() as session:
        details = await _owned_agent_details(session, user.user.id)
        fact = await CreateRoom(SqlRoomRepository(session)).execute(
            owner_user_id=user.user.id,
            name=body.name,
            agent_ids=body.agent_ids,
            allowed_agent_ids=set(details),
            agent_names={a: d["name"] for a, d in details.items()},
        )
        await session.commit()
    return ok(fact=_with_members(fact, details), evidence="chat_room 已建")


@router.get("/rooms/{room_id}")
async def get_room(room_id: int, user: UserDep):
    """房间详情：房主 + 成员（名字 / 引擎 / 在线 / 可达）。"""
    async with session_scope() as session:
        details = await _owned_agent_details(
            session, user.user.id, include_deleted=True
        )
        fact = await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            agent_names={a: d["name"] for a, d in details.items()},
        )
    return ok(fact=_with_members(fact, details), evidence="chat_room / chat_room_member")


@router.patch("/rooms/{room_id}")
async def rename_room(room_id: int, body: RoomRenameBody, user: UserDep):
    """改名。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id, include_deleted=True)
        fact = await RenameRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id, name=body.name, agent_names=names
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room.name 已更新")


@router.patch("/rooms/{room_id}/reply_mode")
async def set_room_reply_mode(room_id: int, body: RoomReplyModeBody, user: UserDep):
    """切换回复模式与 digest 档位（房主；别人的房间 404）。

    档位变更立刻生效：`SendRoomMessage` 每条消息都重新读房间配置。
    """
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id, include_deleted=True)
        fact = await SetRoomReplyMode(SqlRoomRepository(session)).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            reply_mode=body.reply_mode,
            digest_window_seconds=body.digest_window_seconds,
            agent_names=names,
        )
        previous = fact.get("previous") or {}
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="room.reply_mode",
                subject_type="room",
                subject_id=str(room_id),
                result="success",
                detail={
                    "from_reply_mode": previous.get("reply_mode"),
                    "to_reply_mode": fact.get("reply_mode"),
                    "from_digest_window_seconds": previous.get("digest_window_seconds"),
                    "to_digest_window_seconds": fact.get("digest_window_seconds"),
                },
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room.reply_mode / digest_window_seconds 已更新")


@router.delete("/rooms/{room_id}")
async def dissolve_room(room_id: int, user: UserDep):
    """解散房间（软删，历史消息保留）。"""
    async with session_scope() as session:
        fact = await DissolveRoom(
            SqlRoomRepository(session), SqlSessionDigestRepository(session)
        ).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room.archived_at 已置位")


@router.post("/rooms/{room_id}/members")
async def add_room_members(room_id: int, body: RoomMembersBody, user: UserDep):
    """添加成员（上限 8，只能是自己的 agent）。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id)
        fact = await AddRoomMembers(SqlRoomRepository(session)).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            agent_ids=body.agent_ids,
            allowed_agent_ids=set(names),
            agent_names=names,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_member 已更新")


@router.delete("/rooms/{room_id}/members/{agent_id}")
async def remove_room_member(room_id: int, agent_id: UUID, user: UserDep):
    """移除成员：只影响之后的唤醒，历史消息不变。"""
    async with session_scope() as session:
        # 软删 agent 也应能被移出房间：这是清理，不是复活。
        names = await _owned_agents(session, user.user.id, include_deleted=True)
        fact = await RemoveRoomMembers(
            SqlRoomRepository(session), SqlSessionDigestRepository(session)
        ).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            agent_ids=[agent_id],
            agent_names=names,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_member 已更新")


@router.get("/rooms/{room_id}/messages")
async def list_room_messages(
    room_id: int,
    user: UserDep,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    before_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """房间消息（升序）：首次取最近 N 条，`before_id` 向上翻页，`after_id` 增量。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id, include_deleted=True)
        fact = await ListRoomMessages(SqlRoomRepository(session)).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            after_id=after_id,
            before_id=before_id,
            limit=limit,
            agent_names=names,
        )
    return ok(fact=fact, evidence="chat_room_message（append-only）")


@router.get("/agent/rooms/{room_id}/messages")
async def list_agent_room_messages(
    room_id: int,
    identity: AgentIdentityDep,
    before_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 8,
):
    """agent 侧只读房间消息（交接卡用）：只读自己所在且同 owner 的房间，越权 404。"""
    async with session_scope() as session:
        fact = await ListRoomMessagesForAgent(SqlRoomRepository(session)).execute(
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
            room_id=room_id,
            before_id=before_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="chat_room_message（同房间可见；不含附件/成员）")


@router.get("/rooms/{room_id}/session/search")
async def search_room_messages(
    room_id: int,
    user: UserDep,
    q: Annotated[str, Query(min_length=1, max_length=200, description="原话关键词，子串匹配")],
    since: Annotated[datetime | None, Query(description="起始时间（含）")] = None,
    until: Annotated[datetime | None, Query(description="结束时间（含）")] = None,
    role: Annotated[str | None, Query(description="user / agent")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: Annotated[int, Query(ge=0, le=2)] = 1,
):
    """Owner 在自己房间的对话里按原话检索（片段不返回全文；非本房一律 404）。"""
    async with session_scope() as session:
        # 先按 owner 口径查一遍房间归属：不属于自己的房间返回 404，不泄露存在性。
        fact = await SearchConversations(
            SqlSessionDigestRepository(session)
        ).execute(
            # 房间检索不绑定单个 agent：owner 校验「房间属于自己」即可（房间可以没有 agent）。
            agent_id=None,
            owner_user_id=user.user.id,
            q=q,
            scope="room",
            room_id=room_id,
            since=since,
            until=until,
            role=role,
            limit=limit,
            offset=offset,
            context=context,
        )
    return ok(fact=fact, evidence="chat_room_message（owner 自己的房间）")


@router.post("/rooms/{room_id}/messages")
async def send_room_message(room_id: int, body: RoomMessageBody, user: UserDep):
    """发一条房间消息：落库 + 持久入队；按 `@名字` / `@all` 在 agent 空闲时派发。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id)
        fact = await SendRoomMessage(
            SqlRoomRepository(session),
            PublishEvent(SqlEventStore(session)),
            queue=SqlChatQueueRepository(session),
        ).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            user_id=user.user.id,
            content=body.content,
            client_message_id=body.client_message_id,
            agent_names=names,
            reply_to_id=body.reply_to_id,
            attachments=[item.model_dump() for item in body.attachments],
        )
        agent_ids = _queue_agent_ids(fact)
        await session.commit()
    summaries, dispatched = await _advance_room_queues(agent_ids)
    queue_items = list(fact.get("queue_items") or [])
    if queue_items:
        updated: list[dict] = []
        sent_any = False
        for item in queue_items:
            item = dispatched.get(item.get("id"), item)
            if item.get("status") == "sent":
                sent_any = True
            updated.append(item)
        fact["queue_items"] = updated
        fact["woken_agents"] = sorted(
            {
                *(fact.get("woken_agents") or []),
                *(
                    agent
                    for summary in summaries
                    for agent in (summary.get("woken_agents") or [])
                ),
            }
        )
        fact["dispatched"] = sent_any
        if not sent_any and any(
            item.get("status") != "cancelled" for item in updated
        ):
            fact["dispatch_reason"] = (
                next(
                    (summary.get("reason") for summary in summaries if summary.get("reason")),
                    "queued",
                )
            )
    fact["dispatch"] = summaries
    if fact.get("queue_items"):
        evidence = (
            "chat_room_message 已落库 + human.directive 已投递"
            if fact.get("dispatched")
            else "chat_room_message 已落库 + 进入持久队列（等当前轮完成）"
        )
    else:
        evidence = "chat_room_message 幂等命中（不重复投递）"
    return ok(fact=fact, evidence=evidence)


@router.get("/rooms/{room_id}/queue")
async def list_room_queue(
    room_id: int,
    user: UserDep,
    status: Annotated[
        str | None,
        Query(description="queued / claimed / sent / failed / cancelled；不传=未终结"),
    ] = None,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=CHAT_QUEUE_MAX_LIMIT)] = CHAT_QUEUE_DEFAULT_LIMIT,
):
    """群聊持久队列（仅房主；按 agent × 入队顺序返回）。"""
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        fact = await ListChatQueue(SqlChatQueueRepository(session)).execute(
            scope="room",
            room_id=room_id,
            statuses=[status] if status else None,
            after_id=after_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="chat_queue_item（room 隔离；逐条等当前轮完成）")


@router.post("/rooms/{room_id}/queue/{item_id}/cancel")
async def cancel_room_queue_item(item_id: int, room_id: int, user: UserDep):
    """取消本房间未派发的队列项；跨房间/不存在一律 404。"""
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        fact = await CancelChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id, scope="room", room_id=room_id
        )
        if fact["cancelled"]:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(user.user.id),
                    action="chat.queue_cancel",
                    subject_type="room_chat_queue_item",
                    subject_id=str(item_id),
                    result="success",
                    detail={
                        "room_id": room_id,
                        "agent_id": fact["item"].get("agent_id"),
                        "client_message_id": fact["item"].get("client_message_id"),
                    },
                ),
            )
        agent_id = UUID(str(fact["item"]["agent_id"]))
        await session.commit()
    summaries, _ = await _advance_room_queues([agent_id])
    fact["dispatch"] = summaries
    return ok(fact=fact, evidence="chat_queue_item.status=cancelled（仅未派发项可取消）")


@router.post("/rooms/{room_id}/queue/{item_id}/retry")
async def retry_room_queue_item(item_id: int, room_id: int, user: UserDep):
    """重试本房间 failed 的队列项并尝试派发。"""
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        fact = await RetryChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id, scope="room", room_id=room_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="chat.queue_retry",
                subject_type="room_chat_queue_item",
                subject_id=str(item_id),
                result="success",
                detail={
                    "room_id": room_id,
                    "agent_id": fact["item"].get("agent_id"),
                    "client_message_id": fact["item"].get("client_message_id"),
                },
            ),
        )
        agent_id = UUID(str(fact["item"]["agent_id"]))
        await session.commit()
    summaries, dispatched = await _advance_room_queues([agent_id])
    fact["dispatch"] = summaries
    matched = dispatched.get(fact["item"]["id"])
    if matched is not None:
        fact["item"] = matched
        fact["dispatched"] = True
        fact["event_id"] = matched.get("event_id")
        fact["batch_id"] = matched.get("batch_id")
        summary = summaries[0] if summaries else {}
        fact["woken_agents"] = list(summary.get("woken_agents") or [])
        fact["merged"] = bool(summary.get("merged"))
    else:
        fact["dispatched"] = False
        fact["dispatch_reason"] = (
            next((s.get("reason") for s in summaries if s.get("reason")), None)
            or "queued"
        )
    return ok(fact=fact, evidence="chat_queue_item.status=queued + 空闲时立即派发")


@router.post("/rooms/{room_id}/queue/{item_id}/edit")
async def edit_room_queue_item(
    item_id: int, room_id: int, body: RoomQueueEditBody, user: UserDep
):
    """编辑本房间仍在排队的项（仅 queued；version CAS；附件保留）。"""
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        fact = await EditChatQueueItem(
            SqlChatQueueRepository(session),
            room_repo=SqlRoomRepository(session),
        ).execute(
            item_id,
            scope="room",
            room_id=room_id,
            content=body.content,
            expected_version=body.expected_version,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="chat.queue_edit",
                subject_type="room_chat_queue_item",
                subject_id=str(item_id),
                result="success",
                detail={
                    "room_id": room_id,
                    "agent_id": fact["item"].get("agent_id"),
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


@router.post("/rooms/{room_id}/queue/{item_id}/promote")
async def promote_room_queue_item(
    item_id: int, room_id: int, body: RoomQueuePromoteBody, user: UserDep
):
    """设为当前轮结束后的优先下一项（不是 pause/steer；不打断当前轮）。"""
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
        fact = await PromoteChatQueueItem(SqlChatQueueRepository(session)).execute(
            item_id,
            scope="room",
            room_id=room_id,
            expected_version=body.expected_version,
        )
        if fact["promoted"]:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(user.user.id),
                    action="chat.queue_promote",
                    subject_type="room_chat_queue_item",
                    subject_id=str(item_id),
                    result="success",
                    detail={
                        "room_id": room_id,
                        "agent_id": fact["item"].get("agent_id"),
                        "client_message_id": fact["item"].get("client_message_id"),
                        "priority_order": fact["priority_order"],
                        "version": fact["item"].get("version"),
                    },
                ),
            )
        agent_id = UUID(str(fact["item"]["agent_id"]))
        await session.commit()
    summaries, dispatched = await _advance_room_queues([agent_id])
    fact["dispatch"] = summaries
    matched = dispatched.get(fact["item"]["id"])
    if matched is not None:
        fact["item"] = matched
        fact["dispatched"] = True
        fact["event_id"] = matched.get("event_id")
        fact["batch_id"] = matched.get("batch_id")
        summary = summaries[0] if summaries else {}
        fact["woken_agents"] = list(summary.get("woken_agents") or [])
        fact["merged"] = bool(summary.get("merged"))
    else:
        fact["dispatched"] = False
        fact["dispatch_reason"] = (
            next((s.get("reason") for s in summaries if s.get("reason")), None)
            or "queued"
        )
    return ok(
        fact=fact,
        evidence="已设为当前轮结束后的优先下一项（不打断当前轮；空闲时才立即派发）",
    )


@router.post("/rooms/{room_id}/attachments")
async def upload_room_attachment(
    room_id: int,
    user: UserDep,
    request: Request,
):
    """上传一个附件到本地盘，返回 `storage_key`；发消息时再挂上去。

    两步式的好处：图片能立刻预览，发送失败也不会留下半条消息。
    顺序是「鉴权 → 房间归属 → 读 multipart」：`request` 入参不触发 FastAPI 的
    body 预解析，匿名/越权请求不会让服务器先解析并落临时盘；读 form 时只接受
    一个 `file` part，超 10MB 在落盘前就 413。
    """
    async with session_scope() as session:
        await GetRoom(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id
        )
    # 权限校验的短会话先关掉，再读 multipart：慢上传期间不能占着 DB 连接
    # （评审 P1：30 个并发慢上传曾把 pool 占满，pg_stat_activity 显示 idle in transaction）。
    upload = await read_single_upload(request)
    store = AttachmentStore()
    item = store.save(
        scope=room_scope(room_id),
        filename=upload.filename,
        mime=upload.content_type,
        data=upload.data,
    )
    return ok(
        fact=item,
        evidence=f"附件已落盘（{len(upload.data)} 字节），发消息时带 storage_key 关联",
    )


@router.get("/rooms/attachments/{attachment_id}")
async def download_room_attachment(attachment_id: int, user: UserDep):
    """下载附件：先校验「附件 → 消息 → 房间 → 房主」，再流式返回本地文件。"""
    async with session_scope() as session:
        repo = SqlRoomRepository(session)
        item = await repo.get_attachment(attachment_id=attachment_id)
        if item is None:
            raise NotFound("附件不存在", code="room.attachment_not_found")
        message = (
            await session.execute(
                select(ChatRoomMessageRow).where(ChatRoomMessageRow.id == item.message_id)
            )
        ).scalar_one_or_none()
        if message is None:
            raise NotFound("附件不存在", code="room.attachment_not_found")
        await GetRoom(repo).execute(
            room_id=message.room_id, owner_user_id=user.user.id
        )
        store = AttachmentStore()
        path = store.locate(item.storage_key)
        if path is None:
            raise NotFound("附件已清理", code="room.attachment_not_found")
    return FileResponse(
        path,
        media_type=item.mime,
        filename=item.name,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post("/rooms/{room_id}/read")
async def mark_room_read(room_id: int, body: RoomReadBody, user: UserDep):
    """推进已读游标（只前进，重复调用幂等）。"""
    async with session_scope() as session:
        fact = await MarkRoomRead(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id, last_read_id=body.last_read_id
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room.owner_last_read_seq 已更新")


@router.post("/agent/inbox/{agent_id}/read")
async def mark_dm_read(agent_id: UUID, body: DmReadBody, user: UserDep):
    """推进 DM 已读游标（只前进，重复调用幂等）；别人的 agent 一律 404。"""
    async with session_scope() as session:
        # 已读游标也是历史的一部分：软删 agent 的 DM 仍可读，就得能推进游标。
        agents = await SqlIdentityRepository(session).list_agents_by_owner(
            user.user.id, include_deleted=True
        )
        fact = await MarkDmRead(SqlAgentRepository(session)).execute(
            principal_id=user.principal_id,
            agent_id=agent_id,
            last_read_id=body.last_read_id,
            allowed_agent_ids={a.id for a in agents},
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_dm_read.last_read_id 已更新")


@router.post("/rooms/{room_id}/messages/{message_id}/recall")
async def recall_room_message(room_id: int, message_id: int, user: UserDep):
    """撤回：自己发的 / 自己名下 agent 发的消息，2 分钟内（`docs/chat-ui.md` §4.4）。"""
    async with session_scope() as session:
        # 撤回不是复活 agent：软删 agent 最近发的消息，owner 仍应能撤回。
        agents = await SqlIdentityRepository(session).list_agents_by_owner(
            user.user.id, include_deleted=True
        )
        fact = await RecallRoomMessage(
            SqlRoomRepository(session), SqlSessionDigestRepository(session)
        ).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            actor=RecallActor(
                user_id=user.user.id,
                owned_agent_ids=frozenset(agent.id for agent in agents),
            ),
            message_id=message_id,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_message.recalled_at 已置位")


@router.post("/agent/rooms/{room_id}/messages")
async def append_room_agent_reply(room_id: int, body: RoomReplyBody, identity: AgentIdentityDep):
    """agent 回灌房间（listener 一轮结束时调用；必须是自己所在的房间）。

    写完消息还要按正文产事件（`docs/design/agent-room-event-hub.md` §3.5）：@ 了房内
    其他成员 → `room.mention` 定向叫醒他们；没 @ → `room.message` 只落库。
    """
    async with session_scope() as session:
        repo = SqlRoomRepository(session)
        room = await repo.get_room(room_id=room_id)
        if room is None or identity.agent.id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        fact = await AppendRoomAgentReply(
            repo,
            PublishEvent(
                SqlEventStore(session),
                delivery_scope=SqlDeliveryScope(session),
            ),
            SqlAgentDirectory(session),
        ).execute(
            room_id=room_id,
            agent_id=identity.agent.id,
            content=body.content,
            batch_id=body.batch_id,
        )
        await session.commit()
    evidence = "chat_room_message(agent) 已落库"
    if fact.get("mentions"):
        evidence += f"；room.mention 已投 {len(fact.get('mention_delivered') or [])} 人"
    elif fact.get("deduped") is not True:
        evidence += "；无 @，room.message 只落库不唤醒"
    return ok(fact=fact, evidence=evidence)


@router.post("/agent/rooms/{room_id}/noop")
async def room_noop(room_id: int, body: RoomNoopBody, identity: AgentIdentityDep):
    """agent 显式跳过：收到 `room.digest` 后决定不回（只落审计，不投事件）。"""
    async with session_scope() as session:
        fact = await AppendRoomNoop(SqlRoomRepository(session)).execute(
            room_id=room_id, agent_id=identity.agent.id, reason=body.reason
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="room.noop",
                subject_type="room",
                subject_id=str(room_id),
                result="success",
                detail={"reason": fact["reason"]},
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="audit_log(action=room.noop)；跳过本身不投事件，不触发下一轮")


@router.post("/agent/rooms/{room_id}/messages/{message_id}/recall")
async def recall_room_message_as_agent(
    room_id: int, message_id: int, identity: AgentIdentityDep
):
    """agent 撤回自己发在房间里的消息（2 分钟内；held 身份也能撤——这是纠错不是下单）。"""
    async with session_scope() as session:
        repo = SqlRoomRepository(session)
        room = await repo.get_room(room_id=room_id)
        if room is None or identity.agent.id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        fact = await RecallRoomMessage(
            repo, SqlSessionDigestRepository(session)
        ).execute(
            room_id=room_id,
            owner_user_id=room.owner_user_id,
            actor=RecallActor(agent_id=identity.agent.id),
            message_id=message_id,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_message.recalled_at 已置位")
