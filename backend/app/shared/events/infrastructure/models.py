"""事件中枢的持久化表（`docs/data-model.md` §2、`docs/event-catalog.md`）。

事件中枢是平台与 agent 之间的唯一通信通道，所以事件必须**落库而非进程内瞬时**：
- `event`：不可变事实，靠 `dedupe_key` unique 做幂等（at-least-once 消费）
- `wake_policy`：agent 的订阅声明（谁能被什么唤醒）
- `wake_queue`：唤醒队列，status 走 queued → claimed → running → done/dead/coalesced；
  `skipped` 是认领时被 token 预算挡掉的终态（item 111），不是失败
- `run_record`：一次唤醒的运行账（token 用量、结果 acted/noop/blocked；`token_*` 拆列见迁移
  `20261226_run_token_usage`）
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, SMALLINT, TEXT, TZ
from app.shared.infra.db import Base


class Event(Base):
    """事件（append-only 事实流）。severity：0=P0 立即唤醒 / 1=P1 / 2=P2。"""

    __tablename__ = "event"
    __table_args__ = (
        UniqueConstraint("dedupe_key"),
        Index("ix_event_type_created_at", "type", "created_at"),
        Index("ix_event_subject", "subject_type", "subject_id"),
        Index("ix_event_severity_created_at", "severity", "created_at"),
        # 事件重放/补账：按时间窗扫描全类型
        Index("ix_event_created_at", "created_at"),
        # 按 trace_id 追一条业务链路（迁移 `20261203_audit_client` 建）
        Index("ix_event_trace_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(TEXT, nullable=False)  # market.limit_up ...
    severity: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    subject_type: Mapped[str] = mapped_column(TEXT, nullable=False)  # stock/agent/plan/order...
    subject_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    dedupe_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    origin: Mapped[str] = mapped_column(TEXT, nullable=False)  # rule | agent:{id} | human | scheduler
    trace_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)  # 事实时点，禁止用 now() 冒充
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class EventDelivery(Base):
    """投递账本：一条事件该给哪些 consumer、走到哪一态（设计 §4.4 / §5.1）。

    与 `wake_queue` 分工：`wake_queue` 是 agent 唤醒的**执行队列**，本表是所有
    consumer（agent/user/room/notification/feishu/webhook）的**投递事实与状态**。
    内部通道规划时直接写终态 `acked`；外部通道由 dispatcher 走
    delivered → claimed → consumed → acked，`skipped` / `failed` 是旁路。
    """

    __tablename__ = "event_delivery"
    __table_args__ = (
        UniqueConstraint("event_id", "consumer_kind", "consumer_id", "mode"),
        Index("ix_event_delivery_due", "status", "next_attempt_at"),
        Index("ix_event_delivery_event", "event_id"),
        Index("ix_event_delivery_kind", "consumer_kind", "status"),
        # 保留期清理（数据一致性 P2-4）：按 status + updated_at 找过期终态行。
        Index("ix_event_delivery_status_updated", "status", "updated_at"),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）：状态/投递
        # 方式取值固定，重试计数非负、上限为正。
        CheckConstraint(
            "status IN ('delivered', 'claimed', 'consumed', 'acked', 'skipped', 'failed')",
            name="status_valid",
        ),
        CheckConstraint(
            "mode IN ('subscription', 'targeted', 'broadcast', 'replay', 'manual')",
            name="mode_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("max_attempts > 0", name="max_attempts_positive"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        ID, ForeignKey("event.id", ondelete="CASCADE"), nullable=False
    )
    consumer_kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    consumer_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    mode: Mapped[str] = mapped_column(TEXT, nullable=False)
    pattern: Mapped[str | None] = mapped_column(TEXT)
    gate: Mapped[str | None] = mapped_column(TEXT)
    status: Mapped[str] = mapped_column(TEXT, nullable=False)
    outcome: Mapped[str | None] = mapped_column(TEXT)
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    attempts: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("5"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(TZ)
    lease_until: Mapped[datetime | None] = mapped_column(TZ)
    external_ref: Mapped[str | None] = mapped_column(TEXT)
    last_error: Mapped[str | None] = mapped_column(TEXT)
    delivered_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    claimed_at: Mapped[datetime | None] = mapped_column(TZ)
    consumed_at: Mapped[datetime | None] = mapped_column(TZ)
    acked_at: Mapped[datetime | None] = mapped_column(TZ)
    wake_id: Mapped[int | None] = mapped_column(ID)
    run_id: Mapped[int | None] = mapped_column(ID)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class WakePolicy(Base):
    """每个 agent 一条：订阅哪些事件、过滤条件、优先级、注意力预算。"""

    __tablename__ = "wake_policy"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    # `on` / `where` 是 SQL 保留字，属性名用 subscribe_*，列名保持文档口径
    subscribe_on: Mapped[dict] = mapped_column(
        "on", JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    subscribe_where: Mapped[dict] = mapped_column(
        "where", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    priority: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    budget: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class SubscriptionSkip(Base):
    """有投递资格、但发布时未单独唤醒该 agent 的事件。实际投递由 wake_queue 记录。"""

    __tablename__ = "subscription_skip"
    __table_args__ = (
        # 静默期资讯摘要（owner 2026-11-30）：认领侧只扫「静默跳过且还没补过摘要」的行。
        # 部分索引把绝大多数普通跳过行挡在索引外，摘要查询不随表增长变慢。
        Index(
            "ix_subscription_skip_quiet_pending",
            "agent_id",
            postgresql_where=text(
                "reason = 'quiet_hours' AND digest_delivered_at IS NULL"
            ),
        ),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ID, ForeignKey("event.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    reason: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 静默期资讯摘要的「已补投」标记（owner 2026-11-30）：NULL = 还没进过任何一次唤醒
    #: 上下文。摘要认领时置为认领时刻，同一窗口每个 agent 只附一次；非 `quiet_hours`
    #: 行永远为 NULL（不参与摘要）。
    digest_delivered_at: Mapped[datetime | None] = mapped_column(TZ)


class WakeQueue(Base):
    """唤醒队列（不是事件本身：一个事件可能唤醒多个 agent）。"""

    __tablename__ = "wake_queue"
    __table_args__ = (
        # 同一事件对同一 agent 只入队一次：事件流是 at-least-once，去重靠这条唯一键兜底
        UniqueConstraint("event_id", "agent_id"),
        Index("ix_wake_queue_status_run_after", "status", "priority", "run_after"),
        Index("ix_wake_queue_agent", "agent_id", "status"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    event_id: Mapped[int] = mapped_column(ID, nullable=False)
    priority: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'queued'")
    )  # queued/claimed/running/done/dead/coalesced
    item_receipts: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    attempts: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("0"))
    run_after: Mapped[datetime | None] = mapped_column(TZ)  # 退避后的重试时间
    claimed_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class NewsBatchEvent(Base):
    """每个匹配的新闻事件归属一个唤醒。所有成员共享该唤醒的认领、重试与收尾状态。"""

    __tablename__ = "news_batch_event"

    outcome: Mapped[str | None] = mapped_column(TEXT)
    summary: Mapped[str | None] = mapped_column(TEXT)

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ID, ForeignKey("event.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    wake_id: Mapped[int] = mapped_column(
        ID, ForeignKey("wake_queue.id", ondelete="CASCADE"), nullable=False, index=True,
    )


class RunRecord(Base):
    """一次唤醒的运行记录：state 是运行态，outcome 由收尾接口 `CompleteWake` 写。"""

    __tablename__ = "run_record"
    __table_args__ = (
        Index("ix_run_record_agent_started", "agent_id", "started_at"),
        # Bridge 按会话号回查该会话的运行账
        Index("ix_run_record_session", "session_id"),
        # 存活判定只扫 running 行，部分索引省掉历史行的维护成本
        Index(
            "ix_run_record_running_heartbeat",
            "last_heartbeat_at",
            postgresql_where=text("state = 'running'"),
        ),
        # 群聊房间按时间回查运行账（迁移 `20261226_run_token_usage` 建）
        Index("ix_run_record_room_started", "room_id", "started_at"),
        Index("ix_run_record_trigger_event", "trigger_event_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    session_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 认领时对应的事件 id（`wake.event_id`）。承诺履约用它把 run 钉到某一次触发；
    #: 旧行 / 非事件来源为 NULL，判定时不会拿「时间接近」补。
    trigger_event_id: Mapped[int | None] = mapped_column(ID)
    state: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'running'")
    )  # running/ok/failed/timeout
    prompt_claim: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    prompt_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    #: 本轮认领时附带的「静默期未读」事件 id 清单（owner 2026-12-16）。
    #: 认领时写（`claim_quiet_backlog_for_run`），**收尾成功才**按它给
    #: `subscription_skip` 落已读标记，并补 `settled_at` 保留为「这一轮到底给了模型
    #: 哪些未读条目」的账（管理端运行记录可查）；失败 / 超时 / 回收重投时清空，未读保持
    #: 待补，下一轮还能再看到同一批，不会「一 claim 就永久吃掉未读」。
    quiet_backlog: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    outcome: Mapped[str | None] = mapped_column(TEXT)  # acted/noop/blocked/partial
    #: 失败原因（`FailWake(reason=...)` / 超时代关的判据）。只在 failed/timeout 上有值；
    #: 空串转 NULL——「没给原因」与「原因为空」不该在事后查询里长得一样。
    failure_reason: Mapped[str | None] = mapped_column(TEXT)
    token_used: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    # 成本计量（item 111 / S1）：`token_used` 是预算分子的历史别名，保留不动；
    # 拆列是为了把「这一轮到底烧了多少」按 input/output/cache 分开核对。
    #: False = listener 没上报 / 超时收尸 / CLI 不吐 usage——**未计量不等于 0 消耗**
    token_measured: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    token_input: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    token_output: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    token_cache_read: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    token_cache_write: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    #: 计入预算的分子：计量值，或未计量时按 `budget_unmeasured_run_tokens` 估算
    token_billed: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    #: 心跳上报的本轮**进行中**累计 token（item 111 / S3）：run 还没收尾时后台据此看进度。
    #: 收尾后以 `token_*` 为准——它不是账目列，不参与预算汇总。
    token_live: Mapped[int] = mapped_column(
        ID,
        nullable=False,
        server_default=text("0"),
        comment="心跳上报的本轮进行中累计 token（进度展示，不参与预算）",
    )
    #: 口径来源（claude-result / codex-turn / unmeasured…），对账时先看它
    usage_source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    #: ACP 实报的上下文窗口快照（NULL = 该来源未提供，绝不写 0 假装知道）
    context_used: Mapped[int | None] = mapped_column(ID)
    context_size: Mapped[int | None] = mapped_column(ID)
    context_source: Mapped[str | None] = mapped_column(TEXT)
    context_updated_at: Mapped[datetime | None] = mapped_column(TZ)
    #: 群聊轮次的房间号（单 room 日限额的汇总键）；私聊与自主轮次为 NULL
    room_id: Mapped[int | None] = mapped_column(ID)
    # 唤醒来源（human:{id} / agent:{id} / scheduler…）与当次授权（full / held）
    origin: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    access: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'held'"))
    started_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: listener 最近一次自报「这个 run 还在跑」的时间。NULL = 从没被报活过（老 listener）。
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(TZ)
    ended_at: Mapped[datetime | None] = mapped_column(TZ)
