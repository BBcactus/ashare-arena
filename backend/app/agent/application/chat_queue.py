"""服务端对话队列用例：入队幂等、稳定派发、取消/重试、重启可恢复。

边界（必读）：这里实现的是**持久排队 + 当前轮取消（复用既有 CANCEL）**，
不是 pause/steer/resume。ACP 传输层只支持整轮 `session/cancel`，没有暂停当前模型
循环并在插话后恢复原任务的协议；因此本模块绝不向运行中的同一 ACP session 并发
写第二个 `session/prompt`，队列项只会在 agent 无未收尾 wake/run 时派发一条
`human.directive`。前端文案必须区分「已排队，等当前轮完成」与「停止当前轮」。
"""
from __future__ import annotations

import logging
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
    MAX_PRIORITY_ITEMS_PER_AGENT,
    ChatQueueAgentState,
    ChatQueueItem,
    ChatQueueMode,
    ChatQueueScope,
    ChatQueueStatus,
    dm_idempotency_key,
    evaluate_queue_delivery,
    plan_dispatch_group,
    render_merged_content,
)
from app.agent.domain.models import ChatRole
from app.agent.domain.ports import (
    AgentRepositoryPort,
    ChatQueueRepositoryPort,
    RoomRepositoryPort,
)
from app.identity.application.presence import is_online
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import (
    Conflict,
    DomainError,
    InvalidArgument,
    NotFound,
)
from app.shared.kernel.time import now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

CHAT_QUEUE_DEFAULT_LIMIT = 50
CHAT_QUEUE_MAX_LIMIT = 200


