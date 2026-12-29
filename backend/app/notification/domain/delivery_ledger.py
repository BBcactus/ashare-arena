"""投递账本的只读模型与状态词表（设计 §1.6 / §6.1 投递 tab）。

`event_delivery` 属 `shared/events` 域（状态机与认领逻辑在
`shared/events/infrastructure/sql_store.py`）。本模块只承载管理面需要的
**只读快照**与「哪些状态可以重投」这一条判断，不复制状态机，也不碰发送协议。

状态五态：`produced → delivered → claimed → consumed → acked`；旁路两态
`skipped`（出站闸门拒绝，`gate` 记原因）与 `failed`（重试耗尽，`outcome=expired`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

#: 账本里可能出现、管理端可据此过滤的状态。顺序即状态机推进顺序。
DELIVERY_STATUSES: tuple[str, ...] = (
    "produced",
    "delivered",
    "claimed",
    "consumed",
    "acked",
    "skipped",
    "failed",
)

#: 只有「投递没成功且已停手」的行才允许手动重投。`skipped` 是闸门拒绝、
#: `failed` 是重试耗尽——两者都不会自己再动，重投等于把行放回 `delivered`。
RETRYABLE_STATUSES: frozenset[str] = frozenset({"failed", "skipped"})

#: 重投后写回的状态：dispatcher 轮询的就是 `delivered` 且到期的行。
RETRY_RESET_STATUS = "delivered"

#: `consumer_kind` 的全部取值。`feishu` / `wecom` 是外部 IM 渠道，
#: 其余是平台内部消费者（控制台会话、站内通知）。
DELIVERY_CONSUMER_KINDS: tuple[str, ...] = (
    "feishu",
    "wecom",
    "user",
    "room",
    "notification",
)


@dataclass(slots=True)
class ChannelDelivery:
    """一条投递账本行的只读快照。

    `event_type` / `subject_type` / `subject_id` 从 `event` 表左连接带出，
    让管理端能直接看出「这条投递是哪条事件派生的」，而不用再点进事件中心。
    """

    id: int
    event_id: int
    consumer_kind: str
    consumer_id: str
    mode: str
    status: str
    attempts: int
    max_attempts: int
    event_type: str | None = None
    subject_type: str | None = None
    subject_id: str | None = None
    gate: str | None = None
    outcome: str | None = None
    next_attempt_at: datetime | None = None
    external_ref: str | None = None
    last_error: str | None = None
    delivered_at: datetime | None = None
    claimed_at: datetime | None = None
    consumed_at: datetime | None = None
    acked_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def retryable(self) -> bool:
        """能否手动重投：只有失败与闸门跳过两种终态可以。"""
        return self.status in RETRYABLE_STATUSES
