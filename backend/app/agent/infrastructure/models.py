"""编排领域持久化表（desk / agenda_item / note / plan / chat_message / watch_item）。"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import CONFIDENCE, ID, SMALLINT, TEXT, TZ
from app.shared.infra.db import Base


class Desk(Base):
    """agent 当前立场：每个 agent 一行。"""

    __tablename__ = "desk"

    agent_id: Mapped[int] = mapped_column(ID, primary_key=True)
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


class AgendaItem(Base):
    """议程：到点要回答的问题（唤醒来源之一）。"""

    __tablename__ = "agenda_item"
    __table_args__ = (
        Index("ix_agenda_item_agent_due", "agent_id", "status", "due_at"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # plan/risk/review/research/opportunity
    question: Mapped[str] = mapped_column(TEXT, nullable=False)
    due_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    priority: Mapped[int] = mapped_column(SMALLINT, nullable=False, server_default=text("2"))
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'pending'")
    )  # pending/due/done/dropped
    created_by: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'agent'"))
    result_note_id: Mapped[int | None] = mapped_column(ID)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class Note(Base):
    """判断留痕（append-only）：subject + claim + evidence + confidence。"""

    __tablename__ = "note"
    __table_args__ = (
        Index("ix_note_agent_created", "agent_id", "created_at"),
        Index("ix_note_subject", "subject"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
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
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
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
    __table_args__ = (Index("ix_chat_message_agent_id", "agent_id", "id"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    role: Mapped[str] = mapped_column(TEXT, nullable=False)  # user/agent/system
    content: Mapped[str] = mapped_column(TEXT, nullable=False)
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    meta: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class WatchItem(Base):
    """自选（观察池）：source=agent 是 desk 镜像（用户只读），source=user 是用户自己加的。"""

    __tablename__ = "watch_item"
    __table_args__ = (
        UniqueConstraint("agent_id", "code", "source", name="uq_watch_item_owner"),
        Index("ix_watch_item_agent_source", "agent_id", "source"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'user'"))
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
