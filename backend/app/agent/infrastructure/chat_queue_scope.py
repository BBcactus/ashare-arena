"""队列 dispatcher 的事务范围适配（own infrastructure，application 经此拿仓储与发布器）。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from app.agent.domain.ports import ChatQueueRepositoryPort
from app.agent.infrastructure.chat_queue_repository import SqlChatQueueRepository
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope


@dataclass
class ChatQueueScope:
    queue: ChatQueueRepositoryPort
    events: PublishEvent


@asynccontextmanager
async def sql_chat_queue_scope() -> AsyncIterator[ChatQueueScope]:
    async with session_scope() as session:
        yield ChatQueueScope(
            queue=SqlChatQueueRepository(session),
            events=PublishEvent(SqlEventStore(session)),
        )
