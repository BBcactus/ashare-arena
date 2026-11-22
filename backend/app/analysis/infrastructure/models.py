"""analysis 域持久化模型：龙头候选池 `candidates`（`docs/data-model.md` §8）。

派生表：每个交易日由涨停池打分一次性生成，覆盖式写入（先 delete 当日再重插），
因此不累积脏数据，可随时重算。数值口径：``seal_pct`` / ``turnover`` 存**百分数**
（5.0 = 5%），与 `zt_pool` 里的小数 ratio 不同——表里存什么就直观显示什么，
换算只在打分入口做一次。
"""
from __future__ import annotations

from datetime import date, datetime, time

from sqlalchemy import Boolean, CheckConstraint, Date, Index, Integer, Numeric, Time, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.shared.infra.columns import AMOUNT, TEXT, TZ
from app.shared.infra.db import Base

ROLE_SQL = "'真龙','空间板','卡位','跟风','补涨','伪龙头','观察'"


class CandidateRow(Base):
    """一只候选股在某交易日的打分结果。"""

    __tablename__ = "candidates"
    __table_args__ = (
        Index("ix_candidates_date_score", "trade_date", text("score DESC")),
        Index("ix_candidates_date_role", "trade_date", "role"),
        CheckConstraint(f"role IN ({ROLE_SQL})", name="role"),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str | None] = mapped_column(TEXT)
    role: Mapped[str] = mapped_column(TEXT, nullable=False)
    score: Mapped[float] = mapped_column(Numeric(6, 2), nullable=False)
    board_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    sector: Mapped[str | None] = mapped_column(TEXT)
    sector_zt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    seal_pct: Mapped[float | None] = mapped_column(Numeric(9, 2))
    seal_amount: Mapped[float | None] = mapped_column(AMOUNT)
    break_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    turnover: Mapped[float | None] = mapped_column(Numeric(9, 2))
    float_cap: Mapped[float | None] = mapped_column(AMOUNT)
    first_seal: Mapped[time | None] = mapped_column(Time)
    uniboard: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    dims: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    engine_version: Mapped[str] = mapped_column(TEXT, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
