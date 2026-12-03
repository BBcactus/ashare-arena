"""后台事件管理的领域口径（`docs/admin-console.md` §3.6）。

后台对事件中枢只做三件事：**看**（检索/详情/投递聚合）、**重投**（重放 / 死信）、
**手工发一条**（P0/P1）。因此这里的规则都是「读视图 + 状态迁移」，没有新表、没有新语义：

- 投递分档：pending（还没被吃掉）/ delivered（**已收尾**，done 或被合并）/ skipped
  （认领时被预算闸挡下，从未真正跑过）/ failed（重试耗尽进死信）；
- 死信丢弃是**状态迁移**（dead → discarded）而不是删行——事件流 append-only；
- 手动发事件只放行 P0/P1：P2 是「合并后再唤醒」的噪音级事件，人工制造它没有意义。
"""
from __future__ import annotations

from collections.abc import Iterable

from app.shared.events.domain.models import WakeItem, WakeStatus
from app.shared.kernel.errors import InvalidArgument

# 审计动作（`docs/observability.md`：写操作一律 append-only 落审计）
AUDIT_REPLAY_ACTION = "event.replay"
AUDIT_DLQ_REQUEUE_ACTION = "event.dlq_requeue"
AUDIT_DLQ_DISCARD_ACTION = "event.dlq_discard"
AUDIT_PUBLISH_ACTION = "event.publish"

AUDIT_SUBJECT_EVENT = "event"
AUDIT_SUBJECT_WAKE = "wake_queue"

# 手动发事件只允许 P0/P1（`docs/admin-console.md` §3.6）
MANUAL_PUBLISH_SEVERITIES = frozenset({0, 1})
MAX_DISCARD_REASON_LENGTH = 200

# 投递状态聚合：一档只属于一个状态（+ discarded / unknown）
PENDING_STATUSES = frozenset(
    {WakeStatus.QUEUED.value, WakeStatus.CLAIMED.value, WakeStatus.RUNNING.value}
)
#: `delivered` 的界面语义是「已收尾」：跑完了或被合并掉了，不是「刚投出去」。
DELIVERED_STATUSES = frozenset({WakeStatus.DONE.value, WakeStatus.COALESCED.value})
#: 认领时被预算闸挡下：有唤醒项但从未执行，既不是 pending 也不是 failed。
SKIPPED_STATUSES = frozenset({WakeStatus.SKIPPED.value})
FAILED_STATUSES = frozenset({WakeStatus.DEAD.value})

_BUCKETS: dict[str, str] = {
    **{status: "pending" for status in PENDING_STATUSES},
    **{status: "delivered" for status in DELIVERED_STATUSES},
    **{status: "skipped" for status in SKIPPED_STATUSES},
    **{status: "failed" for status in FAILED_STATUSES},
    WakeStatus.DISCARDED.value: "discarded",
}

DELIVERY_KEYS = ("pending", "delivered", "skipped", "failed", "discarded", "unknown")


def delivery_summary(wakes: Iterable[WakeItem]) -> dict[str, int]:
    """一条事件（或一批）的投递状态分布。`total` 与四档并存，前端直接当数字用。

    未登记的新状态落进 `unknown` 而不是硬塞进三档之一——把「没见过的状态」算成
    `pending` 会让后台看起来一切正常，这是最坏的失败模式。
    """
    summary = {key: 0 for key in DELIVERY_KEYS}
    total = 0
    for wake in wakes:
        total += 1
        summary[_BUCKETS.get(wake.status, "unknown")] += 1
    summary["total"] = total
    return summary


def ensure_manual_severity(severity: int | None) -> int:
    """手动发事件的 severity 只允许 P0/P1；未给按 P0 处理（人工发的默认要立刻被看到）。"""
    if severity is None:
        return 0
    if int(severity) not in MANUAL_PUBLISH_SEVERITIES:
        raise InvalidArgument(
            "手动发事件只允许 P0/P1（P2 是合并级噪音，人工制造无意义）",
            code="event.severity_not_allowed",
            detail={"severity": int(severity), "allowed": sorted(MANUAL_PUBLISH_SEVERITIES)},
        )
    return int(severity)


def clean_discard_reason(reason: str | None) -> str:
    """丢弃死信必须写清原因：下次有人问「这条为什么没投」时，只有它答得上来。"""
    text = (reason or "").strip()
    if not text:
        raise InvalidArgument(
            "丢弃死信必须填写原因", code="event.discard_reason_required"
        )
    if len(text) > MAX_DISCARD_REASON_LENGTH:
        raise InvalidArgument(
            f"原因最多 {MAX_DISCARD_REASON_LENGTH} 字",
            code="event.discard_reason_too_long",
            detail={"length": len(text), "max": MAX_DISCARD_REASON_LENGTH},
        )
    return text
