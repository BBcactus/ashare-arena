"""编排领域模型：Desk / Agenda / Note / Plan / Chat / Watch（`docs/agent-cycle-and-arena.md` §三）。

四张表就是 agent 的「外置大脑」：
- `desk`：当前立场（论点、盯什么、还有什么没想清楚、约束），**会被唤醒时先读**；
- `agenda`：惦记（到点要回答的问题），唤醒的来源之一；
- `note`：判断留痕（append-only，不写等于没判断过）；
- `plan`：待执行的意图（含触发/失效条件），状态机严格。

另加两张「人 ↔ agent」的表：
- `chat_message`：对话记录（用户指令 + agent 回复 + 系统提示），是 Agent Bridge 的 UI 端点；
- `watch_item`：自选（观察池，还没买的票），与「我的 → 持仓」区分。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso


class AgendaKind(StrEnum):
    PLAN = "plan"
    RISK = "risk"
    REVIEW = "review"
    RESEARCH = "research"
    OPPORTUNITY = "opportunity"


class AgendaStatus(StrEnum):
    PENDING = "pending"
    DUE = "due"
    DONE = "done"
    DROPPED = "dropped"


class PlanStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    TRIGGERED = "triggered"
    EXECUTED = "executed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"


# 计划状态机：只能沿这张图走，跳步直接拒（`agent-cycle-and-arena.md` §三）
PLAN_TRANSITIONS: dict[PlanStatus, frozenset[PlanStatus]] = {
    PlanStatus.DRAFT: frozenset({PlanStatus.ACTIVE, PlanStatus.INVALIDATED}),
    PlanStatus.ACTIVE: frozenset(
        {PlanStatus.TRIGGERED, PlanStatus.INVALIDATED, PlanStatus.EXPIRED}
    ),
    PlanStatus.TRIGGERED: frozenset(
        {PlanStatus.EXECUTED, PlanStatus.INVALIDATED, PlanStatus.EXPIRED}
    ),
    PlanStatus.EXECUTED: frozenset(),
    PlanStatus.INVALIDATED: frozenset(),
    PlanStatus.EXPIRED: frozenset(),
}

# 议程上限：防 agent 用 agenda 堆积无限唤醒（`agent-cycle-and-arena.md` §五）
MAX_PENDING_AGENDA = 50
# 笔记置信度门槛：写 note 必须带证据，confidence 落在 [0, 1]
MAX_NOTE_CHARS = 2000


@dataclass(frozen=True, slots=True)
class Desk:
    """当前立场。唤醒时第一眼读它，判断结束写回它。"""

    agent_id: UUID
    thesis: str
    watchlist: list[str]
    open_questions: list[str]
    constraints: dict
    last_review: date | None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AgendaItem:
    id: int
    agent_id: UUID
    kind: AgendaKind
    question: str
    due_at: datetime
    priority: int
    status: AgendaStatus
    created_by: str
    result_note_id: int | None = None
    created_at: datetime | None = None
    #: owner 在日历上留的正文（agent 自排的议程没有正文，恒 None）；到点随唤醒 payload 带给 agent
    body: str | None = None
    #: 承诺履约接线：绑定 `agent_commitment` 的实例行；普通议程恒 None（行为不改）。
    commitment_id: str | None = None
    #: dispatcher 实际投出的唤醒事件 id；未派发 / 过期未投时为 None，是「确知没跑」与
    #: 「没能核实」的分界证据。
    trigger_event_id: int | None = None
    dispatched_at: datetime | None = None
    #: 逾期提醒已发出的次数（首次到点派发不计）；达到上限后不再提醒，直到 agent 关闭。
    overdue_reminder_count: int = 0
    #: 最近一次逾期提醒的投递时刻；NULL 表示还没提醒过。用于间隔闸门与审计。
    last_overdue_reminded_at: datetime | None = None
    #: 系统自动收尾（逾期过窗 / 静音 / 撤权 / 承诺缺失等，不是 agent 显式 `agenda_done`）
    #: 的时刻；非 NULL 时该行 `done` 不能被当成 agent 的完成声明（item 622 复核缺陷 2）。
    auto_closed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Note:
    id: int
    agent_id: UUID
    subject: str
    claim: str
    evidence: str
    confidence: float
    as_of: datetime
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    plan_id: str
    agent_id: UUID
    thesis: str
    evidence: str
    triggers: dict
    sizing: dict
    stop: dict
    invalidations: list
    expiry: datetime | None
    status: PlanStatus
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def can_transition_to(self, target: PlanStatus) -> bool:
        return target in PLAN_TRANSITIONS[self.status]


@dataclass(frozen=True, slots=True)
class PlanStatusChange:
    """计划状态变更的一条留痕（落在 `audit_log`，见 `docs/observability.md`）。

    `from_status` 为空表示这条是创建（draft 起点）；`session_id` 是唤起 agent 的
    `wake:{id}` 会话号，用它可以回到那一轮 run_record（执行过程）。
    """

    plan_id: str
    from_status: str | None
    to_status: str
    at: datetime
    reason: str | None = None
    actor_type: str = "agent"
    actor_id: str | None = None
    session_id: str | None = None


class ChatRole(StrEnum):
    """一条对话消息的发出方。"""

    USER = "user"  # 人在场发的指令（`origin=human:{id}`，full 权限）
    AGENT = "agent"  # agent 的回复 / 动作播报
    SYSTEM = "system"  # 系统提示（风控拒单、熔断、超时等）


class WatchSource(StrEnum):
    """自选来源：agent 关注（desk 镜像，用户只读）/ 我的关注（用户自己加）。"""

    AGENT = "agent"
    USER = "user"


class WatchOnTrigger(StrEnum):
    """命中频率：每个交易日条件仍成立就再发一次 / 只发一次（命中即自过期）。"""

    EVERY = "every"
    ONCE = "once"


# 对话与自选的上限：防自选无限增长（聊天正文不再设字符硬上限，请求体大小由 HTTP 层兜底）
MAX_WATCH_ITEMS = 50


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """对话记录（append-only）：谁说的、说了什么、贯穿哪条 trace。"""

    id: int
    agent_id: UUID
    role: ChatRole
    content: str
    trace_id: str | None = None
    batch_id: str | None = None
    client_message_id: str | None = None
    meta: dict = field(default_factory=dict)
    created_at: datetime | None = None
    #: 单聊附件（由仓储批量补齐，和房间附件同构）
    attachments: list[ChatAttachment] = field(default_factory=list)
    #: 撤回时间（正文保留做审计，读侧按这个渲染「已撤回」，见 `docs/chat-ui.md` §4.4）
    recalled_at: datetime | None = None
    #: 谁撤的：`human:<user_id>` / `agent:<agent_id>`；群聊里不对外暴露，避免泄露动手的人
    recalled_by: str | None = None
    recalled_reason: str | None = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "role": self.role.value,
            "content": self.content,
            "trace_id": self.trace_id,
            "batch_id": self.batch_id,
            "client_message_id": self.client_message_id,
            "meta": dict(self.meta or {}),
            "attachments": [item.to_payload() for item in self.attachments],
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
            "recalled_at": to_beijing_iso(self.recalled_at) if self.recalled_at else None,
        }


@dataclass(frozen=True, slots=True)
class ActiveTurn:
    """该 agent 当前正在跑的一轮（`run_record.state=running` 的只读投影）。

    `batch_id` 是这一轮的 turn 事件流标识：人工指令是 `turn-{client_message_id}`，
    平台规则唤醒没有用户消息，按 run 主键派生 `turn-run-{run_id}`（见
    `shared/events/domain/turn_batch.py`）。前端只在有正在跑的轮次时才订阅它
    （`GET /api/v1/chat/active-turn`），跑完返回 `None`，不重放历史流。
    """

    batch_id: str
    session_id: str
    origin: str
    started_at: datetime
    #: 该 agent 在**当前对话**里的第几轮（1 起算）：「当前 run 之前已有的 run 数 + 1」。
    #: 对话口径：DM/自主轮按 `run_record.room_id IS NULL` 计数，群聊轮按同一 `room_id`
    #: 计数；失败/超时的轮也占一行（用户看得到那一轮），照算。
    turn_index: int


class ConversationEventKind(StrEnum):
    """turn 事件流的载荷：SSE 只回放这些。

    `cancel` 是**用户侧**请求（服务端写），listener 轮询到它就去杀 CLI；
    它不是终态——终态仍是 listener 回的 `error`（用户中断）。
    """

    DELTA = "delta"  # 增量文本
    # ACP 传输（listener/acp.py）写入的类型化事件：正文/思考/工具/用量是一等公民，
    # 不再靠解析 CLI stdout 猜。`text` 与 `delta` 同义（前端两个都收），新传输只发 `text`。
    TEXT = "text"
    THINKING = "thinking"  # 思考片段（payload.mode = delta | snapshot）
    TOOL_CALL = "tool_call"  # 工具调用开始（payload.call_id 配对）
    TOOL_RESULT = "tool_result"  # 工具调用结果（同 call_id 回填）
    USAGE = "usage"  # token 用量（轮内累计，前端整体替换）
    PROGRESS = "progress"  # 过程提示（工具调用、等待）
    DONE = "done"  # 本轮终态（服务端据此物化 agent 气泡）
    ERROR = "error"  # 本轮失败
    RESET = "reset"  # 覆盖已流式输出的内容（前端重绘全文）
    CANCEL = "cancel"  # 用户请求中断（等 listener 确认）
    # 结构化消息块（thinking / trade / quote），服务端 done 时汇总进 meta.blocks
    BLOCK = "block"


@dataclass(frozen=True, slots=True)
class AgentConversation:
    """一个 agent 的对话容器，持有事件序号水位。"""

    id: int
    agent_id: UUID
    title: str = ""
    last_sequence: int = 0
    #: `{cli_name: session_id}`——下一轮 `--resume` 用（`docs/agent-chat-latency.md` 优化项 C）
    cli_sessions: dict = field(default_factory=dict)
    #: ACP 会话复用开关（服务端配置，默认开；`ARENA_ACP_REUSE` 是本机覆盖）
    acp_reuse_enabled: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConversationEvent:
    """turn 事件：可回放、可去重（source_event_id）、按 sequence 单调。"""

    id: int
    conversation_id: int
    batch_id: str
    sequence: int
    kind: ConversationEventKind
    payload: dict = field(default_factory=dict)
    source_event_id: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WatchItem:
    """自选（观察池）：关注的票，还没买。

    `conditions` 支持阈值（`{"metric","op","value"}`，多条 AND）与状态派生事件
    （`{"event"}`，只个股，多条 OR），`[]` 表示个股只判客观涨跌停；`on_trigger`
    决定命中后是否再发；`expires_at` 过后不再评估且列表默认隐藏（`once` 命中后
    由评估器置为当前时间，等于「命中即自过期」）。
    """

    id: int
    agent_id: UUID
    code: str
    name: str
    source: WatchSource
    note: str = ""
    created_at: datetime | None = None
    conditions: list[dict] = field(default_factory=list)
    on_trigger: WatchOnTrigger = WatchOnTrigger.EVERY
    expires_at: datetime | None = None
    # 创建时的行情快照（拿不到行情则 None，不拿 0 冒充）；
    # 「加入后涨跌幅」 = (现价 - add_price) / add_price，由前端派生，不落库。
    add_price: Decimal | None = None
    add_change_pct: Decimal | None = None
    add_quote_at: datetime | None = None


class RoomSender(StrEnum):
    """房间消息的发出方：用户、agent、系统（@ 未命中 / 成员离线等提示）。"""

    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"


# 房间约束：一条消息最多唤醒几个 agent、上下文带多少条（单条消息不设字符硬上限）
MAX_ROOM_MEMBERS = 8
ROOM_CONTEXT_MESSAGES = 10
#: 房间回复模式（`docs/chat-ui.md` §5、`docs/proposal-agent-collaboration.md` §4 S4）：
#: - `mention`：只有 `@名字` / `@all` 才唤醒（历史行为，默认）；
#: - `digest`：免 @，每条消息都进摘要，按 [`DIGEST_WINDOW_SECONDS`] 合并成一条
#:   `room.digest` 投给每个成员 —— 群聊刷屏不再变成 N 次全量唤醒。
REPLY_MODE_MENTION = "mention"
REPLY_MODE_DIGEST = "digest"
REPLY_MODES = frozenset({REPLY_MODE_MENTION, REPLY_MODE_DIGEST})
#: digest 模式的最小唤醒间隔：同一 agent 在同一房间 10 分钟内最多被摘要唤醒 1 次
#: （`proposal-agent-collaboration.md` §4 S4 done-means）。
DIGEST_WINDOW_SECONDS = 600
#: 档位：房间级、存库（`chat_room.digest_window_seconds`），切换后下一条消息即生效。
#: 10 分钟是 S4a 的历史默认，1 小时给「不追盘中细碎讨论」的房间。
DIGEST_WINDOW_1H = 3600
DIGEST_WINDOW_CHOICES = (DIGEST_WINDOW_SECONDS, DIGEST_WINDOW_1H)
#: 对外的档位名（REST/MCP/UI 共用同一套词，不各自叫「10min」「600s」）
DIGEST_TIER_LABELS = {
    DIGEST_WINDOW_SECONDS: "digest:10m",
    DIGEST_WINDOW_1H: "digest:1h",
}
#: 系统活动行（digest 投递记录 / agent 显式跳过）的 `meta.kind`。
#: 它们进消息流给 UI 做聚合展示，但不是「短信」：不计未读、不覆盖会话列表摘要、
#: 不进 agent 的 `room_context`（否则摘要会把自己上一轮的投递记录又摘进去）。
ROOM_DIGEST_ACTIVITY = "room.digest"
ROOM_NOOP_ACTIVITY = "room.noop"
ROOM_ACTIVITY_KINDS = (ROOM_DIGEST_ACTIVITY, ROOM_NOOP_ACTIVITY)
#: 会话列表里的摘要是单行，80 字足够（`chat-ui.md` §4.2）
PREVIEW_CHARS = 80
#: 引用块只带原文前 200 字，避免列表被长消息撑爆
REPLY_SNAPSHOT_CHARS = 200
#: 撤回窗口：自己发的消息 2 分钟内可撤（`chat-ui.md` §4.4）
RECALL_WINDOW_SECONDS = 120
#: 附件限制（P2）：单文件 10MB / 单条 8 个 / 单条合计 20MB
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 8
MAX_ATTACHMENTS_TOTAL_BYTES = 20 * 1024 * 1024
ATTACHMENT_MIME_ALLOWLIST = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/csv",
        "text/plain",
        "text/markdown",
        "application/json",
    }
)


@dataclass(frozen=True, slots=True)
class ChatRoom:
    """群聊房间（`docs/agent-lifecycle.md` §7.5）：owner 建，成员只放自己的 agent。"""

    id: int
    owner_user_id: UUID
    name: str
    kind: str = "group"
    agent_ids: list[UUID] = field(default_factory=list)
    #: 回复模式：`mention`（只有 @ 唤醒，默认）/ `digest`（免 @，按窗口合并成 room.digest）
    reply_mode: str = REPLY_MODE_MENTION
    #: digest 档位窗口（秒）：只有 `reply_mode=digest` 时有意义，切回 mention 也保留
    digest_window_seconds: int = DIGEST_WINDOW_SECONDS
    created_at: datetime | None = None
    #: 最后一条消息时间 + 摘要（列表排序与「最近说了什么」，发消息时同事务更新）
    last_message_at: datetime | None = None
    last_message_preview: str | None = None
    #: 用户已读游标（消息 id 单调递增，直接当游标用，不引入 seq）
    owner_last_read_seq: int = 0
    archived_at: datetime | None = None
    #: 派生字段：未读条数（`chat-ui.md` §2.4）、最后一条消息摘要
    unread: int = 0
    last_message: dict | None = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "owner_user_id": self.owner_user_id,
            "name": self.name,
            "kind": self.kind,
            "agent_ids": list(self.agent_ids),
            "reply_mode": self.reply_mode,
            "digest_window_seconds": self.digest_window_seconds,
            # 派生档位名：mention 房没有档位；digest 房对外只暴露 `digest:10m|digest:1h`
            "digest_tier": (
                DIGEST_TIER_LABELS.get(self.digest_window_seconds)
                if self.reply_mode == REPLY_MODE_DIGEST
                else None
            ),
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
            "last_message_at": (
                to_beijing_iso(self.last_message_at) if self.last_message_at else None
            ),
            "last_message_preview": self.last_message_preview,
            "owner_last_read_seq": self.owner_last_read_seq,
            "archived_at": to_beijing_iso(self.archived_at) if self.archived_at else None,
            "unread": self.unread,
            "last_message": dict(self.last_message) if self.last_message else None,
        }


@dataclass(frozen=True, slots=True)
class ReplySnapshot:
    """引用回复的快照（一次 join 取回，前端直接渲染引用块）。"""

    id: int
    sender: RoomSender
    sender_id: UUID | None
    sender_name: str
    content: str
    recalled: bool = False

    def to_payload(self) -> dict:
        # 被引用消息撤回后**不下发原文**：payload 是前端 / agent / 第三方脚本直接消费的面，
        # 带着原文等于没撤。原文仍留在库里供审计（DB 一个字节都不动），读侧只看 `recalled`。
        return {
            "id": self.id,
            "sender": self.sender.value,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "content": "" if self.recalled else self.content,
            "recalled": self.recalled,
        }


@dataclass(frozen=True, slots=True)
class ChatAttachment:
    """单聊消息附件（与房间附件同构，只是下载路由在 `/chat/attachments/{id}`）。"""

    id: int
    message_id: int
    kind: str  # image | file
    name: str
    size_bytes: int
    mime: str
    storage_key: str
    created_at: datetime | None = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "message_id": self.message_id,
            "kind": self.kind,
            "name": self.name,
            "size_bytes": self.size_bytes,
            "mime": self.mime,
            "url": f"/api/v1/chat/attachments/{self.id}",
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
        }


@dataclass(frozen=True, slots=True)
class RoomAttachment:
    """房间消息附件（`docs/chat-ui.md` §4.3）：图片内联，其余按文件卡片渲染。"""

    id: int
    message_id: int
    kind: str  # image | file
    name: str
    size_bytes: int
    mime: str
    storage_key: str
    created_at: datetime | None = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "message_id": self.message_id,
            "kind": self.kind,
            "name": self.name,
            "size_bytes": self.size_bytes,
            "mime": self.mime,
            "url": f"/api/v1/rooms/attachments/{self.id}",
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
        }


@dataclass(frozen=True, slots=True)
class RoomMessage:
    """房间消息：user / agent / system 共用一条流，前端按 sender 渲染。"""

    id: int
    room_id: int
    sender: RoomSender
    sender_id: UUID | None
    content: str
    batch_id: str | None = None
    meta: dict = field(default_factory=dict)
    created_at: datetime | None = None
    #: 引用回复的目标 id 与快照（快照由仓储一次 join 取回）
    reply_to_id: int | None = None
    reply_to: ReplySnapshot | None = None
    #: 服务端解析出的被 @ 的 agent（便于回放与前端高亮）
    mentions: list[UUID] = field(default_factory=list)
    #: 撤回时间（内容保留做审计）
    recalled_at: datetime | None = None
    #: 谁撤的：`human:<user_id>` / `agent:<agent_id>`；不对外暴露，避免群聊里泄露是谁动的手
    recalled_by: str | None = None
    recalled_reason: str | None = None
    #: 附件（仓储按 message_id 批量取回）
    attachments: list[RoomAttachment] = field(default_factory=list)
    #: 瞬态标记（不落库、不进 payload）：本次 `append_message` 是否命中去重、返回的是旧消息。
    #: 用例层据此判断「副作用（事件 / touch_room / 附件）是否已在真正插入的那次发生」。
    deduped: bool = False

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "room_id": self.room_id,
            "sender": self.sender.value,
            "sender_id": self.sender_id,
            "content": self.content,
            "batch_id": self.batch_id,
            "meta": dict(self.meta or {}),
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
            "reply_to_id": self.reply_to_id,
            "reply_to": self.reply_to.to_payload() if self.reply_to else None,
            "mentions": list(self.mentions or []),
            "recalled_at": to_beijing_iso(self.recalled_at) if self.recalled_at else None,
            "attachments": [item.to_payload() for item in self.attachments or []],
        }


@dataclass(frozen=True, slots=True)
class RecallActor:
    """撤回的操作者（`docs/chat-ui.md` §4.4 权限矩阵）。

    两种来源：
    - 人（JWT）：`user_id` 是自己，`owned_agent_ids` 是他名下 agent —— 能撤自己发的，
      也能撤自己 agent 发的（归属用 `agent.owner_user_id` 判定，登录时已按归属过滤，
      不靠消息里的身份字符串猜）；
    - agent（apikey）：只有 `agent_id`，只能撤自己发的。

    撤回是**纠错**不是下单：不受 held 权限限制（held 的 agent 一样能撤自己 2 分钟内的消息）。
    """

    user_id: UUID | None = None
    agent_id: UUID | None = None
    owned_agent_ids: frozenset[UUID] = frozenset()

    @property
    def is_human(self) -> bool:
        return self.user_id is not None

    @property
    def audit_label(self) -> str:
        """落库用的操作者标识：`human:<user_id>` / `agent:<agent_id>`。"""
        if self.user_id is not None:
            return f"human:{self.user_id}"
        return f"agent:{self.agent_id}"

    def may_recall_agent_message(self, agent_id: UUID) -> bool:
        """agent 发的消息：agent 身份只能撤自己的，人只能撤自己名下 agent 的。"""
        if self.is_human:
            return agent_id in self.owned_agent_ids
        return self.agent_id is not None and self.agent_id == agent_id


def room_message_recallable(message: RoomMessage, actor: RecallActor) -> bool:
    """群聊消息的撤回权限（不含时间窗口，窗口由用例判）。"""
    if message.sender is RoomSender.USER:
        return actor.is_human and message.sender_id == actor.user_id
    if message.sender is RoomSender.AGENT:
        return actor.may_recall_agent_message(message.sender_id)
    return False  # system：系统提示谁都不能撤


def direct_message_recallable(message: ChatMessage, actor: RecallActor) -> bool:
    """单聊消息的撤回权限（不含时间窗口）。

    单聊没有 sender_id 列：`role=agent` 的发出方就是这个会话的 agent，
    `role=user` 的发出方是**该 agent 的归属用户**——所以人这边要按 agent 归属判。
    """
    if message.role is ChatRole.AGENT:
        return actor.may_recall_agent_message(message.agent_id)
    if message.role is ChatRole.USER:
        return actor.is_human and message.agent_id in actor.owned_agent_ids
    return False  # system：系统提示谁都不能撤


class AgentTaskStatus(StrEnum):
    """agent 任务状态机（`docs/proposal-agent-collaboration.md` §2.4）。

    pending（已派发）→ accepted / declined；accepted → done / failed。
    declined / done / failed 是终态；accepted 只能由**目标 agent** 自己推进。
    """

    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    DONE = "done"
    FAILED = "failed"


TASK_TRANSITIONS: dict[AgentTaskStatus, frozenset[AgentTaskStatus]] = {
    AgentTaskStatus.PENDING: frozenset(
        {AgentTaskStatus.ACCEPTED, AgentTaskStatus.DECLINED}
    ),
    AgentTaskStatus.ACCEPTED: frozenset(
        {AgentTaskStatus.DONE, AgentTaskStatus.FAILED}
    ),
    AgentTaskStatus.DECLINED: frozenset(),
    AgentTaskStatus.DONE: frozenset(),
    AgentTaskStatus.FAILED: frozenset(),
}

#: 标题/说明/结果的长度上限（落库前截断不静默丢内容：超了直接拒，让调用方改）
MAX_TASK_TITLE_CHARS = 120
MAX_TASK_BRIEF_CHARS = 2000
MAX_TASK_RESULT_CHARS = 2000


def task_can_transition(current: AgentTaskStatus, target: AgentTaskStatus) -> bool:
    """状态机是否允许这一步（跳步/回退一律 False，由用例抛 `task.invalid_state`）。"""
    return target in TASK_TRANSITIONS.get(current, frozenset())


@dataclass(frozen=True, slots=True)
class AgentTask:
    """一条 agent 任务：发起方 → 目标方，带 depth 与回执。

    depth 从 0 起：A→B 是 0，B→C 是 1，C→D 是 2。再往下（=3）拒绝——防 A→B→A 的
    无限接力。`parent_task_id` 只用于算 depth 与追溯，不表示子任务能继承父任务的
    权限：目标 agent 永远按自己的 mandate 行事。
    """

    id: int
    from_agent_id: UUID
    to_agent_id: UUID
    title: str
    brief: str
    status: AgentTaskStatus
    depth: int
    parent_task_id: int | None = None
    deadline: datetime | None = None
    decline_reason: str | None = None
    result: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    from_agent_name: str | None = None
    to_agent_name: str | None = None

    def to_payload(self) -> dict:
        """对外统一形状（MCP / REST / owner 面板共用）。时间统一北京时间 ISO。"""
        return {
            "id": self.id,
            "from_agent_id": self.from_agent_id,
            "from_agent_name": self.from_agent_name,
            "to_agent_id": self.to_agent_id,
            "to_agent_name": self.to_agent_name,
            "title": self.title,
            "brief": self.brief,
            "status": self.status.value,
            "depth": self.depth,
            "parent_task_id": self.parent_task_id,
            "deadline": to_beijing_iso(self.deadline),
            "decline_reason": self.decline_reason,
            "result": self.result,
            "created_at": to_beijing_iso(self.created_at),
            "updated_at": to_beijing_iso(self.updated_at),
        }
