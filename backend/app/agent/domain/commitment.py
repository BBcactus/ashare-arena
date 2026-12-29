"""承诺履约判定（纯函数、零 IO、零框架依赖）。

背景：agent 在盘前说「已记入文件并安排日程」，次日实际没有执行。写文件、口头答应、
议程状态 `done`、唤醒被消费都只是**声明**，不是执行证据。本模块只回答两个问题：

1. `assess_scheduling`：这条承诺到底排上了没有。只有持久化到 `agenda_item`、且能给出
   下一次触发时点，才叫「已安排」；写文件、聊天、`准备做` 都不算。一次性与每交易日
   必须分清（两者的下一次触发语义不同）。
2. `evaluate_fulfillment`：到点的这一次到底做没做。按（用户 / Agent / 适用范围、
   承诺实例、触发时点、有效 run、工具执行证据）核对，声明不能单独证明完成；
   轨迹不可用一律「未证实」，不伪造「没跑」或「完成」。

时间口径：所有 datetime 入参统一按 `to_cn` 视为北京时间；交易日 / 节假日只用
`app.marketdata.domain.trading_days` 的纯函数，不自己算「明天」。

边界：本模块不读库、不发事件、不执行工具、不解析聊天命令。`required_tools` 只是
**已授权只读工具的名字引用**，由调用方用注册表校验；名字不在白名单里就是无效承诺。

接入映射（本模块刻意不依赖 ORM，由 application 层投影）：
- `Commitment` ← `agenda_item` 行（id / agent_id / due_at / created_by / body）加上
  解析出的节奏、工具、产物、执行窗；`source_message_id` 指回原消息。
- `PersistenceReceipt` ← `AddAgenda` 成功后的 `agenda_item` 行；该行的 `due_at` 必须
  就是下一次触发本身（现有 dispatcher 对一条议程只派发一次）。
- `CommitmentOccurrence` ← 事件中枢的唤醒事件 id + 到期时刻 + 执行窗。
- `RunEvidence` ← `RunRecord` + 唤醒事件绑定；`ToolEvidence` ←
  `agent_conversation_events` 的 tool_call / tool_result（按 call_id 配对）。
- `ArtifactEvidence` ← 承诺产物的登记（文件 / 报告 / 指标快照），必须带 run_id。

接线时 `agenda_item` 至少要让下列信息可持久化（列名以迁移评审为准，本片不改 schema）：
`cadence`、`required_tools`、`required_artifacts`、`execution_window`、
`source_message_id`、取消 / 替代关系。`next_trigger_at` 不单独存冗余列：回执里的
`stored_due_at` 就是下一次触发；每交易日承诺由接线层在派发后为下一次单独落一条
`agenda_item`，否则本模块会（正确地）判为没有未来的触发。
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from app.marketdata.domain.trading_days import is_trading_day, next_trading_day
from app.shared.kernel.time import combine_cn, to_cn

#: 距截止多长时间算「接近截止」。只用于解释文案，不改变是否可执行。
NEAR_DEADLINE = timedelta(minutes=10)

#: 找下一个交易日的最多天数（春节 + 周末也不到 15 天，30 是安全余量）。
MAX_TRADING_DAY_STEPS = 30
#: 周度承诺向前搜索的安全上限（周数）；正常只会走 1–2 周（节假日顺延）。
MAX_WEEKLY_STEPS = 60

# ---- 排程判定 reason（机器可读，供后续 API / UI 直接映射） -------------------
REASON_SCHEDULING_INVALID = "scheduling.invalid_definition"
REASON_SCHEDULING_TOOL_NOT_AUTHORIZED = "scheduling.tool_not_authorized"
REASON_SCHEDULING_NOT_PERSISTED = "scheduling.not_persisted"
REASON_SCHEDULING_VERBAL_ONLY = "scheduling.verbal_only"
REASON_SCHEDULING_FILE_ONLY = "scheduling.file_only"
REASON_SCHEDULING_MISSING_AGENDA_ID = "scheduling.missing_agenda_id"
REASON_SCHEDULING_CADENCE_MISMATCH = "scheduling.cadence_mismatch"
REASON_SCHEDULING_TRIGGER_UNVERIFIED = "scheduling.trigger_unverified"
REASON_SCHEDULING_TRIGGER_MISMATCH = "scheduling.trigger_mismatch"
REASON_SCHEDULING_TRIGGER_NOT_TRADING = "scheduling.trigger_not_trading_day"
REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING = "scheduling.next_trigger_not_trading_day"
REASON_SCHEDULING_NO_NEXT_TRIGGER = "scheduling.no_next_trigger"
REASON_SCHEDULING_ALREADY_DUE = "scheduling.already_due"

# ---- 履约判定 reason --------------------------------------------------------
REASON_FULFILLED = "commitment.fulfilled"
REASON_PARTIAL = "commitment.partial"
REASON_NOT_DUE = "commitment.not_due"
REASON_DUE = "commitment.due"
REASON_NEAR_DEADLINE = "commitment.near_deadline"
REASON_EXPIRED = "commitment.expired"
REASON_CANCELED = "commitment.canceled"
REASON_SUPERSEDED = "commitment.superseded"
REASON_IDENTITY_MISMATCH = "commitment.identity_mismatch"
REASON_TOOL_NOT_AUTHORIZED = "commitment.tool_not_authorized"
REASON_NO_WAKE = "commitment.no_wake"
REASON_NO_RUN = "commitment.no_run"
REASON_WAKE_TRACE_UNAVAILABLE = "commitment.wake_trace_unavailable"
REASON_TOOL_TRACE_UNAVAILABLE = "commitment.tool_trace_unavailable"
REASON_ARTIFACT_TRACE_UNAVAILABLE = "commitment.artifact_trace_unavailable"
REASON_LISTENER_OFFLINE = "commitment.listener_offline"
REASON_TRIGGER_DELIVERED_LATE = "commitment.trigger_delivered_late"
REASON_RUN_OUTSIDE_WINDOW = "commitment.run_outside_window"
REASON_RUN_RUNNING = "commitment.run_running"
REASON_RUN_FAILED = "commitment.run_failed"
REASON_RUN_TIMEOUT = "commitment.run_timeout"
REASON_RUN_BLOCKED = "commitment.run_blocked"
REASON_RETRY_EXHAUSTED = "commitment.retry_exhausted"
REASON_TOOL_NOT_CALLED = "commitment.tool_not_called"
REASON_TOOL_RESULT_MISSING = "commitment.tool_result_missing"
REASON_TOOL_FAILED = "commitment.tool_failed"
REASON_TOOL_NOT_FOUND = "commitment.tool_not_found"
REASON_TOOL_NO_DATA = "commitment.tool_no_data"
REASON_TOOL_TIMEOUT = "commitment.tool_timeout"
REASON_TOOL_OFFLINE = "commitment.tool_offline"
REASON_TOOL_FORBIDDEN = "commitment.tool_forbidden"
REASON_DATA_AS_OF_MISSING = "commitment.data_as_of_missing"
REASON_DATA_NOT_IN_WINDOW = "commitment.data_not_in_window"
REASON_ARTIFACT_MISSING = "commitment.artifact_missing"
REASON_ARTIFACT_NOT_IN_WINDOW = "commitment.artifact_not_in_window"
REASON_AGENDA_DONE = "commitment.agenda_done"
REASON_AGENDA_DONE_NOT_SUFFICIENT = "commitment.agenda_done_not_sufficient"
REASON_CLAIM_UNVERIFIED = "commitment.claim_unverified"
REASON_SILENT_SKIP = "commitment.silent_skip"
REASON_INVALID_DEFINITION = "commitment.invalid_definition"
REASON_OCCURRENCE_MISMATCH = "commitment.occurrence_mismatch"


class Cadence(StrEnum):
    """承诺的节奏：`once` 一次、`every_trading_day` 每交易日、`weekly` 每周。

    `weekly` 用 `Commitment.cadence_weekday` 指定北京时间 ISO 周几（1=周一…7=周日），
    时刻取 `due_at` 的北京时间墙钟；到点日为非交易日时顺延到下一个交易日。
    """

    ONCE = "once"
    EVERY_TRADING_DAY = "every_trading_day"
    WEEKLY = "weekly"


class ReceiptKind(StrEnum):
    """「已安排」的证据来源。只有 `AGENDA_ITEM` 是持久化排程。"""

    AGENDA_ITEM = "agenda_item"
    FILE_WRITE = "file_write"
    CHAT_STATEMENT = "chat_statement"
    NONE = "none"


class SchedulingStatus(StrEnum):
    SCHEDULED = "scheduled"
    NOT_SCHEDULED = "not_scheduled"
    STALE = "stale"
    INVALID = "invalid"


class FulfillmentStatus(StrEnum):
    PENDING = "pending"
    DUE = "due"
    DUE_SOON = "due_soon"
    FULFILLED = "fulfilled"
    PARTIAL = "partial"
    FAILED = "failed"
    UNPROVEN = "unproven"
    MISSED = "missed"
    CANCELED = "canceled"
    SUPERSEDED = "superseded"
    DECLARED_DONE = "declared_done"
    INVALID = "invalid"


class ToolPhase(StrEnum):
    CALL = "call"
    RESULT = "result"


#: 声明类型：这些都不是执行证据，只用于解释「agent 说做过」。
DECLARATION_WAKE_DONE = "wake_done"
DECLARATION_AGENDA_DONE = "agenda_done"
DECLARATION_CHAT = "chat_message"
DECLARATION_FILE_WRITE = "file_write"


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """左闭右闭的时间窗（北京时间比较）。"""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if to_cn(self.end) < to_cn(self.start):
            raise ValueError("TimeWindow.end 不能早于 start")


@dataclass(frozen=True, slots=True)
class CommitmentScope:
    """同一用户 / Agent / 适用范围的判定键。

    `room_id` 是群聊 / 房间的适用范围；私聊为 None。换新会话不改变这个键——
    承诺靠持久化引用生效，不靠会话或语义检索。
    """

    owner_user_id: UUID | None
    agent_id: UUID
    room_id: int | None = None


@dataclass(frozen=True, slots=True)
class Commitment:
    """一条承诺的领域视图（不是 ORM 行；字段由调用方从持久化记录映射）。

    `execution_window` 是触发时点之后的允许执行时长，`deadline = occurrence_at +
    execution_window`。`due_at` 既是一次性的触发时刻、每交易日承诺的
    「日期起点 + 每日时刻」，也是周度承诺的「生效起点 + 触发时刻」。
    """

    commitment_id: str
    scope: CommitmentScope
    due_at: datetime
    execution_window: timedelta
    cadence: Cadence = Cadence.ONCE
    #: 周度承诺的 ISO 周几（1=周一…7=周日）；仅 `cadence=weekly` 时必填，其余节奏为 None。
    cadence_weekday: int | None = None
    required_tools: tuple[str, ...] = ()
    required_artifacts: tuple[str, ...] = ()
    data_window: TimeWindow | None = None
    source_message_id: int | None = None
    #: agent 答复的聊天消息 id：对话收尾前拿不到，落库后单独关联；不猜「最近一句」。
    reply_message_id: int | None = None
    canceled_at: datetime | None = None
    superseded_by: str | None = None
    superseded_at: datetime | None = None
    #: 用户可读的承诺内容（「盘前看情绪并产出结论」）；只用于展示与审计，
    #: 判定只看上面的结构化字段，不从这段文字猜工具或时点。
    title: str = ""
    #: 创建来源：agent / owner / admin；只用于展示，不参与判定。
    created_by: str = "agent"
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PersistenceReceipt:
    """持久化回执。`stored_due_at` / `cadence` 必须与承诺逐字一致。"""

    kind: ReceiptKind
    agenda_id: int | None = None
    stored_due_at: datetime | None = None
    cadence: Cadence | None = None
    next_trigger_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CommitmentOccurrence:
    """某一次到期（一次或每交易日中的一个交易日）。

    `trigger_event_id` 是事件中枢里的唤醒事件 id；`delivered_at` 是该事件被投递 /
    消费的时刻。二者共同把「这一次」与上一轮、下一轮区分开。
    """

    commitment_id: str
    occurrence_at: datetime
    deadline: datetime
    trigger_event_id: int | None = None
    delivered_at: datetime | None = None

    def __post_init__(self) -> None:
        if to_cn(self.deadline) < to_cn(self.occurrence_at):
            raise ValueError("CommitmentOccurrence.deadline 不能早于 occurrence_at")


@dataclass(frozen=True, slots=True)
class RunEvidence:
    """一次有效 run 的持久化证据（RunRecord + 唤醒绑定）。"""

    run_id: int
    scope: CommitmentScope
    started_at: datetime
    ended_at: datetime | None = None
    state: str = "ok"  # running | ok | failed | timeout
    outcome: str | None = None  # acted | noop | blocked | partial
    trigger_event_id: int | None = None
    trigger_occurrence_at: datetime | None = None
    session_id: str = ""
    tool_trace_complete: bool = True
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ToolEvidence:
    """`agent_conversation_events` 里的 tool_call / tool_result，按 call_id 配对。"""

    call_id: str
    run_id: int
    name: str
    phase: ToolPhase
    at: datetime
    ok: bool | None = None
    error: str | None = None
    data_as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class ArtifactEvidence:
    """任务产物（文件 / 报告 / 自建指标快照），必须绑定到有效 run。"""

    artifact_id: str
    kind: str
    run_id: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Declaration:
    """Agent 的自我声明：wake_done、agenda_done、聊天、写文件。都不是证据。"""

    kind: str
    at: datetime
    run_id: int | None = None
    outcome: str | None = None
    text: str = ""


@dataclass(frozen=True, slots=True)
class EvidenceCoverage:
    """轨迹覆盖情况。不可用时应判「未证实」，而不是「没跑」。"""

    wake_trace: bool = True
    tool_trace: bool = True
    artifact_trace: bool = True
    listener_offline: bool = False


@dataclass(frozen=True, slots=True)
class SchedulingVerdict:
    status: SchedulingStatus
    scheduled: bool
    next_trigger_at: datetime | None
    cadence: Cadence | None
    reasons: tuple[str, ...] = ()
    commitment_id: str = ""


@dataclass(frozen=True, slots=True)
class FulfillmentVerdict:
    status: FulfillmentStatus
    commitment_id: str
    occurrence_at: datetime
    actionable: bool
    replay_allowed: bool
    reasons: tuple[str, ...] = ()
    run_ids: tuple[int, ...] = ()
    tool_call_ids: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    claims: tuple[str, ...] = ()
    next_occurrence_at: datetime | None = None

    @property
    def verified(self) -> bool:
        """只有 `fulfilled` 是执行证据核验通过。`declared_done` 不是。"""
        return self.status == FulfillmentStatus.FULFILLED


class _Requirement(StrEnum):
    OK = "ok"
    FAILED = "failed"
    NOT_CALLED = "not_called"
    RESULT_MISSING = "result_missing"
    UNVERIFIED = "unverified"
    STALE = "stale"
    MISSING = "missing"


@dataclass(frozen=True, slots=True)
class _Outcome:
    status: _Requirement
    reason: str | None = None
    call_id: str | None = None
    artifact_id: str | None = None


def unauthorized_tool_references(
    commitment: Commitment, authorized_read_only_tools: Collection[str]
) -> tuple[str, ...]:
    """承诺里引用了但不在「已授权只读工具」白名单里的工具名（保序去重）。"""
    allowed = set(authorized_read_only_tools)
    return tuple(
        name for name in dict.fromkeys(commitment.required_tools) if name not in allowed
    )


def weekly_weekday(commitment: Commitment) -> int | None:
    """周度承诺的 ISO 周几（1=周一…7=周日）；非法或非周度返回 None。"""
    if commitment.cadence != Cadence.WEEKLY:
        return None
    weekday = commitment.cadence_weekday
    if isinstance(weekday, bool) or weekday is None or not 1 <= weekday <= 7:
        return None
    return weekday


def _shift_to_trading_day(day: date) -> date | None:
    """从 `day` 起（含当天）第一个交易日；30 天内找不到返回 None。"""
    cursor = day
    for _ in range(MAX_TRADING_DAY_STEPS):
        if is_trading_day(cursor):
            return cursor
        try:
            cursor = next_trading_day(cursor)
        except ValueError:
            return None
    return None


def weekly_occurrence_date(commitment: Commitment, day: date) -> date | None:
    """`day` 若是这条周度承诺的有效到期日（已按非交易日顺延），返回它本身，否则 None。"""
    weekday = weekly_weekday(commitment)
    if weekday is None:
        return None
    start = to_cn(commitment.due_at)
    if day < start.date() or not is_trading_day(day):
        return None
    # 当周（或往前最近一次）的配置周几；只有它是该周几之后第一个交易日时 `day` 才算数。
    base = day - timedelta(days=(day.isoweekday() - weekday) % 7)
    if base < start.date():
        return None
    cursor = base
    while cursor < day:
        if is_trading_day(cursor):
            return None
        cursor += timedelta(days=1)
    return day


def _weekly_occurrence_at(commitment: Commitment, base: date) -> datetime | None:
    """配置周几 `base`（未顺延）对应的实际到期时刻（北京时间墙钟取 `due_at`）。"""
    shifted = _shift_to_trading_day(base)
    if shifted is None:
        return None
    return combine_cn(shifted, to_cn(commitment.due_at).time())


def _invalid_definition(commitment: Commitment) -> bool:
    """定义本身不成立：没有标识 / 执行窗非正 / 工具或产物名是空白 / 周度周几不合法。"""
    if not commitment.commitment_id.strip() or commitment.execution_window <= timedelta(0):
        return True
    if commitment.cadence == Cadence.WEEKLY:
        if weekly_weekday(commitment) is None:
            return True
    elif commitment.cadence_weekday is not None:
        return True
    return any(
        not name.strip()
        for name in (*commitment.required_tools, *commitment.required_artifacts)
    )


def _occurrence_mismatch(
    commitment: Commitment, occurrence: CommitmentOccurrence
) -> bool:
    """这一次到期是否真的属于这条承诺：对节奏、触发时刻和执行窗。"""
    at = to_cn(occurrence.occurrence_at)
    due = to_cn(commitment.due_at)
    if commitment.cadence == Cadence.ONCE:
        if at != due:
            return True
    elif commitment.cadence == Cadence.EVERY_TRADING_DAY:
        if at.time() != due.time() or at.date() < due.date() or not is_trading_day(at.date()):
            return True
    elif commitment.cadence == Cadence.WEEKLY:
        if (
            at.time() != due.time()
            or at.date() < due.date()
            or weekly_occurrence_date(commitment, at.date()) is None
        ):
            return True
    else:
        return True
    return to_cn(occurrence.deadline) != at + commitment.execution_window


def next_occurrence_at(commitment: Commitment, *, after: datetime) -> datetime | None:
    """严格晚于 `after` 的下一次触发时点；一次性承诺已经过去则返回 None。

    每交易日承诺按北京时间取「同一天的同一时刻」，周末 / 节假日顺延到下一个交易日，
    当天该时刻已过则顺延到下一交易日。周度承诺取配置周几（ISO 1=周一…7=周日），
    该周几当天若休市则顺延到下一个交易日，下一次再从下一周的配置周几重新计算。
    不写死 `+1 day`。
    """
    current = to_cn(after)
    start = to_cn(commitment.due_at)
    if commitment.cadence == Cadence.ONCE:
        return start if start > current else None
    if commitment.cadence == Cadence.WEEKLY:
        weekday = weekly_weekday(commitment)
        if weekday is None:
            return None
        base = start.date() + timedelta(days=(weekday - start.date().isoweekday()) % 7)
        if base < current.date():
            weeks = (current.date() - base).days // 7
            base += timedelta(days=7 * max(0, weeks - 1))
        for _ in range(MAX_WEEKLY_STEPS):
            candidate = _weekly_occurrence_at(commitment, base)
            if candidate is not None and candidate > current:
                return candidate
            base += timedelta(days=7)
        return None
    if commitment.cadence != Cadence.EVERY_TRADING_DAY:
        return None

    clock = start.time()
    day = max(current.date(), start.date())
    for _ in range(MAX_TRADING_DAY_STEPS):
        if is_trading_day(day):
            break
        day += timedelta(days=1)
    else:
        return None

    candidate = combine_cn(day, clock)
    if candidate <= current:
        try:
            day = next_trading_day(day)
        except ValueError:
            return None
        candidate = combine_cn(day, clock)
    return candidate


def occurrence_for(
    commitment: Commitment,
    day: date,
    *,
    trigger_event_id: int | None = None,
    delivered_at: datetime | None = None,
) -> CommitmentOccurrence | None:
    """某自然日的到期实例；非交易日 / 不在生效期返回 None。"""
    start = to_cn(commitment.due_at)
    if commitment.cadence == Cadence.ONCE:
        if day != start.date():
            return None
        occurrence_at = start
    elif commitment.cadence == Cadence.EVERY_TRADING_DAY:
        if day < start.date() or not is_trading_day(day):
            return None
        occurrence_at = combine_cn(day, start.time())
    elif commitment.cadence == Cadence.WEEKLY:
        if weekly_occurrence_date(commitment, day) is None:
            return None
        occurrence_at = combine_cn(day, start.time())
    else:
        return None
    return CommitmentOccurrence(
        commitment_id=commitment.commitment_id,
        occurrence_at=occurrence_at,
        deadline=occurrence_at + commitment.execution_window,
        trigger_event_id=trigger_event_id,
        delivered_at=to_cn(delivered_at) if delivered_at is not None else None,
    )


def assess_scheduling(
    commitment: Commitment,
    receipt: PersistenceReceipt | None,
    *,
    now: datetime,
    authorized_read_only_tools: Collection[str] = (),
) -> SchedulingVerdict:
    """判断一条承诺是否真的「已安排」。

    依次校验：定义有效 → 工具引用已授权 → 持久化来源是 `agenda_item` → 回执里的
    节奏 / 触发时刻与承诺一致 → 该 `agenda_item` 行本身是严格未来的下一次触发。
    任何一步不满足都不能对用户说「已安排」；「每交易日」不能拿一条已过去的行 +
    计算出来的下一天来充数。
    """
    current = to_cn(now)
    if _invalid_definition(commitment):
        return _scheduling(commitment, SchedulingStatus.INVALID, REASON_SCHEDULING_INVALID)
    if commitment.cadence not in (
        Cadence.ONCE,
        Cadence.EVERY_TRADING_DAY,
        Cadence.WEEKLY,
    ):
        return _scheduling(commitment, SchedulingStatus.INVALID, REASON_SCHEDULING_INVALID)
    if unauthorized_tool_references(commitment, authorized_read_only_tools):
        return _scheduling(
            commitment,
            SchedulingStatus.INVALID,
            REASON_SCHEDULING_TOOL_NOT_AUTHORIZED,
        )

    kind = receipt.kind if receipt is not None else ReceiptKind.NONE
    if kind == ReceiptKind.NONE:
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_NOT_PERSISTED
        )
    if kind == ReceiptKind.CHAT_STATEMENT:
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_VERBAL_ONLY
        )
    if kind == ReceiptKind.FILE_WRITE:
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_FILE_ONLY
        )
    if kind != ReceiptKind.AGENDA_ITEM or receipt is None:
        return _scheduling(commitment, SchedulingStatus.INVALID, REASON_SCHEDULING_INVALID)
    if receipt.agenda_id is None or receipt.agenda_id <= 0:
        return _scheduling(
            commitment,
            SchedulingStatus.NOT_SCHEDULED,
            REASON_SCHEDULING_MISSING_AGENDA_ID,
        )
    if receipt.cadence != commitment.cadence:
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_CADENCE_MISMATCH
        )
    if receipt.stored_due_at is None:
        return _scheduling(
            commitment,
            SchedulingStatus.NOT_SCHEDULED,
            REASON_SCHEDULING_TRIGGER_UNVERIFIED,
        )

    promised = to_cn(commitment.due_at)
    stored = to_cn(receipt.stored_due_at)
    if commitment.cadence == Cadence.EVERY_TRADING_DAY:
        if not is_trading_day(stored.date()):
            return _scheduling(
                commitment,
                SchedulingStatus.NOT_SCHEDULED,
                REASON_SCHEDULING_TRIGGER_NOT_TRADING,
            )
        # 每交易日承诺的持久化行可以是当天或之后的某一交易日，但时刻必须一致。
        if stored.time() != promised.time() or stored.date() < promised.date():
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
    elif commitment.cadence == Cadence.WEEKLY:
        if not is_trading_day(stored.date()):
            return _scheduling(
                commitment,
                SchedulingStatus.NOT_SCHEDULED,
                REASON_SCHEDULING_TRIGGER_NOT_TRADING,
            )
        # 周度承诺的持久化行必须落在配置周几（非交易日已顺延）且时刻一致。
        if (
            stored.time() != promised.time()
            or stored.date() < promised.date()
            or weekly_occurrence_date(commitment, stored.date()) is None
        ):
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
    elif stored != promised:
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
        )

    next_at: datetime | None = None
    if receipt.next_trigger_at is not None:
        next_at = to_cn(receipt.next_trigger_at)
        if next_at <= current:
            return _scheduling(
                commitment, SchedulingStatus.STALE, REASON_SCHEDULING_ALREADY_DUE
            )
    # 现有 dispatcher 对一条 agenda 只派发一次：回执指向的行必须本身还在未来。
    # 每交易日承诺由接线层为「下一次」单独落一条 agenda（或在派发后补下一条），
    # 不能用一条已经过去的行 + 计算出来的下一天冒充已安排。
    if stored <= current:
        return _scheduling(commitment, SchedulingStatus.STALE, REASON_SCHEDULING_NO_NEXT_TRIGGER)
    if next_at is None:
        next_at = stored
    if commitment.cadence == Cadence.ONCE:
        if next_at != promised:
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
    elif commitment.cadence == Cadence.EVERY_TRADING_DAY:
        if next_at.time() != promised.time():
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
        if not is_trading_day(next_at.date()):
            return _scheduling(
                commitment,
                SchedulingStatus.NOT_SCHEDULED,
                REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING,
            )
        expected = next_occurrence_at(commitment, after=current)
        if expected is None or next_at != expected:
            # 回执给出的「下次」必须就是承诺节奏算出来的下一次，不能跳日。
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
    elif commitment.cadence == Cadence.WEEKLY:
        if next_at.time() != promised.time():
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
        if not is_trading_day(next_at.date()):
            return _scheduling(
                commitment,
                SchedulingStatus.NOT_SCHEDULED,
                REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING,
            )
        if weekly_occurrence_date(commitment, next_at.date()) is None:
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
        expected = next_occurrence_at(commitment, after=current)
        if expected is None or next_at != expected:
            return _scheduling(
                commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
            )
    if next_at != stored:
        # 回执里的 agenda 行和「下次触发」必须是同一个时点，不能各说各的。
        return _scheduling(
            commitment, SchedulingStatus.NOT_SCHEDULED, REASON_SCHEDULING_TRIGGER_MISMATCH
        )

    return SchedulingVerdict(
        status=SchedulingStatus.SCHEDULED,
        scheduled=True,
        next_trigger_at=next_at,
        cadence=commitment.cadence,
        commitment_id=commitment.commitment_id,
    )


def evaluate_fulfillment(
    commitment: Commitment,
    occurrence: CommitmentOccurrence,
    *,
    now: datetime,
    runs: Sequence[RunEvidence] = (),
    tools: Sequence[ToolEvidence] = (),
    artifacts: Sequence[ArtifactEvidence] = (),
    declarations: Sequence[Declaration] = (),
    coverage: EvidenceCoverage | None = None,
    authorized_read_only_tools: Collection[str] = (),
) -> FulfillmentVerdict:
    """核验某一次承诺是否被实际执行。

    声明（wake_done / agenda_done / 聊天 / 写文件）只进入 `claims`，永远不能单独
    把状态推到 `fulfilled`。正向证据（成功的工具结果、当次产物）可以压过轨迹缺口；
    缺少证据且轨迹不完整时一律 `unproven`，不推断成「没跑」。
    """
    current = to_cn(now)
    occurrence_at = to_cn(occurrence.occurrence_at)
    window = TimeWindow(start=occurrence.occurrence_at, end=occurrence.deadline)
    # 声明也要按「这一次」限定时段：上一轮 / 未来时间的自述不能算到本次头上。
    scoped_declarations = tuple(
        declaration
        for declaration in declarations
        if occurrence_at <= to_cn(declaration.at) <= current
    )
    claims = _claims(scoped_declarations)
    next_at = next_occurrence_at(commitment, after=current)
    cover = coverage or EvidenceCoverage()

    if occurrence.commitment_id != commitment.commitment_id:
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.INVALID,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_IDENTITY_MISMATCH],
            claims=claims,
            next_at=None,
        )
    if _invalid_definition(commitment):
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.INVALID,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_INVALID_DEFINITION],
            claims=claims,
            next_at=None,
        )
    if _occurrence_mismatch(commitment, occurrence):
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.INVALID,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_OCCURRENCE_MISMATCH],
            claims=claims,
            next_at=None,
        )
    if unauthorized_tool_references(commitment, authorized_read_only_tools):
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.INVALID,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_TOOL_NOT_AUTHORIZED],
            claims=claims,
            next_at=None,
        )

    # 取消 / 替代是承诺本身的终态：先于旧任务重试，也先于任何迟到证据。
    if commitment.superseded_by and (
        commitment.superseded_at is None or to_cn(commitment.superseded_at) <= current
    ):
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.SUPERSEDED,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_SUPERSEDED],
            claims=claims,
            next_at=None,
        )
    if commitment.canceled_at is not None and to_cn(commitment.canceled_at) <= current:
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.CANCELED,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_CANCELED],
            claims=claims,
            next_at=None,
        )

    if not commitment.required_tools and not commitment.required_artifacts:
        return _evaluate_ordinary(
            commitment, occurrence, current, claims, next_at, scoped_declarations
        )
    return _evaluate_bound(
        commitment,
        occurrence,
        current,
        window,
        claims,
        next_at,
        runs,
        tools,
        artifacts,
        scoped_declarations,
        cover,
    )


def _scheduling(
    commitment: Commitment, status: SchedulingStatus, reason: str
) -> SchedulingVerdict:
    return SchedulingVerdict(
        status=status,
        scheduled=False,
        next_trigger_at=None,
        cadence=commitment.cadence,
        reasons=(reason,),
        commitment_id=commitment.commitment_id,
    )


def _evaluate_ordinary(
    commitment: Commitment,
    occurrence: CommitmentOccurrence,
    current: datetime,
    claims: tuple[str, ...],
    next_at: datetime | None,
    declarations: Sequence[Declaration],
) -> FulfillmentVerdict:
    """没有指定工具的普通议程：行为与现状一致，`agenda_done` 仍然算完成。"""
    occurrence_at = to_cn(occurrence.occurrence_at)
    deadline = to_cn(occurrence.deadline)
    if current < occurrence_at:
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.PENDING,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_NOT_DUE],
            claims=claims,
            next_at=next_at,
        )
    done = any(
        declaration.kind == DECLARATION_AGENDA_DONE
        and occurrence_at <= to_cn(declaration.at) <= deadline
        for declaration in declarations
    )
    if done:
        return _verdict(
            commitment,
            occurrence,
            FulfillmentStatus.DECLARED_DONE,
            actionable=False,
            replay_allowed=False,
            reasons=[REASON_AGENDA_DONE],
            claims=claims,
            next_at=next_at,
        )
    if current <= deadline:
        return _verdict(
            commitment,
            occurrence,
            _due_status(current, deadline),
            actionable=True,
            replay_allowed=True,
            reasons=[_phase_reason(current, deadline)],
            claims=claims,
            next_at=next_at,
        )
    return _verdict(
        commitment,
        occurrence,
        FulfillmentStatus.MISSED,
        actionable=False,
        replay_allowed=False,
        reasons=[REASON_EXPIRED],
        claims=claims,
        next_at=next_at,
    )


def _evaluate_bound(
    commitment: Commitment,
    occurrence: CommitmentOccurrence,
    current: datetime,
    window: TimeWindow,
    claims: tuple[str, ...],
    next_at: datetime | None,
    runs: Sequence[RunEvidence],
    tools: Sequence[ToolEvidence],
    artifacts: Sequence[ArtifactEvidence],
    declarations: Sequence[Declaration],
    cover: EvidenceCoverage,
) -> FulfillmentVerdict:
    occurrence_at = to_cn(occurrence.occurrence_at)
    deadline = to_cn(occurrence.deadline)
    deduped_runs = _dedupe_runs(runs)
    matched = tuple(
        run for run in deduped_runs if _run_matches(run, commitment, occurrence)
    )
    strays = tuple(
        run
        for run in deduped_runs
        if _run_is_stray(run, commitment, occurrence)
    )
    run_ids = tuple(sorted({run.run_id for run in matched}))
    active_runs = tuple(run for run in matched if run.state == "running")
    completed_runs = tuple(run for run in matched if run.state != "running")
    failed_runs = tuple(run for run in completed_runs if run.state in ("failed", "timeout"))
    blocked_runs = tuple(run for run in completed_runs if run.outcome == "blocked")
    retry_exhausted = len(failed_runs) >= 2

    def base_reasons() -> list[str]:
        reasons: list[str] = []
        for run in failed_runs:
            _add(reasons, _run_failure_reason(run))
        if retry_exhausted:
            _add(reasons, REASON_RETRY_EXHAUSTED)
        if blocked_runs:
            _add(reasons, REASON_RUN_BLOCKED)
        if active_runs:
            _add(reasons, REASON_RUN_RUNNING)
        if strays:
            _add(reasons, REASON_RUN_OUTSIDE_WINDOW)
        if not cover.wake_trace:
            _add(reasons, REASON_WAKE_TRACE_UNAVAILABLE)
        if cover.listener_offline:
            _add(reasons, REASON_LISTENER_OFFLINE)
        return reasons

    if not matched:
        if current < occurrence_at:
            # 还没到点：离线/没有唤醒轨迹都不构成「这次要怎么办」的判断，
            # 写进来只会让界面同时显示「未到期」与「离线无法核实」，自相矛盾。
            return _verdict(
                commitment,
                occurrence,
                FulfillmentStatus.PENDING,
                actionable=False,
                replay_allowed=False,
                reasons=[REASON_NOT_DUE],
                claims=claims,
                next_at=next_at,
            )
        if current <= deadline:
            status = (
                FulfillmentStatus.UNPROVEN
                if cover.listener_offline or not cover.wake_trace
                else _due_status(current, deadline)
            )
            return _verdict(
                commitment,
                occurrence,
                status,
                actionable=not cover.listener_offline and cover.wake_trace,
                replay_allowed=not cover.listener_offline and cover.wake_trace,
                reasons=[
                    _phase_reason(current, deadline),
                    *base_reasons(),
                    *_no_wake_reasons(occurrence, cover),
                    *_claim_reasons(declarations, claims),
                ],
                claims=claims,
                next_at=next_at,
            )

        # 过期：静默补看历史时只解释，不重放动作。
        status = (
            FulfillmentStatus.UNPROVEN
            if cover.listener_offline or not cover.wake_trace
            else FulfillmentStatus.MISSED
        )
        missed_reasons = [REASON_EXPIRED, *base_reasons()]
        if (
            occurrence.delivered_at is not None
            and to_cn(occurrence.delivered_at) > deadline
        ):
            _add(missed_reasons, REASON_TRIGGER_DELIVERED_LATE)
        _add(missed_reasons, *_no_wake_reasons(occurrence, cover))
        _add(missed_reasons, *_claim_reasons(declarations, claims))
        return _verdict(
            commitment,
            occurrence,
            status,
            actionable=False,
            replay_allowed=False,
            reasons=missed_reasons,
            claims=claims,
            next_at=next_at,
        )

    tool_names = tuple(dict.fromkeys(commitment.required_tools))
    artifact_kinds = tuple(dict.fromkeys(commitment.required_artifacts))
    trace_complete = cover.tool_trace and all(
        run.tool_trace_complete for run in matched
    )
    tool_outcomes = tuple(
        _tool_outcome(
            name, run_ids, tools, window, trace_complete, commitment.data_window, current
        )
        for name in tool_names
    )
    artifact_outcomes = tuple(
        _artifact_outcome(
            kind, run_ids, artifacts, window, cover.artifact_trace, current
        )
        for kind in artifact_kinds
    )
    outcomes = (*tool_outcomes, *artifact_outcomes)
    successful_calls = tuple(
        outcome.call_id for outcome in tool_outcomes if outcome.call_id is not None
    )
    successful_artifacts = tuple(
        outcome.artifact_id
        for outcome in artifact_outcomes
        if outcome.artifact_id is not None
    )
    reasons: list[str] = []
    for outcome in outcomes:
        if outcome.reason:
            _add(reasons, outcome.reason)

    has_ok = any(outcome.status == _Requirement.OK for outcome in outcomes)
    has_unverified = any(outcome.status == _Requirement.UNVERIFIED for outcome in outcomes)
    has_result_missing = any(
        outcome.status == _Requirement.RESULT_MISSING for outcome in outcomes
    )
    has_failed = any(outcome.status == _Requirement.FAILED for outcome in outcomes)
    has_stale = any(outcome.status == _Requirement.STALE for outcome in outcomes)
    has_missing = any(outcome.status == _Requirement.MISSING for outcome in outcomes)
    has_not_called = any(
        outcome.status == _Requirement.NOT_CALLED for outcome in outcomes
    )

    failed_run = bool(failed_runs) or bool(blocked_runs)
    if has_unverified or has_result_missing:
        status = FulfillmentStatus.UNPROVEN
    elif all(outcome.status == _Requirement.OK for outcome in outcomes):
        status = FulfillmentStatus.FULFILLED
    elif has_ok:
        status = FulfillmentStatus.PARTIAL
    elif has_failed or failed_run or has_stale:
        status = FulfillmentStatus.FAILED
    elif has_missing or has_not_called:
        status = (
            FulfillmentStatus.MISSED
            if current > deadline
            else _due_status(current, deadline)
        )
    else:
        status = FulfillmentStatus.UNPROVEN

    if status == FulfillmentStatus.FULFILLED:
        reasons = [REASON_FULFILLED]
    else:
        if status == FulfillmentStatus.PARTIAL:
            _add(reasons, REASON_PARTIAL)
        _add(reasons, *base_reasons())
        if has_not_called and completed_runs:
            _add(reasons, REASON_SILENT_SKIP)
        if current < occurrence_at:
            _add(reasons, REASON_NOT_DUE)
        elif current <= deadline:
            _add(reasons, _phase_reason(current, deadline))
        else:
            _add(reasons, REASON_EXPIRED)
        _add(reasons, *_claim_reasons(declarations, claims))

    hard_stop = bool(active_runs) or retry_exhausted or bool(blocked_runs)
    actionable = (
        current <= deadline
        and status
        not in (
            FulfillmentStatus.FULFILLED,
            FulfillmentStatus.MISSED,
            FulfillmentStatus.CANCELED,
            FulfillmentStatus.SUPERSEDED,
            FulfillmentStatus.INVALID,
            FulfillmentStatus.DECLARED_DONE,
        )
        and not hard_stop
    )
    return _verdict(
        commitment,
        occurrence,
        status,
        actionable=actionable,
        replay_allowed=actionable,
        reasons=reasons,
        run_ids=run_ids,
        tool_call_ids=successful_calls,
        artifact_ids=successful_artifacts,
        claims=claims,
        next_at=next_at,
    )


def _verdict(
    commitment: Commitment,
    occurrence: CommitmentOccurrence,
    status: FulfillmentStatus,
    *,
    actionable: bool,
    replay_allowed: bool,
    reasons: Sequence[str] = (),
    run_ids: Sequence[int] = (),
    tool_call_ids: Sequence[str] = (),
    artifact_ids: Sequence[str] = (),
    claims: Sequence[str] = (),
    next_at: datetime | None = None,
) -> FulfillmentVerdict:
    return FulfillmentVerdict(
        status=status,
        commitment_id=commitment.commitment_id,
        occurrence_at=to_cn(occurrence.occurrence_at),
        actionable=actionable,
        replay_allowed=replay_allowed,
        reasons=tuple(dict.fromkeys(reasons)),
        run_ids=tuple(run_ids),
        tool_call_ids=tuple(dict.fromkeys(tool_call_ids)),
        artifact_ids=tuple(dict.fromkeys(artifact_ids)),
        claims=tuple(claims),
        next_occurrence_at=next_at,
    )


def _claims(declarations: Sequence[Declaration]) -> tuple[str, ...]:
    labels: list[str] = []
    for declaration in declarations:
        label = (
            f"{declaration.kind}:{declaration.outcome}"
            if declaration.outcome
            else declaration.kind
        )
        labels.append(label)
    return tuple(dict.fromkeys(labels))


def _claim_reasons(
    declarations: Sequence[Declaration], claims: Sequence[str]
) -> tuple[str, ...]:
    """声明不能证明完成；只在没有正向证据时，把「说过」这件事解释出来。"""
    if not claims:
        return ()
    reasons: list[str] = []
    if any(declaration.kind == DECLARATION_AGENDA_DONE for declaration in declarations):
        reasons.append(REASON_AGENDA_DONE_NOT_SUFFICIENT)
    if any(
        declaration.kind
        in (DECLARATION_WAKE_DONE, DECLARATION_CHAT, DECLARATION_FILE_WRITE)
        for declaration in declarations
    ):
        reasons.append(REASON_CLAIM_UNVERIFIED)
    return tuple(reasons)


def _no_wake_reasons(
    occurrence: CommitmentOccurrence, cover: EvidenceCoverage
) -> tuple[str, ...]:
    if cover.listener_offline:
        return (REASON_LISTENER_OFFLINE,)
    if not cover.wake_trace:
        return (REASON_WAKE_TRACE_UNAVAILABLE,)
    if occurrence.delivered_at is None:
        return (REASON_NO_WAKE,)
    return (REASON_NO_RUN,)


def _due_status(current: datetime, deadline: datetime) -> FulfillmentStatus:
    return (
        FulfillmentStatus.DUE_SOON
        if deadline - current <= NEAR_DEADLINE
        else FulfillmentStatus.DUE
    )


def _phase_reason(current: datetime, deadline: datetime) -> str:
    return (
        REASON_NEAR_DEADLINE
        if deadline - current <= NEAR_DEADLINE
        else REASON_DUE
    )


def _add(reasons: list[str], *codes: str | None) -> None:
    for code in codes:
        if code and code not in reasons:
            reasons.append(code)


def _dedupe_runs(runs: Sequence[RunEvidence]) -> tuple[RunEvidence, ...]:
    """同 run_id 的回执 / 重连只保留最新终态，避免重复回执放大证据。"""
    chosen: dict[int, RunEvidence] = {}
    for run in runs:
        previous = chosen.get(run.run_id)
        if previous is None or _run_rank(run) >= _run_rank(previous):
            chosen[run.run_id] = run
    return tuple(chosen.values())


def _run_rank(run: RunEvidence) -> tuple[bool, bool, datetime]:
    ended = run.ended_at or run.started_at
    return (run.ended_at is not None, run.state != "running", to_cn(ended))


def _run_matches(
    run: RunEvidence, commitment: Commitment, occurrence: CommitmentOccurrence
) -> bool:
    """同一用户/Agent/适用范围 + 同一触发时点 + 在执行窗内启动，才算有效 run。"""
    if run.scope != commitment.scope:
        return False
    if occurrence.trigger_event_id is not None:
        if run.trigger_event_id != occurrence.trigger_event_id:
            return False
    else:
        if run.trigger_event_id is not None or run.trigger_occurrence_at is None:
            return False
        if to_cn(run.trigger_occurrence_at) != to_cn(occurrence.occurrence_at):
            return False
    started = to_cn(run.started_at)
    return to_cn(occurrence.occurrence_at) <= started <= to_cn(occurrence.deadline)


def _run_is_stray(
    run: RunEvidence, commitment: Commitment, occurrence: CommitmentOccurrence
) -> bool:
    """同一触发标识但落在执行窗外的 run：前一轮迟到 / 回执重放，不能算本次。"""
    if run.scope != commitment.scope or _run_matches(run, commitment, occurrence):
        return False
    if occurrence.trigger_event_id is not None:
        return run.trigger_event_id == occurrence.trigger_event_id
    return (
        run.trigger_event_id is None
        and run.trigger_occurrence_at is not None
        and to_cn(run.trigger_occurrence_at) == to_cn(occurrence.occurrence_at)
    )


def _in_window(moment: datetime, window: TimeWindow) -> bool:
    value = to_cn(moment)
    return to_cn(window.start) <= value <= to_cn(window.end)


def _data_outcome(
    result: ToolEvidence, data_window: TimeWindow | None, now: datetime
) -> _Outcome:
    """数据时点校验：只有承诺声明了 `data_window` 才强制要求 `data_as_of`。

    丢数据时点（如 `memory_search` 的服务端记忆快照）的只读工具、以及大量不返回
    单一事实时点的状态/配置读工具，本来就没有 `as_of`；`data_window=None` 的语义是
    「数据窗缺省不限制」，此时成功调用本身就是证据，不该逼工具拿查询时刻 `now()`
    冒充事实时点。声明了数据窗就必须有 `data_as_of`、不晚于当前时间且在窗内。
    """
    if result.data_as_of is None:
        if data_window is None:
            return _Outcome(_Requirement.OK)
        return _Outcome(_Requirement.UNVERIFIED, REASON_DATA_AS_OF_MISSING)
    as_of = to_cn(result.data_as_of)
    if as_of > to_cn(now):
        return _Outcome(_Requirement.STALE, REASON_DATA_NOT_IN_WINDOW)
    if data_window is not None and not _in_window(as_of, data_window):
        return _Outcome(_Requirement.STALE, REASON_DATA_NOT_IN_WINDOW)
    return _Outcome(_Requirement.OK)


def _tool_outcome(
    name: str,
    run_ids: Sequence[int],
    tools: Sequence[ToolEvidence],
    window: TimeWindow,
    trace_complete: bool,
    data_window: TimeWindow | None,
    now: datetime,
) -> _Outcome:
    """核对「正确工具、调用成功、当次有效数据」。past 同名调用不算。"""
    run_id_set = set(run_ids)
    calls: dict[str, ToolEvidence] = {}
    results: dict[str, ToolEvidence] = {}
    for event in tools:
        if event.run_id not in run_id_set or event.name != name:
            continue
        if event.phase == ToolPhase.CALL:
            # 同一 call_id 的重复投递 / 重连只保留最早那条，不让回执重放改写调用时点。
            previous = calls.get(event.call_id)
            if previous is None or to_cn(event.at) < to_cn(previous.at):
                calls[event.call_id] = event
            continue
        call = calls.get(event.call_id)
        if call is not None and (
            call.run_id != event.run_id
            or not _in_window(call.at, window)
            or to_cn(event.at) < to_cn(call.at)
        ):
            # 结果必须与同一次 run 的调用配对，且不能早于调用（回执重放）。
            continue
        if not _in_window(event.at, window):
            continue
        previous = results.get(event.call_id)
        if previous is None or to_cn(previous.at) <= to_cn(event.at):
            results[event.call_id] = event

    successes: list[ToolEvidence] = []
    failures: list[str] = []
    stale: list[str] = []
    unverified: list[str] = []
    missing_result = False
    for call_id in dict.fromkeys([*calls, *results]):
        call = calls.get(call_id)
        if call is not None and not _in_window(call.at, window):
            # 窗外调用不算本次；也不要求它必须有 result（否则会被误判成轨迹缺失）。
            continue
        result = results.get(call_id)
        if result is None:
            missing_result = True
            continue
        outcome = _single_result_outcome(result, data_window, now)
        if outcome.status == _Requirement.OK:
            successes.append(result)
        elif outcome.status == _Requirement.FAILED:
            failures.append(outcome.reason or REASON_TOOL_FAILED)
        elif outcome.status == _Requirement.STALE:
            _add(stale, outcome.reason)
        else:
            _add(unverified, outcome.reason)

    if successes:
        return _Outcome(_Requirement.OK, call_id=successes[0].call_id)
    if missing_result:
        return _Outcome(_Requirement.RESULT_MISSING, REASON_TOOL_RESULT_MISSING)
    if failures:
        return _Outcome(_Requirement.FAILED, failures[0])
    if stale:
        return _Outcome(_Requirement.STALE, stale[0])
    if unverified or not trace_complete:
        return _Outcome(
            _Requirement.UNVERIFIED,
            unverified[0] if unverified else REASON_TOOL_TRACE_UNAVAILABLE,
        )
    return _Outcome(_Requirement.NOT_CALLED, REASON_TOOL_NOT_CALLED)


def _single_result_outcome(
    result: ToolEvidence, data_window: TimeWindow | None, now: datetime
) -> _Outcome:
    if result.ok is True:
        return _data_outcome(result, data_window, now)
    if result.ok is False:
        return _Outcome(_Requirement.FAILED, _tool_error_reason(result.error))
    return _Outcome(_Requirement.UNVERIFIED, REASON_TOOL_RESULT_MISSING)


def _artifact_outcome(
    kind: str,
    run_ids: Sequence[int],
    artifacts: Sequence[ArtifactEvidence],
    window: TimeWindow,
    trace_available: bool,
    now: datetime,
) -> _Outcome:
    run_id_set = set(run_ids)
    matching = tuple(
        artifact
        for artifact in artifacts
        if artifact.kind == kind and artifact.run_id in run_id_set
    )
    fresh = next(
        (
            artifact
            for artifact in matching
            if _in_window(artifact.created_at, window)
            and to_cn(artifact.created_at) <= to_cn(now)
        ),
        None,
    )
    if fresh is not None:
        return _Outcome(_Requirement.OK, artifact_id=fresh.artifact_id)
    if not trace_available:
        # 产物轨迹本身不可用：不能拿「只看到旧产物」推断本次没产出。
        return _Outcome(_Requirement.UNVERIFIED, REASON_ARTIFACT_TRACE_UNAVAILABLE)
    if matching:
        return _Outcome(_Requirement.STALE, REASON_ARTIFACT_NOT_IN_WINDOW)
    return _Outcome(_Requirement.MISSING, REASON_ARTIFACT_MISSING)


def _tool_error_reason(error: str | None) -> str:
    text = (error or "").lower()
    if "not_found" in text or "not found" in text or "unknown tool" in text:
        return REASON_TOOL_NOT_FOUND
    if "no_data" in text or "no data" in text:
        return REASON_TOOL_NO_DATA
    if "timeout" in text or "timed out" in text:
        return REASON_TOOL_TIMEOUT
    if "offline" in text or "connect" in text:
        return REASON_TOOL_OFFLINE
    if "forbidden" in text or "permission" in text or "unauthorized" in text:
        return REASON_TOOL_FORBIDDEN
    return REASON_TOOL_FAILED


def _run_failure_reason(run: RunEvidence) -> str:
    text = (run.failure_reason or "").lower()
    if "offline" in text or "connect" in text:
        return REASON_LISTENER_OFFLINE
    if "timeout" in text or "timed out" in text:
        return REASON_RUN_TIMEOUT
    if "no_data" in text or "no data" in text:
        return REASON_TOOL_NO_DATA
    if "not_found" in text or "not found" in text:
        return REASON_TOOL_NOT_FOUND
    if "blocked" in text:
        return REASON_RUN_BLOCKED
    return REASON_RUN_TIMEOUT if run.state == "timeout" else REASON_RUN_FAILED
