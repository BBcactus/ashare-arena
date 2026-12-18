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
from uuid import UUID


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
    #: 认领时被预算闸挡掉的唤醒（item 111）：不是失败、也不是人工结论，是「今天额度用完了」。
    #: 与 `dead` 分开是为了让「预算拒绝」在统计上可数，不被算进失败率。
    SKIPPED = "skipped"


class RunState(StrEnum):
    """一次唤醒的运行状态。"""

    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"
    TIMEOUT = "timeout"


class WakeOutcome(StrEnum):
    """`wake.done` 的产出：真的主动 / 空转 / 被阻塞 / 跑到半途（超时）。

    `partial` 是 item 111 / S3 新增：深度研究一轮跑不完是**正常结果**，不能报
    `blocked`（那是「被挡下，没干活」，会污染失败率与排查口径）。listener 在
    CLI 墙钟超时后带 checkpoint 报它；平台照常关账，续跑由 listener 自己发起
    （最多 1 次），账目上表现为同一 wake 的多条 run。
    """

    ACTED = "acted"
    NOOP = "noop"
    BLOCKED = "blocked"
    PARTIAL = "partial"


class AccessLevel(StrEnum):
    """一次唤醒的授权级别（`docs/agent-listener.md` §6）。

    来源是当次授权：`held` = 平台唤醒，`full` = owner 指令。item 478/480 起两者下单同权，
    区别只在 `held` 要过 `autoexec_enabled` 总开关（见 `trading/application/autoexec_gate.py`）。
    """

    FULL = "full"
    HELD = "held"


#: owner 直连（人工对话、owner 通道）——当次即 full。
#: `feishu:` 是同一性质的「人发起的指令」，只是经入站适配器进来（S2）；
#: 它作为 FULL 前缀是一条**安全边界**：全仓只有
#: `app/notification/domain/channels.py::feishu_origin()` 允许构造这个字符串，
#: `backend/tests/test_feishu_inbound.py` 用字面量扫描兜住（设计 §3.3）。
_FULL_ORIGIN_PREFIXES = ("human:", "owner", "chat:", "feishu:")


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
class NewDelivery:
    """待写入投递账本的一行（`event_delivery`，设计 §4.4）。

    只描述「这条事件该给谁」；`id` / `delivered_at` / `updated_at` 由库补。
    内部通道（user/room/notification）规划时就是终态 `acked`，SQL 层会补
    `consumed_at=acked_at=now`；外部通道（feishu/webhook）由 dispatcher 推进状态机。
    """

    event_id: int
    consumer_kind: str
    consumer_id: str
    mode: str
    status: str
    payload: dict[str, Any] = field(default_factory=dict)
    pattern: str | None = None
    gate: str | None = None
    outcome: str | None = None
    external_ref: str | None = None
    attempts: int = 0
    max_attempts: int = 5
    wake_id: int | None = None
    run_id: int | None = None


@dataclass(frozen=True, slots=True)
class DeliveryItem:
    """dispatcher 认领到的一行待投递账本（`event_delivery`，设计 §4.5）。

    `attempts` 是**本次认领之后**的值（认领时原子 +1），退避曲线按它取档。
    `payload` 是规划时冻结的快照，dispatcher 不再回查事件表。
    """

    id: int
    event_id: int
    consumer_kind: str
    consumer_id: str
    mode: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


@dataclass(frozen=True, slots=True)
class DeliveryRecord:
    """投递账本的一行事实（`event_delivery`，设计 §4.4）。

    与 `NewDelivery`（待写入）相对：这里带 `id` 与各时点，读接口直接用。
    `consumer_kind=agent` 行由 `wake_queue` 镜像而来（item 425），`wake_id` 是两表
    的 join key；`status` 走 delivered → claimed → acked 五态。
    """

    id: int
    event_id: int
    consumer_kind: str
    consumer_id: str
    mode: str
    status: str
    payload: dict[str, Any]
    attempts: int
    gate: str | None = None
    external_ref: str | None = None
    last_error: str | None = None
    wake_id: int | None = None
    run_id: int | None = None
    delivered_at: datetime | None = None
    claimed_at: datetime | None = None
    consumed_at: datetime | None = None
    acked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WakePolicyRecord:
    """agent 的订阅声明（`wake_policy` 行）。"""

    agent_id: UUID
    subscribe_on: list[str]
    subscribe_where: dict[str, Any]
    priority: int
    budget: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WakeItem:
    """唤醒队列项。"""

    id: int
    agent_id: UUID
    event_id: int
    priority: int
    status: str
    attempts: int
    run_after: datetime | None
    claimed_at: datetime | None
    created_at: datetime
    item_receipts: bool = False


@dataclass(frozen=True, slots=True)
class RunRecord:
    """一次唤醒的运行账（`run_record` 行）。"""

    id: int
    agent_id: UUID
    session_id: str
    state: str
    outcome: str | None
    token_used: int
    started_at: datetime
    ended_at: datetime | None
    #: 失败原因（failed 时由 `FailWake` 落，timeout 时由 `ReapTimeouts` 落判据）。
    #: 契约只要求「事后可查」，不要拿它当错误码用。
    failure_reason: str | None = None
    origin: str = ""
    access: str = AccessLevel.HELD.value
    #: listener 最近一次自报「这个 run 还在跑」的时间（存活判定，见 `ReapTimeouts`）
    last_heartbeat_at: datetime | None = None
    #: 这一轮有没有真拿到 CLI 自报的 usage（False = 未计量，**不等于消耗 0**）
    token_measured: bool = False
    token_input: int = 0
    token_output: int = 0
    token_cache_read: int = 0
    token_cache_write: int = 0
    #: 计入预算的分子（计量值，或未计量时按每次估算记账；见 domain/budget.py）
    token_billed: int = 0
    #: 心跳自报的进行中累计 token（进度展示；收尾后以 token_* 为准，不参与预算）
    token_live: int = 0
    usage_source: str = ""
    #: ACP 实报的上下文窗口（used/size）与来源/观测时间；None = 未提供
    context_used: int | None = None
    context_size: int | None = None
    context_source: str | None = None
    context_updated_at: datetime | None = None
    #: 群聊轮次的房间号（从 `human.directive` 载荷带下来，单 room 日限额靠它汇总）
    room_id: int | None = None
    #: 认领时对应的事件 id；承诺履约靠它把 run 钉到「这一次」触发，旧行为 None。
    trigger_event_id: int | None = None


@dataclass(frozen=True, slots=True)
class Subscriber:
    """订阅匹配结果：谁对这条事件感兴趣、用什么优先级。"""

    agent_id: UUID
    priority: int
    budget: dict[str, Any]


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    """发布回执：幂等与投递结果。

    `skipped_reasons` 与 `skipped_agents` 一一对应（agent_id → 原因码），原因是
    **可执行的诊断口径**：`quiet_hours` / `token_budget` / `wake_budget` 是预算类，
    `reflow` / `scoped_out` / `coalesced` / `enqueue_conflict` 是投递类。运维看到
    「事件有了，没人被唤醒」时先看这里，再去翻日志（同一个原因也会打一条 info）。
    """

    event: EventRecord
    created: bool
    woken_agents: list[UUID]
    skipped_agents: list[UUID]
    skipped_reasons: dict[UUID, str] = field(default_factory=dict)
    batched_agents: list[UUID] = field(default_factory=list)
