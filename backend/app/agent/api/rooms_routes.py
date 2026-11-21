"""群聊 REST（`docs/agent-lifecycle.md` §7.5）。

用户侧一律 JWT（`UserDep`），只能操作自己名下的房间；
agent 侧回灌走 apikey（`AgentIdentityDep`），与 turn 事件同一条鉴权链。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.agent.application.rooms import (
    AppendRoomAgentReply,
    CreateRoom,
    ListRoomMessages,
    ListRooms,
    SendRoomMessage,
)
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.result import ok as _tool_ok

router = APIRouter(prefix="/api/v1", tags=["rooms"])


def ok(fact=None, **kwargs) -> dict:
    """`{fact,gap,evidence,as_of}` 塞进 REST envelope 的 data（与 agent 路由一致）。"""
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


class RoomCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    agent_ids: list[int] = Field(default_factory=list)


class RoomMessageBody(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    client_message_id: str | None = Field(default=None, max_length=80)


class RoomReplyBody(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    batch_id: str | None = Field(default=None, max_length=120)


async def _owned_agents(session, owner_user_id: int) -> dict[int, str]:
    agents = await SqlIdentityRepository(session).list_agents_by_owner(owner_user_id)
    return {a.id: a.name for a in agents}


@router.get("/rooms")
async def list_rooms(user: UserDep):
    """我的房间（含成员 agent 列表）。"""
    async with session_scope() as session:
        fact = await ListRooms(SqlRoomRepository(session)).execute(
            owner_user_id=user.user.id
        )
    return ok(fact=fact, evidence="chat_room / chat_room_member")


@router.post("/rooms")
async def create_room(body: RoomCreateBody, user: UserDep):
    """建房间：成员只能是自己的 agent（他人的一律 404）。"""
    async with session_scope() as session:
        owned = await _owned_agents(session, user.user.id)
        fact = await CreateRoom(SqlRoomRepository(session)).execute(
            owner_user_id=user.user.id,
            name=body.name,
            agent_ids=body.agent_ids,
            allowed_agent_ids=set(owned),
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room 已建")


@router.get("/rooms/{room_id}/messages")
async def list_room_messages(
    room_id: int,
    user: UserDep,
    after_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """房间消息（升序）：`after_id` 做增量拉取。"""
    async with session_scope() as session:
        fact = await ListRoomMessages(SqlRoomRepository(session)).execute(
            room_id=room_id, owner_user_id=user.user.id, after_id=after_id, limit=limit
        )
    return ok(fact=fact, evidence="chat_room_message（append-only）")


@router.post("/rooms/{room_id}/messages")
async def send_room_message(room_id: int, body: RoomMessageBody, user: UserDep):
    """发一条房间消息：落库 + 按 `@名字` / `@all` 唤醒命中的 agent。"""
    async with session_scope() as session:
        names = await _owned_agents(session, user.user.id)
        fact = await SendRoomMessage(
            SqlRoomRepository(session), PublishEvent(SqlEventStore(session))
        ).execute(
            room_id=room_id,
            owner_user_id=user.user.id,
            user_id=user.user.id,
            content=body.content,
            client_message_id=body.client_message_id,
            agent_names=names,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_message 已落库 + human.directive 已投递")


@router.post("/agent/rooms/{room_id}/messages")
async def append_room_agent_reply(room_id: int, body: RoomReplyBody, identity: AgentIdentityDep):
    """agent 回灌房间（listener 一轮结束时调用；必须是自己所在的房间）。"""
    async with session_scope() as session:
        repo = SqlRoomRepository(session)
        room = await repo.get_room(room_id=room_id)
        if room is None or identity.agent.id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        fact = await AppendRoomAgentReply(repo).execute(
            room_id=room_id,
            agent_id=identity.agent.id,
            content=body.content,
            batch_id=body.batch_id,
        )
        await session.commit()
    return ok(fact=fact, evidence="chat_room_message(agent) 已落库")
