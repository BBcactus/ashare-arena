"""编排领域持久化表（desk / agenda_item / note / plan / chat_message / conversation / watch_item）。"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    desc,
    func,
    text,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import CONFIDENCE, ID, SMALLINT, TEXT, TZ
from app.shared.infra.db import Base


class Desk(Base):
    """agent 当前立场：每个 agent 一行。"""

    __tablename__ = "desk"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    thesis: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    watchlist: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    open_questions: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    constraints: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    last_review: Mapped[date | None] = mapped_column(Date)
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentCommitment(Base):
    """一条明确承诺的父记录（承诺履约链路，`docs/design/agent-proactive-memory.md`）。

    子行是 `agenda_item` 的**具体一次**（一次承诺一行；每交易日承诺每个交易日一行）。
    只有父记录 + 持久化 agenda 回执同时存在，才允许对用户说「已安排」；只写文件 / 口头
    答应 / 预览都没有这个父记录。判定逻辑在 `agent/domain/commitment.py`，这里只存事实。
    """

    __tablename__ = "agent_commitment"
    __table_args__ = (
        Index("ix_agent_commitment_agent_due", "agent_id", "due_at"),
        Index("ix_agent_commitment_agent_owner", "agent_id", "owner_user_id"),
        CheckConstraint(
            "cadence_weekday IS NULL OR (cadence_weekday BETWEEN 1 AND 7)",
            name="cadence_weekday",
        ),
    )

    id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: 创建时的归属用户快照；NULL = 平台公共 agent。
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    room_id: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(TEXT, nullable=False)
    cadence: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 仅 weekly 承诺使用：ISO 周几（1=周一…7=周日，北京时间）；其它节奏为 NULL。
    cadence_weekday: Mapped[int | None] = mapped_column(SMALLINT)
    #: 一次性 = 触发时刻；每交易日 = 首日日期 + 每日时刻；周度 = 生效锚点 + 周期时刻（北京时间解释）。
    due_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    execution_window_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("3600")
    )
    required_tools: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    required_artifacts: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    data_window_start: Mapped[datetime | None] = mapped_column(TZ)
    data_window_end: Mapped[datetime | None] = mapped_column(TZ)
    source_message_id: Mapped[int | None] = mapped_column(ID)
    reply_message_id: Mapped[int | None] = mapped_column(ID)
    created_by: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'agent'"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    canceled_at: Mapped[datetime | None] = mapped_column(TZ)
    superseded_by: Mapped[str | None] = mapped_column(TEXT)
    superseded_at: Mapped[datetime | None] = mapped_column(TZ)


class AgentReadOnlyTool(Base):
    """owner 授权的自建只读工具**引用**（只存名字，不存命令 / 脚本 / URL）。"""

    __tablename__ = "agent_readonly_tool"
    __table_args__ = (
        UniqueConstraint("agent_id", "name", name="uq_agent_readonly_tool_agent_name"),
        Index("ix_agent_readonly_tool_agent", "agent_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    label: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(TZ)


class AgendaItem(Base):
    """议程：到点要回答的问题（唤醒来源之一）。"""

    __tablename__ = "agenda_item"
    __table_args__ = (
        Index("ix_agenda_item_agent_due", "agent_id", "status", "due_at"),
        # 同一承诺同一次触发只能有一行：并发派发 / 重启 / 重复请求由数据库兜底。
        Index(
            "uq_agenda_item_commitment_due",
            "commitment_id",
            "due_at",
            unique=True,
            postgresql_where=text("commitment_id IS NOT NULL"),
        ),
        Index("ix_agenda_item_commitment", "commitment_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # plan/risk/review/research/opportunity
    question: Mapped[str] = mapped_column(TEXT, nullable=False)
    due_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    priority: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'pending'")
    )  # pending/due/done/dropped
    created_by: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'agent'"))
    #: owner 在日历上留的正文（≤2000 字）；agent 自排的议程为空
    body: Mapped[str | None] = mapped_column(TEXT)
    result_note_id: Mapped[int | None] = mapped_column(ID)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: 非空 = 这条议程是某条承诺的一次实例；普通议程恒 NULL，行为完全不变。
    commitment_id: Mapped[str | None] = mapped_column(TEXT)
    #: dispatcher 实际投出的事件 id；NULL + 已过期 = 确知没有可重放的唤醒。
    trigger_event_id: Mapped[int | None] = mapped_column(ID)
    dispatched_at: Mapped[datetime | None] = mapped_column(TZ)
    #: 逾期未关闭时的再提醒计数（首次到点派发不计）与最近提醒时刻。
    overdue_reminder_count: Mapped[int] = mapped_column(
        SMALLINT, nullable=False, server_default=text("0")
    )
    last_overdue_reminded_at: Mapped[datetime | None] = mapped_column(TZ)
    #: 系统自动收尾时刻（非 agent 显式 agenda_done）：不产生完成声明，仍由后台核验通知。
    auto_closed_at: Mapped[datetime | None] = mapped_column(TZ)


class Note(Base):
    """判断留痕（append-only）：subject + claim + evidence + confidence。"""

    __tablename__ = "note"
    __table_args__ = (
        Index("ix_note_agent_created", "agent_id", "created_at"),
        Index("ix_note_subject", "subject"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    subject: Mapped[str] = mapped_column(TEXT, nullable=False)
    claim: Mapped[str] = mapped_column(TEXT, nullable=False)
    evidence: Mapped[str] = mapped_column(TEXT, nullable=False)
    confidence: Mapped[float] = mapped_column(CONFIDENCE, nullable=False)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class Plan(Base):
    """待执行的意图：thesis/triggers/sizing/stop/invalidations 五段式。"""

    __tablename__ = "plan"
    __table_args__ = (
        Index("ix_plan_agent_status", "agent_id", "status"),
        Index("ix_plan_expiry", "expiry"),
    )

    plan_id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    thesis: Mapped[str] = mapped_column(TEXT, nullable=False)
    evidence: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    triggers: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    sizing: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    stop: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    invalidations: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    expiry: Mapped[datetime | None] = mapped_column(TZ)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'draft'"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ChatMessage(Base):
    """对话记录（append-only）：前端「对话」栏 = Agent Bridge 的一个 UI 端点。"""

    __tablename__ = "chat_message"
    __table_args__ = (
        Index("ix_chat_message_agent_id", "agent_id", "id"),
        # 一个 turn 的 agent 回复只能物化一次（listener 重发 done 不产生重复气泡）
        Index(
            "uq_chat_message_agent_batch",
            "agent_id",
            "batch_id",
            unique=True,
            postgresql_where=text("role = 'agent' AND batch_id IS NOT NULL"),
        ),
        # 前端重试同一条消息不产生重复 user 气泡
        Index(
            "uq_chat_message_client_id",
            "agent_id",
            "client_message_id",
            unique=True,
            postgresql_where=text("client_message_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    role: Mapped[str] = mapped_column(TEXT, nullable=False)  # user/agent/system
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    batch_id: Mapped[str | None] = mapped_column(TEXT)
    client_message_id: Mapped[str | None] = mapped_column(TEXT)
    meta: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: 撤回（`docs/chat-ui.md` §4.4）：正文保留做审计，只在读侧渲染「已撤回」
    recalled_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    #: 谁撤的：`human:<user_id>` / `agent:<agent_id>`
    recalled_by: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    recalled_reason: Mapped[str | None] = mapped_column(TEXT, nullable=True)


class ChatQueueItemRow(Base):
    """持久化对话队列（`docs/plan/chat-queue-interrupt-contract-2026-12-18.md` §2）。

    单聊/群聊共用一张表：``scope`` 区分、``agent_id`` 归属；每一行对应「一条用户消息
    对一个 agent 的一次投递」。状态机 ``queued → claimed → sent``，失败 ``failed``，
    用户取消 ``cancelled``；``claimed`` 租约过期由 dispatcher 回收，保证服务重启恢复。
    唯一键 ``idempotency_key`` 让同 ``client_message_id`` 重试不产生第二条队列项/
    第二次事件副作用。
    """

    __tablename__ = "chat_queue_item"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_chat_queue_item_idempotency"),
        Index("ix_chat_queue_agent_status_id", "agent_id", "status", "id"),
        Index("ix_chat_queue_scope_room_status_id", "scope", "room_id", "status", "id"),
        Index(
            "uq_chat_queue_priority_order",
            "agent_id",
            "priority_order",
            unique=True,
            postgresql_where=text("priority_order IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    scope: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'dm'"))
    room_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    client_message_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    chat_message_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    room_message_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    attachments: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    queue_mode: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'one-by-one'"))
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'queued'"))
    batch_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    dispatch_batch_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    event_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    origin: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'human'"))
    trace_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    error_code: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    error_message: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    attempts: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    lease_until: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    #: 乐观并发版本：编辑/提升/状态变更都 +1，CAS 用（item 537）
    version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    #: 提升顺序号（同一 agent 单调递增，None=普通队列项）；只影响当前轮结束后的领取顺序
    priority_order: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class AgentConversation(Base):
    """人机对话的容器：每个 agent 一行，持有 turn 事件的单调序号。"""

    __tablename__ = "agent_conversation"

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, unique=True)
    title: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    # 由 `UPDATE ... last_sequence = last_sequence + N RETURNING` 原子分配
    last_sequence: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    #: `{cli_name: session_id}`——listener 下一轮 `--resume` 续用（省一次上下文重灌）
    cli_sessions: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: ACP 会话复用开关（服务端配置，默认开；listener 的 `ARENA_ACP_REUSE` 是本机覆盖）
    acp_reuse_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    #: 会话策略（`docs/design/agent-proactive-memory.md` §2.8）：
    #: `{mode: continuous|daily|idle, idle_minutes, rotate_tokens, handoff_turns}`。
    #: 复用开关仍走 `acp_reuse_enabled`（老字段保留兼容），这里只管「何时重建」。
    session_policy: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: listener 上报的最近一次换会话原因：`{at, reason, mode, transport, session_id}`。
    #: 只写短原因，不复制 prompt/私聊正文；用户端与 Admin 用它回答「为什么换了」。
    session_last_switch: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentModelSelection(Base):
    """逐 agent 的 ACP 模型选择，独立于会话记录（`cli_sessions`）与 session id。

    - `selected_value`：owner 显式选择的 ACP `model` select 值（不透明字符串）；
    - `config_options` / `config_options_observed` / `observed_at`：最近一次 listener
      从执行端握手观测到的广告目录与是否真的返回了 `configOptions`（三态依据）；
    - 选择不改会话映射、不触发重建，由 listener 在后续轮的
      `session/set_config_option` 发到执行端。
    """

    __tablename__ = "agent_model_selection"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    selected_value: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    config_options: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    config_options_observed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    observed_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    observed_transport: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    observed_cli: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    #: 观测来源（item 551）：`turn_session` / `preflight_session_options`；旧行为空串。
    observed_source: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    #: 手动刷新预检请求时间/确认时间（item 551）：请求 > 确认即 pending，由 listener 心跳领取。
    refresh_requested_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    refresh_acked_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentConversationEvent(Base):
    """turn 内的事件流（delta/progress/done/error/reset）：SSE 回放的唯一来源。"""

    __tablename__ = "agent_conversation_events"
    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence", name="uq_conversation_event_seq"),
        UniqueConstraint("source_event_id", name="uq_conversation_event_source"),
        Index("ix_conversation_event_batch", "conversation_id", "batch_id", "sequence"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ID, ForeignKey("agent_conversation.id", ondelete="CASCADE"), nullable=False
    )
    batch_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    sequence: Mapped[int] = mapped_column(ID, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # delta/progress/done/error/reset
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # listener 侧生成的事件 id（重发幂等，重复即丢弃）
    source_event_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class WatchItem(Base):
    """自选（观察池）：source=agent 是 desk 镜像（用户只读），source=user 是用户自己加的。"""

    __tablename__ = "watch_item"
    __table_args__ = (
        UniqueConstraint("agent_id", "code", "source", name="uq_watch_item_owner"),
        Index("ix_watch_item_agent_source", "agent_id", "source"),
        CheckConstraint("agent_id IS NOT NULL OR owner_user_id IS NOT NULL", name="watch_has_owner"),
        Index("uq_watch_personal_owner_code", "owner_user_id", "code", unique=True, postgresql_where=text("agent_id IS NULL")),
        CheckConstraint("on_trigger in ('every','once')", name="on_trigger"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'user'"))
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    conditions: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    on_trigger: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'every'"))
    expires_at: Mapped[datetime | None] = mapped_column(TZ)
    # 创建时的行情快照：加入价 / 加入时涨跌幅（ratio）/ 行情时间。
    # 写入后不再更新；「加入后涨跌幅」由前端用现价与 add_price 现算，不落库。
    add_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    add_change_pct: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    add_quote_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ChatRoom(Base):
    """群聊房间：用户（owner）建，成员是自己名下的若干 agent（`docs/agent-lifecycle.md` §7.5）。"""

    __tablename__ = "chat_room"
    __table_args__ = (
        Index("ix_chat_room_owner", "owner_user_id"),
        # 会话列表排序：最近有消息的排前面，没消息的靠后（NULLS LAST）
        Index(
            "ix_chat_room_owner_last_message",
            "owner_user_id",
            text("last_message_at DESC NULLS LAST"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'group'"))
    #: 回复模式：`mention`（只有 @ 唤醒，历史行为）/ `digest`（免 @，按窗口合并）
    reply_mode: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'mention'")
    )
    #: digest 档位窗口（秒）：10 分钟 / 1 小时；切回 mention 也保留，改回 digest 不用重选
    digest_window_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("600")
    )
    #: 最后一条消息的时间与摘要（发消息时同事务更新，列表直接读，不再 join 消息表）
    last_message_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    last_message_preview: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    #: 用户已读游标（用户恒为房主、不入 chat_room_member，所以放房间表）
    owner_last_read_seq: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("0")
    )
    #: 解散时间（软删，列表过滤）
    archived_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ChatRoomMember(Base):
    """房间成员（目前只有 agent；用户是 owner，不入表）。"""

    __tablename__ = "chat_room_member"
    __table_args__ = (Index("ix_chat_room_member_agent", "agent_id"),)

    room_id: Mapped[int] = mapped_column(ID, primary_key=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    role: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'agent'"))
    joined_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ChatRoomMessage(Base):
    """房间消息（append-only）：user / agent / system 三方共用一个流。"""

    __tablename__ = "chat_room_message"
    __table_args__ = (
        Index("ix_chat_room_message_room", "room_id", "id"),
        # 去重幂等的最终防线（审计 P1-1）：应用层 check-then-insert 在并发下会重复落库，
        # 同 (room_id, dedupe_key) 只允许一条；`append_message` 撞索引时回查返回旧消息
        Index(
            "ux_chat_room_message_dedupe",
            "room_id",
            text("(meta ->> 'dedupe_key')"),
            unique=True,
            postgresql_where=text("meta ? 'dedupe_key'"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    room_id: Mapped[int] = mapped_column(ID, nullable=False)
    sender_type: Mapped[str] = mapped_column(TEXT, nullable=False)  # user/agent/system
    sender_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 引用回复：指向同房间另一条消息（撤回后仍保留，前端显示「原消息已撤回」）
    reply_to_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    #: 服务端解析出的被 @ 的 agent_id 列表（便于回放与前端高亮）
    mentions: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    #: 撤回时间（内容保留做审计，前端渲染「该消息已撤回」）
    recalled_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    #: 谁撤的：`human:<user_id>` / `agent:<agent_id>`（审计用，不对外暴露）
    recalled_by: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    recalled_reason: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    meta: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ChatRoomAttachment(Base):
    """房间消息附件（P2）：图片 / 文件，落盘路径不对外暴露，下载走鉴权路由。"""

    __tablename__ = "chat_room_attachment"
    __table_args__ = (Index("ix_chat_room_attachment_message", "message_id"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ID, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # image / file
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    size_bytes: Mapped[int] = mapped_column(ID, nullable=False)
    mime: Mapped[str] = mapped_column(TEXT, nullable=False)
    storage_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class DmAttachment(Base):
    """单聊消息附件：和房间附件同构，挂在 `chat_message` 上（下载走 `/chat/attachments/{id}`）。"""

    __tablename__ = "dm_attachment"
    __table_args__ = (Index("ix_dm_attachment_message", "message_id"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ID, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # image / file
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    size_bytes: Mapped[int] = mapped_column(ID, nullable=False)
    mime: Mapped[str] = mapped_column(TEXT, nullable=False)
    storage_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ChatDmRead(Base):
    """单聊已读游标：某用户对某个 agent 的私聊读到第几条消息（`docs/chat-ui.md` §2.2）。

    主键 `(principal_id, agent_id)`——用户与 agent 的私聊是 1:1 的一条流，游标只需一个
    单调递增的消息 id。没有记录即「从未读过」，未读从第一条算起。
    """

    __tablename__ = "chat_dm_read"
    __table_args__ = (Index("ix_chat_dm_read_agent", "agent_id"),)

    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    last_read_id: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentTask(Base):
    """agent 任务板（`docs/proposal-agent-collaboration.md` §2.4 / item 111 S5）。

    depth 用父子链在写入时算好落库（不在读时递归）：调用方派生子任务时带
    `parent_task_id`，用例读父任务 depth +1，超过上限直接拒。读侧永远只看这一列，
    不会因为父任务被删/改而漂移。
    """

    __tablename__ = "agent_task"
    __table_args__ = (
        Index("ix_agent_task_to_status", "to_agent_id", "status", "created_at"),
        Index("ix_agent_task_from_created", "from_agent_id", "created_at"),
        Index("ix_agent_task_parent", "parent_task_id"),
        CheckConstraint(
            "status in ('pending','accepted','declined','done','failed')", name="status"
        ),
        CheckConstraint("depth >= 0", name="depth_non_negative"),
        CheckConstraint("from_agent_id <> to_agent_id", name="not_self"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    from_agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    to_agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    title: Mapped[str] = mapped_column(TEXT, nullable=False)
    brief: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'pending'")
    )
    depth: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("0"))
    parent_task_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    deadline: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    decline_reason: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    result: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    trace_id: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RunPrompt(Base):
    """一轮唤醒实际使用的 prompt 快照（`docs/prompt-management.md` §5）。

    **只增不改**：写入用 `ON CONFLICT DO NOTHING`，同一 `(agent_id, session_id, variant,
    attempt)` 永远只有第一条。正文含 agent 私有上下文（持仓、笔记），只给 admin 读，
    普通日志不得打印。
    """

    __tablename__ = "run_prompt"
    __table_args__ = (
        Index("uq_run_prompt_turn", "agent_id", "session_id", "variant", "attempt",
              unique=True, postgresql_where=text("run_id IS NULL")),
        Index("uq_run_prompt_attempt", "agent_id", "run_id", "session_id", "variant", "attempt",
              unique=True, postgresql_where=text("run_id IS NOT NULL")),
        Index(
            "ix_run_prompt_agent_time",
            "agent_id",
            desc("ingested_at"),
            desc("id"),
        ),
        Index("ix_run_prompt_session", "session_id"),
        Index("ix_run_prompt_sha", "content_sha256"),
        # 按「CLI 会话」聚合（item 243 S1b）：一个会话里发了几轮、其中几次走了全量。
        # 老行 context_session_id 是 NULL（真值不可知，不回填），聚合时单独一组。
        Index(
            "ix_run_prompt_context_session",
            "agent_id",
            "context_session_id",
            desc("ingested_at"),
        ),
        Index("ix_run_prompt_batch", "batch_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    #: 不建跨域外键（`docs/prompt-management.md` §5.1）：run 记录在 shared.events
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    run_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    session_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    batch_id: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    variant: Mapped[str] = mapped_column(TEXT, nullable=False)  # full / resume
    attempt: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("0"))
    used: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    fallback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    rotated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    transport: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    cli: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    listener_version: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    origin: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    access: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'held'"))
    trigger_event_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    content_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 服务端自己算（忽略客户端上报），用于跨会话比对同一段文本
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    sections: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    #: 静态段走的通道（item 227）：acp_session_new / cli_flag / inline / reused。
    #: NULL = 老 listener 没上报，**不等于 inline**（历史行的真值未知）。
    system_channel: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    #: 进 system 段的字数；inline 时为 0（静态段仍在 content 里），未上报为 NULL。
    system_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 本轮**实际使用**的 CLI 会话 id（item 243 S1b）：ACP 是 `session/new` 返回 /
    #: `session/load` 成功的 id，CLI 是 `--resume` 的会话号。NULL = 本轮没有会话
    #: （inline / 起进程就失败）**或**老 listener 不上报——两种都不可知，不回填。
    context_session_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    #: 列名是 `session`（文档 DDL），属性叫 session_info 以避免和 ORM Session 混淆
    session_info: Mapped[dict] = mapped_column(
        "session", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    reported_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class AgentMemoryFile(Base):
    """agent 记忆文件的服务端快照（`docs/agent-memory.md` §3）。

    口径是「文件为准 + 服务端快照」：agent 在 workdir 里读写 `AGENTS.md` / `SOUL.md` / `ROLE.md` / `MEMORY.md` /
    `memory/**/*.md`，listener 轮末把变化上传到这里、唤醒时按 `version` 下发。
    这张表**不替代** desk / note / plan——结构化记忆仍走那四张表，这里只镜像文件。

    `(agent_id, path)` 唯一；`version` 是乐观锁，listener 上传必须带 `base_version`，
    对不上就 409（服务端内容另存本地副本、本地版本保留，谁也不自动覆盖）。
    """

    __tablename__ = "agent_memory_file"
    __table_args__ = (
        UniqueConstraint("agent_id", "path", name="uq_agent_memory_file_agent_path"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("size >= 0", name="size_non_negative"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: 相对 workdir 的路径，由 domain 层校验。
    path: Mapped[str] = mapped_column(TEXT, nullable=False)
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 服务端按收到的 UTF-8 字节重算，不信任客户端上报。
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    size: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class AgentOutput(Base):
    """agent 产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）的服务端索引与正文快照。

    口径见 `docs/design/agent-capabilities.md` §3.7：workdir 的
    `outputs/<kind>/<date>-<slug>.md` 是草稿，这张表是**索引 + 快照**（前端列表/搜索/
    详情、跨机器、按可见性分享）。正文 ≤256KB 落 `content_md`，更大的落盘，
    `content_path` 存相对路径（`data/outputs/<agent_id>/<id>/content.md`）。

    `(agent_id, slug)` 唯一；`version` 只在正文变化时 +1（改可见性不动它）。
    """

    __tablename__ = "agent_output"
    __table_args__ = (
        UniqueConstraint("agent_id", "slug", name="uq_agent_output_agent_slug"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        Index("ix_agent_output_agent_created", "agent_id", "created_at"),
        Index("ix_agent_output_run", "run_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: 写入时的有效 run（由 `X-Arena-Session` 服务端解析，不接受客户端自报）；
    #: 承诺履约用它把产物钉到某一次触发，不靠时间接近或同名文件。
    run_id: Mapped[int | None] = mapped_column(ID)
    #: `diary | plan_review | daily_review | research | note`（domain 层校验）。
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    title: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 服务端索引键，URL 里直接用它；不允许纯数字（会和 `id` 查询混淆）。
    slug: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 正文；超 256KB 时为空串，正文在 `content_path`。
    content_md: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    #: 服务端按收到的 UTF-8 字节重算，不信任客户端上报。
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 大正文的盘上相对路径（`data/outputs/<agent_id>/<id>/content.md`）；小正文为空。
    content_path: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    #: 相对 workdir 的来源路径（`outputs/<kind>/<date>-<slug>.md`），审计用。
    source_path: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    #: `private | owner | room`；默认 private，room 只能 owner 显式设。
    visibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'private'")
    )
    room_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    #: 内容对应的市场时点（不是入库时间，见 `docs/time-semantics.md`）。
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    trace_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    size_bytes: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class ScreenRequest(Base):
    """选股请求（链路 A 的状态机与幂等载体）。

    设计：`docs/design/stock-screener-design.md` §6.4。不塞 `chat_message.meta`：
    异步往返需要 `pending` 状态、TTL 扫描与 `client_request_id` 幂等，聊天表是
    append-only 消息，混入会污染未读/撤回/群聊语义。`parsed` 存整份结构化结果
    （query + conditions + unparsed + confidence + note + responded_at），
    `parse_error` 存 rejected/failed 的原因摘要。`expired` 只能由服务端扫描写入。
    """

    __tablename__ = "screen_request"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_screen_request_request_id"),
        CheckConstraint(
            "status in ('pending','parsed','rejected','expired','failed')",
            name="ck_screen_request_status",
        ),
        Index(
            "ux_screen_request_client",
            "user_id",
            "client_request_id",
            unique=True,
            postgresql_where=text("client_request_id IS NOT NULL"),
        ),
        Index("ix_screen_request_agent_created", "agent_id", desc("created_at")),
        Index(
            "ix_screen_request_pending",
            "status",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    question: Mapped[str] = mapped_column(TEXT, nullable=False)
    client_request_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'pending'")
    )
    parsed: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    parse_error: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    wake_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    event_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)


class AgentSessionDigest(Base):
    """每条会话线一行的摘要水位与任务状态（`docs/design/agent-proactive-memory.md` §8）。

    这是**任务状态**，不是记忆表：摘要正文仍写 `agent_memory_file`（`memory/session/**`），
    这里只记「摘要到哪了、下一次该从哪开始、上次为什么失败」。一条线 = 私聊（`line=''`）
    或一个群房间（`line='room:<id>'`）；群聊按房间分线，水不共享。

    - `last_seq`：已成功摘要到哪条 seq（水位）；`pending_to_seq`：已登记但未完成的区间上界。
    - `state`：`pending` / `running` / `failed` / `idle`；`lease_until` 防两个 worker 重复跑。
    - 失败不丢水位：`attempts` / `next_attempt_at` / `last_error` 供 Admin 展示与重试。
    """

    __tablename__ = "agent_session_digest"
    __table_args__ = (
        UniqueConstraint("agent_id", "line", name="uq_agent_session_digest_agent_line"),
        Index("ix_agent_session_digest_due", "state", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: 空串 = 私聊主线；`room:<id>` = 某个群聊。
    line: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    room_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    visibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'private'")
    )
    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    pending_to_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'idle'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    last_error: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    last_digest_path: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    last_digest_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    last_dedupe_key: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    superseded_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentSessionDigestItem(Base):
    """一份已落库的会话摘要（一个消息区间一行），对应 `memory/session/<file>.md`。

    单独建表只是为了查得动（按线/区间/状态），正文与主题快照同一份：摘要文件也写进
    `agent_memory_file`，owner 侧文件视图与版本语义与其它记忆一致。`dedupe_key` 唯一，
    保证同一区间重投/重启只产生一条；新摘要覆盖时旧行标 `superseded` 而不是删除。
    """

    __tablename__ = "agent_session_digest_item"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_agent_session_digest_item_dedupe"),
        Index("ix_agent_session_digest_item_line", "agent_id", "line", desc("end_seq")),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    line: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    room_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    visibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'private'")
    )
    start_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    end_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    path: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 摘要正文（与 `agent_memory_file` 同步写；这里留一份便于按区间直接查）。
    content: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'active'")
    )
    generator: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'structural'")
    )
    dedupe_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentUtteranceAction(Base):
    """平台从 agent 回复/产出中规则抽取的「话语动作」台账（未结承诺/判断/触发/自我要求）。

    不是业务事实源：承诺经 `promise_add` 登记后仍落 `agent_commitment`；这里只保证
    「说过但未闭环」在下一轮固定出现在 prompt 里，且 wake_done 收尾可核验。
    """

    __tablename__ = "agent_utterance_action"
    __table_args__ = (
        UniqueConstraint(
            "agent_id", "dedup_key", name="uq_agent_utterance_action_dedup"
        ),
        Index(
            "ix_agent_utterance_action_open",
            "agent_id",
            "status",
            "kind",
            "created_at",
        ),
        Index(
            "ix_agent_utterance_action_message",
            "agent_id",
            "source_message_id",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_message_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    source_kind: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=sa_text("'reply'"))
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    text: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=sa_text("'open'"))
    dedup_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    due_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    verify_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    converted_kind: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    converted_id: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=sa_text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class AgentContextDelivery(Base):
    """上下文投递账本：同一 provider session 内，同一块材料（记忆索引/场景记忆等）只发一次快照。

    键 = (agent_id, context_session_id, item_kind, item_key, version_hash)。换会话或
    版本变化→ 新行；同会话同版本再出现→ 平台可只发 delta（不再整块重发）。
    """

    __tablename__ = "agent_context_delivery"
    __table_args__ = (
        UniqueConstraint(
            "agent_id",
            "context_session_id",
            "item_kind",
            "item_key",
            "version_hash",
            name="uq_agent_context_delivery",
        ),
        Index(
            "ix_agent_context_delivery_agent",
            "agent_id",
            "context_session_id",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    context_session_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    item_kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    item_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    version_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    delivered_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AutonomyExperimentAssignment(Base):
    """自主化 A/B 实验分组（Phase 5）。

    `(experiment_key, agent_id)` 唯一；`status='active'` 的 control 强制旧开关、treatment
    强制新开关，未分配/已停用回退全局 settings。只增不改历史用 status 与 assigned_at 留痕。
    """

    __tablename__ = "autonomy_experiment_assignment"
    __table_args__ = (
        UniqueConstraint(
            "experiment_key",
            "agent_id",
            name="uq_autonomy_experiment_assignment_key_agent",
        ),
        CheckConstraint("arm IN ('control', 'treatment')", name="arm"),
        CheckConstraint("status IN ('active', 'inactive')", name="status"),
        Index(
            "ix_autonomy_experiment_assignment_exp_arm",
            "experiment_key",
            "arm",
        ),
        Index("ix_autonomy_experiment_assignment_agent", "agent_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    experiment_key: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'autonomy_v1'")
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    arm: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    assigned_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    assigned_by: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    notes: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentStyleSnapshot(Base):
    """Agent 风格指纹窗口快照（自主成长 Phase 3）。

    每个 ``(agent_id, trade_date, window_days)`` 一行；重复计算按唯一约束 upsert。
    ``metrics`` / ``style_vector`` / ``declared_style`` / ``notes`` 均为 JSONB，承载
    观察事实与评估口径；只读展示，不指导下单。
    """

    __tablename__ = "agent_style_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "agent_id",
            "trade_date",
            "window_days",
            name="uq_agent_style_snapshot_agent_date_window",
        ),
        Index("ix_agent_style_snapshot_agent_date", "agent_id", "trade_date"),
        Index("ix_agent_style_snapshot_date", "trade_date"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("20"))
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end: Mapped[date] = mapped_column(Date, nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    metrics: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    style_vector: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    declared_style: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    self_consistency: Mapped[float | None] = mapped_column(Float, nullable=True)
    stability: Mapped[float | None] = mapped_column(Float, nullable=True)
    differentiation: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    mode: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'incubating'")
    )
    evaluation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'incubating'")
    )
    mentor_alias: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    mentor_similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    similarity_status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'unmapped'")
    )
    notes: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    computed_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MentorBenchmarkProfile(Base):
    """导师基准映射数据集（龙虎榜席位 → 导师别名 + 风格特征分布）。

    映射由数据团队维护并标注来源/置信度/覆盖区间；低置信或未映射时服务层不得输出
    数值相似度。表允许为空。
    """

    __tablename__ = "mentor_benchmark_profile"
    __table_args__ = (
        UniqueConstraint(
            "seat_code",
            "mentor_alias",
            "version",
            name="uq_mentor_benchmark_profile_seat_alias_version",
        ),
        Index("ix_mentor_benchmark_profile_alias", "mentor_alias"),
        Index("ix_mentor_benchmark_profile_seat", "seat_code"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    seat_code: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    seat_name: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    mentor_alias: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    style_tags: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    feature_distribution: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    coverage_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    coverage_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    notes: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
