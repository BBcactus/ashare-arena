"""竞技领域 ORM（表 contest / contest_entry / agent_record）。"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Index, Integer, Numeric, UniqueConstraint, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import AMOUNT, ID, PCT, RATIO, TEXT, TZ
from app.shared.infra.db import Base


class ContestPromptPreset(Base):
    __tablename__ = "contest_prompt_preset"

    key: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    text: Mapped[str] = mapped_column(TEXT, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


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
    #: 本场绑定的提示词版本与全文（创建时快照；老赛事为 null，首次开赛补绑）。
    prompt_version: Mapped[int | None] = mapped_column(nullable=True)
    prompt_text: Mapped[str | None] = mapped_column(TEXT, nullable=True)


class ContestEntry(Base):
    __tablename__ = "contest_entry"
    __table_args__ = (
        UniqueConstraint("contest_id", "agent_id", name="uq_contest_entry_agent"),
        Index("ix_contest_entry_agent", "agent_id"),
        Index("ix_contest_entry_status", "contest_id", "status"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    contest_id: Mapped[int] = mapped_column(ID, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    joined_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    eliminated_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    reason: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))


class AgentRecordRow(Base):
    """单场战绩：结算时一行，`UNIQUE(contest_id, agent_id)`，跨场聚合查询期算。"""

    __tablename__ = "agent_record"
    __table_args__ = (
        UniqueConstraint("contest_id", "agent_id", name="uq_agent_record_contest_agent"),
        Index("ix_agent_record_agent", "agent_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    contest_id: Mapped[int] = mapped_column(ID, nullable=False)
    return_pct: Mapped[Decimal] = mapped_column(RATIO, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 单场 0/1，跨场取 AVG
    win_rate: Mapped[Decimal] = mapped_column(PCT, nullable=False)
    bust_rate: Mapped[Decimal] = mapped_column(PCT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LeaderboardSnapshot(Base):
    """每日排行快照（item 377）：`contest.rank_moved` 的基线。

    每个交易日收盘作业算完当日名次后落一行 `UNIQUE(contest_id, agent_id, trade_date)`；
    下次作业取「同一 agent 最近一行」做前后对比，跨过阈值才发 `contest.rank_moved`。
    首日没有基线，所以首日不会有名次变化事件（符合直觉）。
    """

    __tablename__ = "leaderboard_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "contest_id", "agent_id", "trade_date", name="uq_leaderboard_snapshot_day"
        ),
        Index("ix_leaderboard_snapshot_agent", "agent_id"),
        Index("ix_leaderboard_snapshot_contest_day", "contest_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    contest_id: Mapped[int] = mapped_column(ID, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_date: Mapped[date] = mapped_column(nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    # 排名键精度（评审 P2-1）：收益率 6 位、净值 4 位，与 `domain/ranking.py` 的排序键
    # 量化步长逐位对齐——写入时排名与结算读回重排名同一精度，奖金归属不翻转。
    # 迁移：20261288_board_rank_precision。
    return_pct: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    equity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    #: 当日**无行情、按持仓 `last_price` 估值**的代码（竞赛审计 P2-15）。
    #: 结算与冻结榜只读这张表，降级痕迹必须随行落库，否则事后追不回「净值里含停牌价」。
    #: 迁移：20261289_board_rank_stale_codes；空数组 = 全部按实时行情估值。
    stale_codes: Mapped[list[str]] = mapped_column(
        JSONB(), nullable=False, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ContestEcosystemSnapshot(Base):
    """养蛊生态快照（Phase 4）：每场赛事每个 active entry 每个评估日一行。

    只记录相对排名 / 风险指标 / pool / tier / 建议资源倍率 / 探索配额，不修改真实资金账户。
     支持同交易日幂等 upsert。
    """

    __tablename__ = "contest_ecosystem_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "contest_id", "agent_id", "trade_date", name="uq_contest_ecosystem_day"
        ),
        Index("ix_contest_ecosystem_contest_day", "contest_id", "trade_date"),
        Index("ix_contest_ecosystem_agent", "agent_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    contest_id: Mapped[int] = mapped_column(ID, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_date: Mapped[date] = mapped_column(nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    risk_adjusted_score: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)
    return_pct: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    max_drawdown: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    volatility: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    trades_count: Mapped[int] = mapped_column(Integer, nullable=False)
    pool: Mapped[str] = mapped_column(TEXT, nullable=False)
    tier: Mapped[str] = mapped_column(TEXT, nullable=False)
    resource_multiplier: Mapped[Decimal] = mapped_column(Numeric(8, 3), nullable=False)
    exploration_quota: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("false")
    )
    reasons: Mapped[list] = mapped_column(
        JSONB(), nullable=False, server_default=text("'[]'::jsonb")
    )
    metrics: Mapped[dict] = mapped_column(
        JSONB(), nullable=False, server_default=text("'{}'::jsonb")
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    algorithm_version: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'ecosystem-v1'")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
