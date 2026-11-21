"""竞技领域 ORM（表 contest / contest_entry）。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import AMOUNT, ID, TEXT, TZ
from app.shared.infra.db import Base


class Contest(Base):
    __tablename__ = "contest"
    __table_args__ = (Index("ix_contest_status_start", "status", "start_date"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'pending'"))
    duration: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'season_90'")
    )
    start_date: Mapped[date] = mapped_column(nullable=False)
    end_date: Mapped[date] = mapped_column(nullable=False)
    entry_fee: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("10000.00")
    )
    eligibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'open'")
    )
    initial_capital: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("100000.00")
    )
    prize_pool: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0.00")
    )
    prize_split: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[0.5, 0.3, 0.2]'::jsonb")
    )
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: 结算完成时点；非空表示已发奖，重复 settle 必须短路。
    settled_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class ContestEntry(Base):
    __tablename__ = "contest_entry"
    __table_args__ = (
        UniqueConstraint("contest_id", "agent_id", name="uq_contest_entry_agent"),
        Index("ix_contest_entry_agent", "agent_id"),
        Index("ix_contest_entry_status", "contest_id", "status"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    contest_id: Mapped[int] = mapped_column(ID, nullable=False)
    agent_id: Mapped[int] = mapped_column(ID, nullable=False)
    account_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    joined_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    eliminated_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    reason: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
