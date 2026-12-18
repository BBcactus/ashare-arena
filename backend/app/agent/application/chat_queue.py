"""服务端对话队列用例：入队幂等、稳定派发、取消/重试、重启可恢复。

边界（必读）：这里实现的是**持久排队 + 当前轮取消（复用既有 CANCEL）**，
不是 pause/steer/resume。ACP 传输层只支持整轮 `session/cancel`，没有暂停当前模型
循环并在插话后恢复原任务的协议；因此本模块绝不向运行中的同一 ACP session 并发
写第二个 `session/prompt`，队列项只会在 agent 无未收尾 wake/run 时派发一条
`human.directive`。前端文案必须区分「已排队，等当前轮完成」与「停止当前轮」。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.agent.application.attachments import (
    AttachmentStore,
    chat_scope,
    lock_upload_keys,
    validate_uploads,
)
from app.agent.application.chat import (
    ATTACHMENT_PLACEHOLDER,
    _attachment_brief,
    _message,
    batch_id_for,
    checked_origin,
)
from app.agent.application.content_guard import ensure_plain_text
from app.agent.domain.chat_queue import (
    ACTIVE_QUEUE_STATUSES,
    ALL_QUEUE_STATUSES,
    CLAIM_LEASE_SECONDS,
    MAX_DISPATCH_ATTEMPTS,
    ChatQueueItem,
    ChatQueueMode,
    ChatQueueScope,
    ChatQueueStatus,
    dm_idempotency_key,
    plan_dispatch_group,
    render_merged_content,
)
from app.agent.domain.models import MAX_CHAT_CHARS, ChatRole
from app.agent.domain.ports import AgentRepositoryPort, ChatQueueRepositoryPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import (
    Conflict,
    DomainError,
    InvalidArgument,
    NotFound,
)
from app.shared.kernel.time import now_utc, to_beijing_iso

CHAT_QUEUE_DEFAULT_LIMIT = 50
CHAT_QUEUE_MAX_LIMIT = 200


class QueueWorkScope(Protocol):
    queue: ChatQueueRepositoryPort
    events: PublishEvent


QueueScopeFactory = Callable[
    [], AbstractAsyncContextManager[QueueWorkScope]
]


def _default_scope_factory() -> AbstractAsyncContextManager[QueueWorkScope]:
    # 延迟 import，避免 application 模块导入时就拉起数据库依赖（纯单测可注入 fake）
    from app.agent.infrastructure.chat_queue_scope import sql_chat_queue_scope

    return sql_chat_queue_scope()


def _validate_queue_mode(mode: str | None) -> str:
    value = (mode or ChatQueueMode.ONE_BY_ONE.value).strip() or ChatQueueMode.ONE_BY_ONE.value
    if value not in {item.value for item in ChatQueueMode}:
        raise InvalidArgument("queue_mode 只能是 one-by-one 或 merged")
    return value


class EnqueueDirectMessage:
    """单聊消息先落 `chat_message` + `chat_queue_item`，不在这里直接发事件。"""

    def __init__(
        self,
        repo: AgentRepositoryPort,
        queue: ChatQueueRepositoryPort,
        store: AttachmentStore | None = None,
    ) -> None:
        self.repo = repo
        self.queue = queue
        self.store = store or AttachmentStore()

    async def execute(
        self,
        *,
        agent_id: UUID,
        content: str,
        trace_id: str | None = None,
        client_message_id: str | None = None,
        attachments: list[dict] | None = None,
        origin: str | None = None,
        event_meta: dict | None = None,
        queue_mode: str | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text and not attachments:
            raise InvalidArgument("指令不能为空")
        if client_message_id is not None and not client_message_id.strip():
            raise InvalidArgument("client_message_id 不能为空字符串")
        message_origin = checked_origin(origin or f"human:{agent_id}")
        extra = dict(event_meta or {})
        if text.startswith("/"):
            raise InvalidArgument(
                "斜杠指令不走消息通道，请使用 /new 或 /resume",
                code="chat.command_not_message",
            )
        if text:
            ensure_plain_text(text, field="指令")
        await lock_upload_keys(self.repo, attachments)
        files = validate_uploads(
            scope=chat_scope(agent_id), uploads=list(attachments or []), store=self.store
        )
        if not text:
            text = ATTACHMENT_PLACEHOLDER
        if len(text) > MAX_CHAT_CHARS:
            raise InvalidArgument(f"指令超过 {MAX_CHAT_CHARS} 字")
        mode = _validate_queue_mode(queue_mode)

        batch_id = batch_id_for(client_message_id) if client_message_id else None
        message, created = await self.repo.ensure_chat_message(
            agent_id=agent_id,
            role=ChatRole.USER,
            content=text,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta={"origin": message_origin, **extra},
        )
        key = dm_idempotency_key(agent_id, client_message_id, message.id)
        if not created:
            existing_attachments = await self.repo.chat_attachments(message_ids=[message.id])
            item = await self.queue.get_item_by_key(key)
            return {
                "message": _message(
                    replace(message, attachments=existing_attachments.get(message.id, []))
                ),
                "event_id": None,
                "woken_agents": [],
                "batch_id": batch_id,
                "deduped": True,
                "queue": item.to_payload() if item is not None else None,
                "queued": bool(item is not None and item.status in ACTIVE_QUEUE_STATUSES),
            }

        if files:
            stored = await self.repo.add_chat_attachments(message_id=message.id, items=files)
            message = replace(message, attachments=stored)
        item = ChatQueueItem(
            id=None,
            agent_id=agent_id,
            scope=ChatQueueScope.DM.value,
            room_id=None,
            idempotency_key=key,
            client_message_id=client_message_id,
            chat_message_id=message.id,
            room_message_id=None,
            content=text,
            payload=extra,
            attachments=_attachment_brief(message.attachments),
            queue_mode=mode,
            status=ChatQueueStatus.QUEUED.value,
            batch_id=batch_id,
            origin=message_origin,
            trace_id=trace_id,
            created_at=message.created_at,
        )
        item, enqueued = await self.queue.ensure_item(item)
        if not enqueued:
            # 同 key 已存在（例如重复请求恰好落在另一事务）：不再新建
            return {
                "message": _message(message),
                "event_id": None,
                "woken_agents": [],
                "batch_id": batch_id,
                "deduped": True,
                "queue": item.to_payload(),
                "queued": item.status in ACTIVE_QUEUE_STATUSES,
            }
        return {
            "message": _message(message),
            "event_id": None,
            "woken_agents": [],
            "batch_id": batch_id,
            "deduped": False,
            "queue": item.to_payload(),
            "queued": True,
        }


def _source_message_id(item: ChatQueueItem) -> int | None:
    if item.scope == ChatQueueScope.ROOM.value:
        return item.room_message_id
    return item.chat_message_id


def _directive_dedupe_key(item: ChatQueueItem) -> str:
    if item.scope == ChatQueueScope.ROOM.value:
        return f"room-directive:{item.room_message_id}:{item.agent_id}"
    return f"directive:{item.chat_message_id}"


def build_directive_event(
    group: list[ChatQueueItem], *, agent_id: UUID
) -> NewEvent:
    """把一组已领取队列项构造成一条 `human.directive`（单聊 merged 才可能多条）。"""
    representative = group[-1]
    merged = len(group) > 1
    content = render_merged_content(group) if merged else representative.content
    if len(content) > MAX_CHAT_CHARS:
        # 规划阶段已经挡住；到这里说明调用方绕过了 planner，绝不静默截断
        raise InvalidArgument(
            f"合并消息超过 {MAX_CHAT_CHARS} 字，拒绝静默截断",
            code="chat.queue_merged_too_long",
        )
    message_id = _source_message_id(representative)
    payload: dict = dict(representative.payload)
    payload.update(
        {
            "target_agent_id": agent_id,
            "message_id": message_id,
            "content": content,
            "batch_id": representative.batch_id,
            "client_message_id": representative.client_message_id,
        }
    )
    if representative.scope == ChatQueueScope.DM.value:
        payload["attachments"] = list(representative.attachments or [])
    if merged:
        payload.update(
            {
                "merged_message_ids": [item.chat_message_id for item in group],
                "merged_batch_ids": [item.batch_id for item in group],
                "directives": [
                    {
                        "message_id": item.chat_message_id,
                        "batch_id": item.batch_id,
                        "sent_at": to_beijing_iso(item.created_at),
                        "content": item.content,
                    }
                    for item in group
                ],
            }
        )
    return NewEvent(
        type="human.directive",
        subject_type="agent",
        subject_id=str(agent_id),
        payload=payload,
        dedupe_key=_directive_dedupe_key(representative),
        origin=representative.origin,
        trace_id=representative.trace_id,
    )


class DispatchChatQueue:
    """按 agent 串行派发队首；有活跃 wake/run 时绝不并发派发。"""

    def __init__(
        self,
        scope_factory: QueueScopeFactory | None = None,
        *,
        max_chars: int = MAX_CHAT_CHARS,
        now_fn: Callable[[], datetime] = now_utc,
    ) -> None:
        self.scope_factory = scope_factory or _default_scope_factory
        self.max_chars = max_chars
        self.now_fn = now_fn

    async def execute(self, agent_id: UUID, *, try_lock: bool = False) -> dict:
        claimed_ids: list[int] | None = None
        try:
            async with self.scope_factory() as scope:
                now = self.now_fn()
                if try_lock:
                    got = await scope.queue.try_lock_agent(agent_id)
                else:
                    await scope.queue.lock_agent(agent_id)
                    got = True
                if not got:
                    # 同一 agent 正有派发/认领事务持锁：不阻塞调用方，交给下一轮调度
                    return {
                        "agent_id": str(agent_id),
                        "dispatched": False,
                        "reason": "lock_busy",
                    }
                await scope.queue.expire_claims(
                    agent_id, now=now, max_attempts=MAX_DISPATCH_ATTEMPTS
                )
                if await scope.queue.agent_has_open_work(agent_id, now=now):
                    return {
                        "agent_id": str(agent_id),
                        "dispatched": False,
                        "reason": "busy",
                    }
                pending = await scope.queue.list_items(
                    agent_id=agent_id,
                    statuses=sorted(ACTIVE_QUEUE_STATUSES),
                    limit=CHAT_QUEUE_MAX_LIMIT,
                )
                if not pending:
                    return {
                        "agent_id": str(agent_id),
                        "dispatched": False,
                        "reason": "noop",
                    }
                group = plan_dispatch_group(pending, max_chars=self.max_chars)
                if not group:
                    blocked = pending[0]
                    return {
                        "agent_id": str(agent_id),
                        "dispatched": False,
                        "reason": "blocked",
                        "blocked_by": blocked.to_payload(),
                    }
                ids = [item.id for item in group if item.id is not None]
                claimed = await scope.queue.claim_items(
                    ids, now=now, lease_seconds=CLAIM_LEASE_SECONDS
                )
                if len(claimed) != len(ids):
                    raise RuntimeError("chat queue claim conflict")
                claimed_ids = ids
                event = build_directive_event(group, agent_id=agent_id)
                receipt = await scope.events.execute(event, now=now, commit=False)
                if len(group) > 1:
                    dispatch_batch_id = group[-1].batch_id
                else:
                    dispatch_batch_id = group[0].batch_id
                sent = await scope.queue.mark_sent(
                    ids,
                    dispatch_batch_id=dispatch_batch_id or "",
                    event_id=receipt.event.id,
                    now=now,
                )
                if len(sent) != len(ids):
                    raise RuntimeError("chat queue mark_sent conflict")
                return {
                    "agent_id": str(agent_id),
                    "dispatched": True,
                    "queue_item_ids": ids,
                    "event_id": receipt.event.id,
                    "batch_id": dispatch_batch_id,
                    "woken_agents": list(receipt.woken_agents),
                    "merged": len(group) > 1,
                    "merged_message_ids": (
                        [item.chat_message_id for item in group] if len(group) > 1 else []
                    ),
                    "merged_batch_ids": (
                        [item.batch_id for item in group] if len(group) > 1 else []
                    ),
                    "items": [item.to_payload() for item in sent],
                }
        except DomainError as exc:
            if claimed_ids:
                failed_now = self.now_fn()
                failed: list[ChatQueueItem] = []
                async with self.scope_factory() as scope:
                    got = (
                        await scope.queue.try_lock_agent(agent_id)
                        if try_lock
                        else (await scope.queue.lock_agent(agent_id) or True)
                    )
                    if got:
                        failed = await scope.queue.mark_failed(
                            claimed_ids,
                            code=exc.code or "chat.queue_dispatch_failed",
                            message=exc.message,
                            now=failed_now,
                        )
                return {
                    "agent_id": str(agent_id),
                    "dispatched": False,
                    "reason": "failed",
                    "error": {"code": exc.code, "message": exc.message},
                    "queue_item_ids": claimed_ids,
                    "items": [item.to_payload() for item in failed],
                }
            raise


class ListChatQueue:
    def __init__(self, queue: ChatQueueRepositoryPort) -> None:
        self.queue = queue

    async def execute(
        self,
        *,
        agent_id: UUID | None = None,
        scope: str | None = None,
        room_id: int | None = None,
        statuses: list[str] | None = None,
        after_id: int | None = None,
        limit: int = CHAT_QUEUE_DEFAULT_LIMIT,
    ) -> dict:
        if limit < 1 or limit > CHAT_QUEUE_MAX_LIMIT:
            raise InvalidArgument(f"limit 必须在 1..{CHAT_QUEUE_MAX_LIMIT}")
        active = sorted(ACTIVE_QUEUE_STATUSES)
        if statuses:
            unknown = [status for status in statuses if status not in ALL_QUEUE_STATUSES]
            if unknown:
                raise InvalidArgument(
                    "未知的队列状态",
                    detail={"statuses": unknown, "allowed": sorted(ALL_QUEUE_STATUSES)},
                )
            wanted = sorted(set(statuses))
        else:
            wanted = active
        items = await self.queue.list_items(
            agent_id=agent_id,
            scope=scope,
            room_id=room_id,
            statuses=wanted,
            after_id=after_id,
            limit=limit,
        )
        return {"items": [item.to_payload() for item in items], "count": len(items)}


class CancelChatQueueItem:
    def __init__(self, queue: ChatQueueRepositoryPort, *, now_fn: Callable[[], datetime] = now_utc) -> None:
        self.queue = queue
        self.now_fn = now_fn

    async def execute(
        self, item_id: int, *, agent_id: UUID | None = None, room_id: int | None = None
    ) -> dict:
        item = await self.queue.get_item(item_id)
        if item is None or (agent_id is not None and item.agent_id != agent_id):
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if room_id is not None and item.room_id != room_id:
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if item.status == ChatQueueStatus.CANCELLED.value:
            return {"item": item.to_payload(), "cancelled": False, "reason": "already_cancelled"}
        if item.status == ChatQueueStatus.SENT.value:
            raise Conflict("消息已发送，不能取消", code="chat.queue_already_sent")
        if item.status == ChatQueueStatus.CLAIMED.value:
            raise Conflict("消息正在派发，不能取消", code="chat.queue_in_progress")
        updated = await self.queue.cancel_item(item_id, now=self.now_fn())
        if updated is None:
            latest = await self.queue.get_item(item_id)
            if latest is not None and latest.status == ChatQueueStatus.CANCELLED.value:
                return {"item": latest.to_payload(), "cancelled": False, "reason": "already_cancelled"}
            raise Conflict("队列状态已变化，无法取消", code="chat.queue_state_changed")
        return {"item": updated.to_payload(), "cancelled": True}


class RetryChatQueueItem:
    def __init__(self, queue: ChatQueueRepositoryPort, *, now_fn: Callable[[], datetime] = now_utc) -> None:
        self.queue = queue
        self.now_fn = now_fn

    async def execute(
        self, item_id: int, *, agent_id: UUID | None = None, room_id: int | None = None
    ) -> dict:
        item = await self.queue.get_item(item_id)
        if item is None or (agent_id is not None and item.agent_id != agent_id):
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if room_id is not None and item.room_id != room_id:
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if item.status == ChatQueueStatus.SENT.value:
            raise Conflict("消息已发送，无需重试", code="chat.queue_already_sent")
        if item.status == ChatQueueStatus.CANCELLED.value:
            raise Conflict("消息已取消，不能重试", code="chat.queue_cancelled")
        if item.status != ChatQueueStatus.FAILED.value:
            raise Conflict("只有失败项可以重试", code="chat.queue_not_failed")
        updated = await self.queue.retry_item(item_id, now=self.now_fn())
        if updated is None:
            raise Conflict("队列状态已变化，无法重试", code="chat.queue_state_changed")
        return {"item": updated.to_payload(), "queued": True}


async def advance_chat_queue(agent_id: UUID, *, try_lock: bool = False) -> dict:
    """便捷入口：路由在入队/取消/重试/轮询后调用一次派发。

    `try_lock=True` 供 wake.done / 调度兜底使用：锁被占用立即返回 `lock_busy`，
    绝不阻塞请求或事件循环；下一轮 3s 扫描会重试。
    """
    return await DispatchChatQueue().execute(agent_id, try_lock=try_lock)


async def advance_agents_queues(agent_ids: list[UUID]) -> list[dict]:
    results: list[dict] = []
    for agent_id in dict.fromkeys(agent_ids):
        results.append(await advance_chat_queue(agent_id))
    return results


async def recover_chat_queues(
    *, limit: int = CHAT_QUEUE_MAX_LIMIT, now_fn: Callable[[], datetime] = now_utc
) -> dict:
    """重启/唤醒收尾后的兜底扫描：有 queued 或过期 claimed 的 agent 逐个尝试推进。

    每个 agent 单独开事务（`DispatchChatQueue`），互不阻塞；单个失败不拖垮整次扫描。
    """
    async with _default_scope_factory() as scope:
        agent_ids = await scope.queue.list_recoverable_agent_ids(
            now=now_fn(), limit=limit
        )
    dispatched = 0
    results: list[dict] = []
    for agent_id in agent_ids:
        try:
            result = await advance_chat_queue(agent_id, try_lock=True)
        except Exception as exc:  # noqa: BLE001 - 扫描兜底必须继续处理其它 agent
            results.append(
                {
                    "agent_id": str(agent_id),
                    "dispatched": False,
                    "reason": "error",
                    "error": {"code": "chat.queue_recover_failed", "message": str(exc)},
                }
            )
            continue
        if result.get("dispatched"):
            dispatched += 1
        results.append(result)
    return {
        "scanned": len(agent_ids),
        "dispatched": dispatched,
        "results": results,
    }
