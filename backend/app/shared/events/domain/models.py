"""事件中枢领域模型（`docs/event-catalog.md`、`docs/agent-bridge.md` §4）。

事件中枢是平台 ↔ agent 的唯一通信通道，因此模型全部是**不可变事实**：
- `NewEvent` 是待发布事件（还没有 id）；
- `EventRecord` 是落库后的事件（带 id / created_at）；
- `WakeItem` 是一次「唤醒某人」的队列项（一个事件可唤醒多个 agent）；
- `RunRecord` 是一次唤醒的运行账。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any


class Severity(IntEnum):
    """事件优先级：0=P0 立即唤醒 / 1=P1 / 2=P2 合并后唤醒。"""

    P0 = 0
    P1 = 1
    P2 = 2


class WakeStatus(StrEnum):
    """唤醒队列状态机：queued → claimed → running → done / dead / coalesced。

    `discarded` 是后台人工丢弃死信后的终态（`docs/admin-console.md` §3.6）：它不是
    agent 的失败，而是「看过、决定不再投」的人工结论，所以与 `dead` 分开而不是复用。
    """

    QUEUED = "queued"
    CLAIMED = "claimed"
    RUNNING = "running"
    DONE = "done"
    DEAD = "dead"
    COALESCED = "coalesced"
    DISCARDED = "discarded"


class RunState(StrEnum):
    """一次唤醒的运行状态。"""

    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"
    TIMEOUT = "timeout"


class WakeOutcome(StrEnum):
    """`wake.done` 的产出：真的主动 / 空转 / 被阻塞。"""

    ACTED = "acted"
    NOOP = "noop"
    BLOCKED = "blocked"


class AccessLevel(StrEnum):
    """一次唤醒的授权级别（`docs/agent-listener.md` §6）。

    来源是当次授权，`auto_level` 是常设授权，两者取交集；held 来源即使 L2 也不能开仓。
    """

    FULL = "full"
    HELD = "held"


#: owner 直连（人工对话、owner 通道）——当次即 full
_FULL_ORIGIN_PREFIXES = ("human:", "owner", "chat:")


def access_for_origin(origin: str) -> AccessLevel:
    """唤醒来源决定当次权限：owner 显式指令 full，平台自动事件 held。"""
    text = (origin or "").strip().lower()
    if text.startswith(_FULL_ORIGIN_PREFIXES):
        return AccessLevel.FULL
    return AccessLevel.HELD


@dataclass(frozen=True, slots=True)
class NewEvent:
    """待发布事件。`as_of` 必须是事实时点，禁止拿 now() 冒充。"""

    type: str
    subject_type: str
    subject_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str = ""
    origin: str = "rule"  # rule | agent:{id} | human | scheduler
    # 不传则按 `catalog.severity_of(type)` 兜底——**不能默认 P2**，
    # 否则 P0 事件会被当 P2 合并掉（调用方漏传是常见情况）。
    severity: int | None = None
    trace_id: str = ""
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class EventRecord:
    """落库后的事件（append-only）。"""

    id: int
    type: str
    severity: int
    subject_type: str
    subject_id: str
    payload: dict[str, Any]
    dedupe_key: str
    origin: str
    trace_id: str
    as_of: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class WakePolicyRecord:
    """agent 的订阅声明（`wake_policy` 行）。"""

    agent_id: int
    subscribe_on: list[str]
    subscribe_where: dict[str, Any]
    priority: int
    budget: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WakeItem:
    """唤醒队列项。"""

    id: int
    agent_id: int
    event_id: int
    priority: int
    status: str
    attempts: int
    run_after: datetime | None
    claimed_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class OrphanWakes:
    """孤儿唤醒项的只读盘点：agent 行已经不存在的 `wake_queue` 行。

    「不存在」以 `agent` 表有没有这行为准，**不看 `status='disabled'`**——软删的
    agent 行还在，它的唤醒仍可能被 listener 认领后自己发现「agent 已删」再走
    `agent.deleted` 流程；只有行真的没了才是孤儿。
    """

    total: int
    by_status: dict[str, int]
    agent_ids: list[int]


@dataclass(frozen=True, slots=True)
class RunRecord:
    """一次唤醒的运行账（`run_record` 行）。"""

    id: int
    agent_id: int
    session_id: str
    state: str
    outcome: str | None
    token_used: int
    started_at: datetime
    ended_at: datetime | None
    origin: str = ""
    access: str = AccessLevel.HELD.value


@dataclass(frozen=True, slots=True)
class Subscriber:
    """订阅匹配结果：谁对这条事件感兴趣、用什么优先级。"""

    agent_id: int
    priority: int
    budget: dict[str, Any]


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    """发布回执：幂等与投递结果。"""

    event: EventRecord
    created: bool
    woken_agents: list[int]
    skipped_agents: list[int]