def queue_delivery_payload(state: ChatQueueAgentState, *, now: datetime) -> dict:
    """队列项的可投递判定（与 dispatcher 同一闸门，不让前端凭 online 猜）。"""
    reason = evaluate_queue_delivery(
        state,
        listener_online=is_online(state.listener_last_seen_at, now=now),
    )
    return {"deliverable": reason is None, "blocked_reason": reason}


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
    message_id = _source_message_id(representative)
    payload: dict = dict(representative.payload)
    payload.update(
        {
            "target_agent_id": agent_id,
            "message_id": message_id,
            "content": content,
            "batch_id": representative.batch_id,
            "client_message_id": representative.client_message_id,
            # 队列派发标记：发布侧据此不做同类 pending-wake 合并（队列自己管串行/合并）
            "queue_dispatched": True,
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
        now_fn: Callable[[], datetime] = now_utc,
    ) -> None:
        self.scope_factory = scope_factory or _default_scope_factory
        self.now_fn = now_fn

    async def execute(self, agent_id: UUID, *, try_lock: bool = False) -> dict:
        claimed_ids: list[int] | None = None
        try:
            async with self.scope_factory() as scope:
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
                # 时钟必须在拿到锁之后取：先取时钟再等锁时，先派发者在它的事务里新建的
                # wake（`run_after` = 它取到的较晚 now）会晚于后者手里的旧 now，
                # `agent_has_open_work` 判不出 busy，两个 dispatcher 各派发一条。
                now = self.now_fn()
                await scope.queue.expire_claims(
                    agent_id, now=now, max_attempts=MAX_DISPATCH_ATTEMPTS
                )
                state = await scope.queue.agent_delivery_state(agent_id, now=now)
                blocked = evaluate_queue_delivery(
                    state,
                    listener_online=is_online(state.listener_last_seen_at, now=now),
                )
                if blocked is not None:
                    # busy 保持既有 reason 值；paused/offline/disabled/deleted 如实回报，
                    # 不领取、不建事件、不消费队列项，等条件恢复后由生命周期触发再推进。
                    return {
                        "agent_id": str(agent_id),
                        "dispatched": False,
                        "reason": blocked,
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
                group = plan_dispatch_group(pending)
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
                    # list 与 claim 之间可能有队列项被取消（取消 SQL 只改 queued/failed、
                    # 不取 agent 锁：撤回路径见 docs/chat-ui.md:288，直接取消的
                    # CancelChatQueueItem.execute 同样不取锁）。正常退出 scope 会 commit，
                    # 不能把已 claim 的行留在 claimed 而无 sent/事件，也不能原样抛未分类异常。
                    # 方案：收缩到「真的领到」的子集并立即派发；子集为空时本分支不写事件、
                    # 不写队列项（同一 scope 前段 expire_claims 对过期租约的回收照常随提交生效）。
                    claimed_ids_in_group = {row.id for row in claimed}
                    group = [
                        item
                        for item in group
                        if item.id is not None and item.id in claimed_ids_in_group
                    ]
                    if not group:
                        return {
                            "agent_id": str(agent_id),
                            "dispatched": False,
                            "reason": "claim_conflict",
                        }
                    ids = [item.id for item in group if item.id is not None]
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
                    # 事务内持有 agent 锁时，claimed 项只能由本派发者、同锁派发者或
                    # expire_claims 改动；后两者都拿锁，故这条实际不可达。保留异常让
                    # scope 回滚（claimed 自动退回 queued），不静默吞。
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
                    if try_lock:
                        got = await scope.queue.try_lock_agent(agent_id)
                    else:
                        # 阻塞锁返回 None：拿到锁本身即成功，不用 `or True` 之类的取值技巧。
                        await scope.queue.lock_agent(agent_id)
                        got = True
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
    def __init__(
        self,
        queue: ChatQueueRepositoryPort,
        *,
        now_fn: Callable[[], datetime] = now_utc,
    ) -> None:
        self.queue = queue
        self.now_fn = now_fn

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
        now = self.now_fn()
        deliveries: dict[UUID, dict] = {}
        for item in items:
            if item.agent_id not in deliveries:
                state = await self.queue.agent_delivery_state(item.agent_id, now=now)
                deliveries[item.agent_id] = queue_delivery_payload(state, now=now)
        return {
            "items": [
                item.to_payload(delivery=deliveries[item.agent_id]) for item in items
            ],
            "count": len(items),
        }


class CancelChatQueueItem:
    def __init__(self, queue: ChatQueueRepositoryPort, *, now_fn: Callable[[], datetime] = now_utc) -> None:
        self.queue = queue
        self.now_fn = now_fn

    async def execute(
        self,
        item_id: int,
        *,
        agent_id: UUID | None = None,
        room_id: int | None = None,
        scope: str | None = None,
    ) -> dict:
        item = await self.queue.get_item(item_id)
        if item is None or (agent_id is not None and item.agent_id != agent_id):
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if scope is not None and item.scope != scope:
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
            if latest is not None and latest.status == ChatQueueStatus.SENT.value:
                raise Conflict("消息已发送，不能取消", code="chat.queue_already_sent")
            if latest is not None and latest.status == ChatQueueStatus.CLAIMED.value:
                raise Conflict("消息正在派发，不能取消", code="chat.queue_in_progress")
            raise Conflict("队列状态已变化，无法取消", code="chat.queue_state_changed")
        return {"item": updated.to_payload(), "cancelled": True}


class RetryChatQueueItem:
    def __init__(self, queue: ChatQueueRepositoryPort, *, now_fn: Callable[[], datetime] = now_utc) -> None:
        self.queue = queue
        self.now_fn = now_fn

    async def execute(
        self,
        item_id: int,
        *,
        agent_id: UUID | None = None,
        room_id: int | None = None,
        scope: str | None = None,
    ) -> dict:
        item = await self.queue.get_item(item_id)
        if item is None or (agent_id is not None and item.agent_id != agent_id):
            raise NotFound("队列项不存在", code="chat.queue_not_found")
        if scope is not None and item.scope != scope:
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


def _ensure_owned_item(
    item: ChatQueueItem | None,
    *,
    agent_id: UUID | None,
    room_id: int | None,
    scope: str | None = None,
) -> ChatQueueItem:
    if (
        item is None
        or (agent_id is not None and item.agent_id != agent_id)
        or (scope is not None and item.scope != scope)
    ):
        raise NotFound("队列项不存在", code="chat.queue_not_found")
    if room_id is not None and item.room_id != room_id:
        raise NotFound("队列项不存在", code="chat.queue_not_found")
    return item


def _raise_not_queued_conflict(item: ChatQueueItem, *, action: str) -> None:
    if item.status == ChatQueueStatus.CANCELLED.value:
        raise Conflict(f"消息已取消，不能{action}", code="chat.queue_cancelled")
    if item.status == ChatQueueStatus.SENT.value:
        raise Conflict(f"消息已发送，不能{action}", code="chat.queue_already_sent")
    if item.status == ChatQueueStatus.CLAIMED.value:
        raise Conflict(f"消息正在派发，不能{action}", code="chat.queue_in_progress")
    if item.status == ChatQueueStatus.FAILED.value:
        raise Conflict(
            f"发送失败的队列项不能{action}，请先重试或移除",
            code="chat.queue_not_queued",
        )
    raise Conflict(f"队列状态已变化，不能{action}", code="chat.queue_state_changed")


class EditChatQueueItem:
    """编辑一条仍在排队的消息正文（仅 queued；附件与幂等键保持不变）。

    - 并发保护：先拿 agent 事务锁（与 dispatcher 的 claim 同一把锁），再用
      `status=queued AND version=expected_version` 条件更新；与 claim/另一编辑/
      取消竞争失败均返回 409 并让调用方刷新，不会悄悄覆盖已派发项。
    - 同步更新单聊/群聊的源消息正文，避免历史里残留旧文本或生成第二条草稿。
    - 附件不支持在编辑里增删：原附件列表原样保留；只有附件时正文落占位符。
    """

    def __init__(
        self,
        queue: ChatQueueRepositoryPort,
        *,
        chat_repo: AgentRepositoryPort | None = None,
        room_repo: RoomRepositoryPort | None = None,
        now_fn: Callable[[], datetime] = now_utc,
    ) -> None:
        self.queue = queue
        self.chat_repo = chat_repo
        self.room_repo = room_repo
        self.now_fn = now_fn

    async def execute(
        self,
        item_id: int,
        *,
        content: str,
        expected_version: int,
        agent_id: UUID | None = None,
        room_id: int | None = None,
        scope: str | None = None,
    ) -> dict:
        initial = _ensure_owned_item(
            await self.queue.get_item(item_id),
            agent_id=agent_id,
            room_id=room_id,
            scope=scope,
        )
        if initial.status != ChatQueueStatus.QUEUED.value:
            _raise_not_queued_conflict(initial, action="编辑")
        await self.queue.lock_agent(initial.agent_id)
        item = _ensure_owned_item(
            await self.queue.get_item(item_id),
            agent_id=agent_id,
            room_id=room_id,
            scope=scope,
        )
        if item.status != ChatQueueStatus.QUEUED.value:
            _raise_not_queued_conflict(item, action="编辑")
        if item.version != expected_version:
            raise Conflict(
                "队列项已被修改，请刷新后重试",
                code="chat.queue_version_conflict",
            )

        text = (content or "").strip()
        if text.startswith("/"):
            raise InvalidArgument(
                "斜杠指令不走消息通道，请使用 /new 或 /resume",
                code="chat.command_not_message",
            )
        if text:
            ensure_plain_text(text, field="指令")
        elif item.attachments:
            text = ATTACHMENT_PLACEHOLDER
        else:
            raise InvalidArgument("指令不能为空")

        now = self.now_fn()
        updated = await self.queue.update_queued_content(
            item_id, content=text, expected_version=expected_version, now=now
        )
        if updated is None:
            latest = _ensure_owned_item(
                await self.queue.get_item(item_id),
                agent_id=agent_id,
                room_id=room_id,
                scope=scope,
            )
            if latest.status != ChatQueueStatus.QUEUED.value:
                _raise_not_queued_conflict(latest, action="编辑")
            if latest.version != expected_version:
                raise Conflict(
                    "队列项已被修改，请刷新后重试",
                    code="chat.queue_version_conflict",
                )
            raise Conflict("队列状态已变化，请刷新后重试", code="chat.queue_state_changed")

        if item.scope == ChatQueueScope.ROOM.value:
            if self.room_repo is None or item.room_id is None or item.room_message_id is None:
                raise RuntimeError("room queue edit requires room repository and source message")
            touched = await self.room_repo.update_message_content(
                room_id=item.room_id, message_id=item.room_message_id, content=text
            )
        else:
            if self.chat_repo is None or item.chat_message_id is None:
                raise RuntimeError("dm queue edit requires chat repository and source message")
            touched = await self.chat_repo.update_chat_message_content(
                agent_id=item.agent_id, message_id=item.chat_message_id, content=text
            )
        if not touched:
            raise Conflict(
                "原消息不存在或不可编辑，请刷新后重试",
                code="chat.queue_state_changed",
            )
        return {
            "item": updated.to_payload(),
            "edited": True,
            "attachments_kept": len(updated.attachments or []),
        }


class PromoteChatQueueItem:
    """把 queued 项提升为「当前轮结束后的优先下一项」（不是 pause/steer/resume）。

    仅改持久队列的领取顺序：不打断正在运行的 model/tool turn，不并发同一 ACP
    session。多提升项按 priority_order 稳定 FIFO；重复提升同项幂等返回
    `promoted=False, reason=already_priority`。未完成优先项达到
    `MAX_PRIORITY_ITEMS_PER_AGENT` 时拒绝（避免无限插队饿死普通队列）。
    """

    def __init__(
        self,
        queue: ChatQueueRepositoryPort,
        *,
        now_fn: Callable[[], datetime] = now_utc,
    ) -> None:
        self.queue = queue
        self.now_fn = now_fn

    async def execute(
        self,
        item_id: int,
        *,
        expected_version: int | None = None,
        agent_id: UUID | None = None,
        room_id: int | None = None,
        scope: str | None = None,
    ) -> dict:
        initial = _ensure_owned_item(
            await self.queue.get_item(item_id),
            agent_id=agent_id,
            room_id=room_id,
            scope=scope,
        )
        if initial.status != ChatQueueStatus.QUEUED.value:
            _raise_not_queued_conflict(initial, action="立即发送")
        if initial.priority_order is not None:
            return {
                "item": initial.to_payload(),
                "promoted": False,
                "reason": "already_priority",
                "priority_order": initial.priority_order,
            }
        if expected_version is not None and initial.version != expected_version:
            raise Conflict(
                "队列项已被修改，请刷新后重试",
                code="chat.queue_version_conflict",
            )
        await self.queue.lock_agent(initial.agent_id)
        item = _ensure_owned_item(
            await self.queue.get_item(item_id),
            agent_id=agent_id,
            room_id=room_id,
            scope=scope,
        )
        if item.status != ChatQueueStatus.QUEUED.value:
            _raise_not_queued_conflict(item, action="立即发送")
        if item.priority_order is not None:
            return {
                "item": item.to_payload(),
                "promoted": False,
                "reason": "already_priority",
                "priority_order": item.priority_order,
            }
        if expected_version is not None and item.version != expected_version:
            raise Conflict(
                "队列项已被修改，请刷新后重试",
                code="chat.queue_version_conflict",
            )
        open_priority = await self.queue.count_open_priority_items(item.agent_id)
        if open_priority >= MAX_PRIORITY_ITEMS_PER_AGENT:
            raise Conflict(
                f"优先消息最多同时 {MAX_PRIORITY_ITEMS_PER_AGENT} 条，请等待部分完成后再试",
                code="chat.queue_priority_limit",
            )
        updated = await self.queue.promote_item(
            item_id,
            agent_id=item.agent_id,
            expected_version=item.version,
            now=self.now_fn(),
        )
        if updated is None:
            latest = _ensure_owned_item(
                await self.queue.get_item(item_id),
                agent_id=agent_id,
                room_id=room_id,
                scope=scope,
            )
            if latest.status != ChatQueueStatus.QUEUED.value:
                _raise_not_queued_conflict(latest, action="立即发送")
            if latest.priority_order is not None:
                return {
                    "item": latest.to_payload(),
                    "promoted": False,
                    "reason": "already_priority",
                    "priority_order": latest.priority_order,
                }
            raise Conflict(
                "队列项已被修改，请刷新后重试",
                code="chat.queue_version_conflict",
            )
        return {
            "item": updated.to_payload(),
            "promoted": True,
            "priority_order": updated.priority_order,
        }


async def advance_chat_queue(agent_id: UUID, *, try_lock: bool = False) -> dict:
    """便捷入口：路由在入队/取消/重试/轮询后调用一次派发。

    `try_lock=True` 供 wake.done / 调度兜底使用：锁被占用立即返回 `lock_busy`，
    绝不阻塞请求或事件循环；下一轮 3s 扫描会重试。
    """
    return await DispatchChatQueue().execute(agent_id, try_lock=try_lock)


async def advance_chat_queue_after_lifecycle(
    agent_id: UUID, *, try_lock: bool = True
) -> dict | None:
    """生命周期事件（心跳上线、暂停恢复、唤醒终态/回收）后的主动推进尝试。

    失败只记日志，不反噬主请求（如 wake.done 已落库/心跳已写）；3s 恢复扫描兜底。
    """
    try:
        return await advance_chat_queue(agent_id, try_lock=try_lock)
    except Exception:
        logger.exception("生命周期后推进对话队列失败 agent_id=%s", agent_id)
        return None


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
