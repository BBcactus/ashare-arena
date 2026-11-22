"""事件中枢的持久化表（`docs/data-model.md` §2、`docs/event-catalog.md`）。

事件中枢是平台与 agent 之间的唯一通信通道，所以事件必须**落库而非进程内瞬时**：
- `event`：不可变事实，靠 `dedupe_key` unique 做幂等（at-least-once 消费）
- `wake_policy`：agent 的订阅声明（谁能被什么唤醒）
- `wake_queue`：唤醒队列，status 走 queued → claimed → running → done/dead/coalesced
- `run_record`：一次唤醒的运行账（token 用量、结果 acted/noop/blocked）
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Index, UniqueConstraint, func, text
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


class WakePolicy(Base):
    """每个 agent 一条：订阅哪些事件、过滤条件、优先级、注意力预算。"""

    __tablename__ = "wake_policy"

    agent_id: Mapped[int] = mapped_column(ID, primary_key=True)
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
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    event_id: Mapped[int] = mapped_column(ID, nullable=False)
    priority: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'queued'")
    )  # queued/claimed/running/done/dead/coalesced
    attempts: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("0"))
    run_after: Mapped[datetime | None] = mapped_column(TZ)  # 退避后的重试时间
    claimed_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class RunRecord(Base):
    """一次唤醒的运行记录：state 是运行态，outcome 由 `agent.wake_done` 写。"""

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
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    session_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    state: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'running'")
    )  # running/ok/failed/timeout
    outcome: Mapped[str | None] = mapped_column(TEXT)  # acted/noop/blocked
    token_used: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    # 唤醒来源（human:{id} / agent:{id} / scheduler…）与当次授权（full / held）
    origin: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    access: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'held'"))
    started_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: listener 最近一次自报「这个 run 还在跑」的时间。NULL = 从没被报活过（老 listener）。
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(TZ)
    ended_at: Mapped[datetime | None] = mapped_column(TZ)
