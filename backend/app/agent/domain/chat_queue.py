"""服务端对话队列领域模型（纯业务，零框架依赖）。

为什么存在：前端 outbox 只在本机 localStorage，换标签页/刷新/服务重启就丢排队语义，
也无法向 listener 证明「已排队但尚未投递」。这里定义持久队列状态机、幂等键、
单条/合并预算规则，供 application 与 infrastructure 共用；不涉及任何 HTTP/ORM。

状态机（只允许这些迁移）::

    queued --claim--> claimed --publish+mark--> sent
      |                  |
      +--cancel--> cancelled   +--error/lease timeout--> failed / queued
      +--dispatch error--> failed --retry--> queued

**不包含** pause / steer / resume：ACP 传输层没有对应分步协议；``claimed`` 只是
dispatcher 发布事件的租约，不表示能打断正在运行的模型循环。

`priority_order` 表示用户点了「立即发送」：它只是**当前轮完成后的优先下一项**，
dispatcher 仍等 agent 无运行中 turn 才领取；多个优先项按提升时间稳定 FIFO，
全部优先项处理完才回到普通 FIFO。不是 ACP pause/steer/resume。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso


class ChatQueueStatus(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    SENT = "sent"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ChatQueueScope(StrEnum):
    DM = "dm"
    ROOM = "room"


class ChatQueueMode(StrEnum):
    ONE_BY_ONE = "one-by-one"
    MERGED = "merged"


#: 终端状态（不会再被 dispatcher 领取）。
TERMINAL_QUEUE_STATUSES = frozenset(
    {ChatQueueStatus.SENT.value, ChatQueueStatus.CANCELLED.value}
)
#: 仍留在队列里等待处理的状态（前端队列面板可见）。
ACTIVE_QUEUE_STATUSES = frozenset(
    {
        ChatQueueStatus.QUEUED.value,
        ChatQueueStatus.CLAIMED.value,
        ChatQueueStatus.FAILED.value,
    }
)
#: 列表接口允许的过滤值。
ALL_QUEUE_STATUSES = frozenset(status.value for status in ChatQueueStatus)

#: 与前端 `MERGED_MESSAGE_OVERHEAD = 40` 对齐的保守预算（`[时间] ` 前缀 + 余量）。
MERGE_MESSAGE_OVERHEAD = 40
MERGE_SEPARATOR = "\n\n"
MERGE_SEPARATOR_COST = len(MERGE_SEPARATOR)
#: claimed 租约：dispatcher 崩溃/服务重启后超过此时间才回收，避免并发双发。
CLAIM_LEASE_SECONDS = 60
#: claimed 被回收/失败超过此次数置 failed，要求人工重试或取消。
MAX_DISPATCH_ATTEMPTS = 3
#: 单 agent 未完成优先项上限：限制连续「立即发送」插队的最坏等待，保证普通队列
#: 不被无限提升项饿死（普通队列顺序与 merged 预算规则不变）。
MAX_PRIORITY_ITEMS_PER_AGENT = 20


class ChatQueueError(Exception):
    """领域层非法迁移（application 会转成 DomainError）。"""


#: 队列交付闸门的阻断码（只描述「为何此刻不能派发」，不是 ACP pause/steer）。
DELIVERY_BLOCKED_MISSING = "agent_missing"
DELIVERY_BLOCKED_DELETED = "agent_deleted"
DELIVERY_BLOCKED_DISABLED = "agent_disabled"
DELIVERY_BLOCKED_PAUSED = "agent_paused"
DELIVERY_BLOCKED_LISTENER_OFFLINE = "listener_offline"
DELIVERY_BLOCKED_BUSY = "busy"


@dataclass(frozen=True)
class ChatQueueAgentState:
    """dispatcher 一次事务内读到的 Agent 交付条件快照。

    在线只是观测（心跳 TTL），不单独构成可投递承诺；真正的 active turn 才算
    ``has_open_work``（未来/退避中的 queued wake 不算当前轮）。
    """

    exists: bool = True
    status: str | None = "active"
    deleted_at: datetime | None = None
    listener_last_seen_at: datetime | None = None
    has_open_work: bool = False


def evaluate_queue_delivery(
    state: ChatQueueAgentState,
    *,
    listener_online: bool,
) -> str | None:
    """返回阻断原因；``None`` 表示此刻允许 dispatcher 认领/派发。

    顺序刻意固定：生命周期终态/暂停优先于在线/忙闲，避免把 paused 报成 busy。
    `held` 是事件来源授权档（用户 human 指令是 full），`autoexec_enabled` 只约束
    held 来源下单，二者都不阻挡人类消息；`auto_level` 已退役仅展示。
    """
    if not state.exists:
        return DELIVERY_BLOCKED_MISSING
    if state.deleted_at is not None:
        return DELIVERY_BLOCKED_DELETED
    if state.status == "disabled":
        return DELIVERY_BLOCKED_DISABLED
    if state.status != "active":
        return DELIVERY_BLOCKED_PAUSED
    if not listener_online:
        return DELIVERY_BLOCKED_LISTENER_OFFLINE
    if state.has_open_work:
        return DELIVERY_BLOCKED_BUSY
    return None


@dataclass(frozen=True)
class ChatQueueItem:
    """一条用户消息对某个 agent 的队列项。"""

    id: int | None
    agent_id: UUID
    scope: str
    idempotency_key: str
    content: str
    payload: dict = field(default_factory=dict)
    queue_mode: str = ChatQueueMode.ONE_BY_ONE.value
    status: str = ChatQueueStatus.QUEUED.value
    room_id: int | None = None
    client_message_id: str | None = None
    chat_message_id: int | None = None
    room_message_id: int | None = None
    attachments: list[dict] = field(default_factory=list)
    batch_id: str | None = None
    dispatch_batch_id: str | None = None
    event_id: int | None = None
    origin: str = "human"
    trace_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    attempts: int = 0
    lease_until: datetime | None = None
    claimed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    sent_at: datetime | None = None
    cancelled_at: datetime | None = None
    #: 乐观并发版本（每次状态/内容/优先级变更 +1；编辑用 CAS）。
    version: int = 0
    #: 已提升项的顺序号（同一 agent 单调递增）；None 表示普通队列项。
    priority_order: int | None = None

    @property
    def can_cancel(self) -> bool:
        return self.status in {
            ChatQueueStatus.QUEUED.value,
            ChatQueueStatus.FAILED.value,
        }

    @property
    def can_retry(self) -> bool:
        return self.status == ChatQueueStatus.FAILED.value

    @property
    def is_priority(self) -> bool:
        return self.priority_order is not None

    @property
    def can_edit(self) -> bool:
        return self.status == ChatQueueStatus.QUEUED.value

    @property
    def can_promote(self) -> bool:
        return (
            self.status == ChatQueueStatus.QUEUED.value
            and self.priority_order is None
        )

    def to_payload(self, *, delivery: dict | None = None) -> dict:
        """API 返回形状（不暴露内部幂等键全文；客户端用自己的 client_message_id）。"""
        payload = {
            "id": self.id,
            "agent_id": str(self.agent_id),
            "scope": self.scope,
            "room_id": self.room_id,
            "status": self.status,
            "mode": self.queue_mode,
            "content": self.content,
            "client_message_id": self.client_message_id,
            "chat_message_id": self.chat_message_id,
            "room_message_id": self.room_message_id,
            "batch_id": self.batch_id,
            "dispatch_batch_id": self.dispatch_batch_id,
            "event_id": self.event_id,
            "origin": self.origin,
            "trace_id": self.trace_id,
            "attachments": self.attachments,
            "error": (
                {"code": self.error_code, "message": self.error_message}
                if self.error_code or self.error_message
                else None
            ),
            "attempts": self.attempts,
            "created_at": to_beijing_iso(self.created_at),
            "updated_at": to_beijing_iso(self.updated_at),
            "sent_at": to_beijing_iso(self.sent_at),
            "cancelled_at": to_beijing_iso(self.cancelled_at),
            "claimed_at": to_beijing_iso(self.claimed_at),
            "version": self.version,
            "priority_order": self.priority_order,
            "is_priority": self.is_priority,
            "can_cancel": self.can_cancel,
            "can_retry": self.can_retry,
            "can_edit": self.can_edit,
            "can_promote": self.can_promote,
        }
        if delivery is not None:
            payload["delivery"] = delivery
        return payload


def merge_message_cost(contents: list[str]) -> int:
    """合并批次保守预算，与前端 `mergedBatchChars` 完全同口径。

    每个 item：正文 Unicode code point 数 + 40（`[时间] ` 前缀等）；相邻消息之间
    再计 2（`\\n\\n` 分隔符）。不依赖 tokenizer，先保证「宁可延后也不超上限」。
    """
    total = 0
    for index, content in enumerate(contents):
        total += len(content) + MERGE_MESSAGE_OVERHEAD
        if index > 0:
            total += MERGE_SEPARATOR_COST
    return total


def render_merged_content(items: list[ChatQueueItem]) -> str:
    """按 `prompt_claim.merged_payload` 同一格式拼接，保留源消息与分隔符。"""
    lines: list[str] = []
    for item in items:
        stamp = to_beijing_iso(item.created_at) or "时间未知"
        lines.append(f"[{stamp}] {item.content}")
    return MERGE_SEPARATOR.join(lines)


def plan_dispatch_group(
    pending: list[ChatQueueItem],
    *,
    max_chars: int,
) -> list[ChatQueueItem]:
    """从队首待处理项规划本次派发组；不修改输入、不静默截断。

    * ``pending`` 只能是同一 agent 的非终态项（按 id 升序）。
    * 队首是 ``failed`` 或 ``claimed`` 时返回空：稳定顺序下不能越过它，也不能
      与正在派发项并发。
    * 只有队首是单聊 ``merged`` 模式才尝试合并后续连续可合并项；其他模式只派
      队首一条。
    * 预算不足时**停止**（绝不截断、绝不跳过队首去找更小的后续消息）；返回已
      经放得下的前缀。调用方保证单条自身不超上限。
    """
    if not pending:
        return []
    first = pending[0]
    if first.status != ChatQueueStatus.QUEUED.value:
        return []
    # 优先项（「立即发送」）永远单条派发、不参与 merged 合并，且排在普通项之前；
    # 多个优先项按 priority_order 稳定 FIFO（list_items 已按该顺序返回）。
    if first.priority_order is not None:
        return [first]
    if not (
        first.scope == ChatQueueScope.DM.value
        and first.queue_mode == ChatQueueMode.MERGED.value
        and first.room_id is None
    ):
        return [first]

    group = [first]
    used = merge_message_cost([first.content])
    for candidate in pending[1:]:
        if candidate.status != ChatQueueStatus.QUEUED.value:
            # 遇到 claimed/failed 说明顺序阻塞；终态不在这条链里（调用方已滤掉）
            break
        if candidate.priority_order is not None:
            # 优先项单独派发，普通 merged 批次不能吞掉它
            break
        if not (
            candidate.scope == ChatQueueScope.DM.value
            and candidate.queue_mode == ChatQueueMode.MERGED.value
            and candidate.room_id is None
            and candidate.agent_id == first.agent_id
        ):
            break
        candidate_cost = (
            len(candidate.content)
            + MERGE_MESSAGE_OVERHEAD
            + MERGE_SEPARATOR_COST
        )
        if used + candidate_cost > max_chars:
            break
        if len(render_merged_content([*group, candidate])) > max_chars:
            break
        group.append(candidate)
        used += candidate_cost
    return group


def ensure_transition(item: ChatQueueItem, target: str) -> None:
    """单条队列项的迁移守卫（infrastructure 条件更新之外的最后一道业务校验）。"""
    allowed: dict[str, frozenset[str]] = {
        ChatQueueStatus.QUEUED.value: frozenset(
            {
                ChatQueueStatus.CLAIMED.value,
                ChatQueueStatus.FAILED.value,
                ChatQueueStatus.CANCELLED.value,
            }
        ),
        ChatQueueStatus.CLAIMED.value: frozenset(
            {
                ChatQueueStatus.SENT.value,
                ChatQueueStatus.QUEUED.value,
                ChatQueueStatus.FAILED.value,
            }
        ),
        ChatQueueStatus.FAILED.value: frozenset(
            {ChatQueueStatus.QUEUED.value, ChatQueueStatus.CANCELLED.value}
        ),
        ChatQueueStatus.SENT.value: frozenset(),
        ChatQueueStatus.CANCELLED.value: frozenset(),
    }
    if target not in allowed.get(item.status, frozenset()):
        raise ChatQueueError(f"非法队列迁移: {item.status} -> {target}")


def dm_idempotency_key(agent_id: UUID, client_message_id: str | None, message_id: int) -> str:
    """单聊幂等键：有 client_message_id 用业务键，没有退化为服务端消息 id。"""
    if client_message_id:
        return f"dm:{agent_id}:{client_message_id}"
    return f"dm:{agent_id}:message:{message_id}"


def room_idempotency_key(
    room_id: int,
    agent_id: UUID,
    client_message_id: str | None,
    room_message_id: int,
) -> str:
    if client_message_id:
        return f"room:{room_id}:{agent_id}:{client_message_id}"
    return f"room:{room_id}:{agent_id}:message:{room_message_id}"
