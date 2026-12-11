"""analysis 域持久化模型：龙头候选池 `candidates` + 盘中命中事实 `screen_live_hit`
（`docs/data-model.md` §8）。

派生表：每个交易日由涨停池打分一次性生成，覆盖式写入（先 delete 当日再重插），
因此不累积脏数据，可随时重算。数值口径：``seal_pct`` / ``turnover`` 存**ratio**
（0.05 = 5%），与 `zt_pool` 的 ``seal_ratio`` / ``turnover_pct`` 同口径
（`docs/standards/api-contract.md` §5.1）。列名带 ``_pct`` 是历史包袱，
20261211_candidates_ratio 迁移后语义已统一为小数，打分卡在出口处 ÷100 落库。

本模块同时是 analysis 域的**模型注册点**（`import_all_models()` 只认 import 过的
模型）：`fact_indicator_daily` 的 Core Table 在这里被 import 一次，把分区父表挂进
`Base.metadata`，`alembic check` 才能比对它的列（分区子表由 env.py 过滤，见
`indicator_table.py` 的模块注释）。
"""
from __future__ import annotations

from datetime import date, datetime, time

from sqlalchemy import Boolean, CheckConstraint, Date, Index, Integer, Numeric, Time, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

# 仅注册进 Base.metadata，供 alembic 比对（模型本体是 Core Table，不是 ORM 类）。
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR  # noqa: F401
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT, TZ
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
    concept: Mapped[str | None] = mapped_column(TEXT)
    concept_zt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    #: 该票当日命中的概念（按涨停家数降序，最多 3 个）：``[{board_code, board_name, hits}]``。
    concepts: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    seal_pct: Mapped[float | None] = mapped_column(RATIO)
    seal_amount: Mapped[float | None] = mapped_column(AMOUNT)
    break_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    turnover: Mapped[float | None] = mapped_column(RATIO)
    float_cap: Mapped[float | None] = mapped_column(AMOUNT)
    first_seal: Mapped[time | None] = mapped_column(Time)
    uniboard: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    dims: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    engine_version: Mapped[str] = mapped_column(TEXT, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ScreenLiveHitRow(Base):
    """盘中全市场扫描的一天一行命中事实（`screen_live_hit`，S1）。

    与迁移 `20261285_screen_live_hit` 的 DDL 逐列对齐（列序、类型、可空性、
    默认值、PK `(trade_date, pattern, code)`、索引 `ix_screen_live_hit_board`）。
    读写仍由 `live_screen_store.py` 的 Core 投影承担；本类只负责把表登记进
    `Base.metadata`，否则 `alembic check` 会把整张表和索引报成 remove。
    同日同票冲突更新语义（hit_count + 1、max_* 取大）见该 store。
    """

    __tablename__ = "screen_live_hit"
    __table_args__ = (
        Index(
            "ix_screen_live_hit_board",
            "trade_date",
            "pattern",
            text("first_seen_at DESC"),
        ),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pattern: Mapped[str] = mapped_column(TEXT, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    price: Mapped[float] = mapped_column(PRICE, nullable=False)
    change_pct: Mapped[float | None] = mapped_column(RATIO)
    volume_ratio: Mapped[float | None] = mapped_column(RATIO)
    volume: Mapped[int | None] = mapped_column(ID)
    amount: Mapped[float | None] = mapped_column(AMOUNT)
    box_high: Mapped[float] = mapped_column(PRICE, nullable=False)
    box_low: Mapped[float | None] = mapped_column(PRICE)
    box_amp: Mapped[float | None] = mapped_column(RATIO)
    break_pct: Mapped[float | None] = mapped_column(RATIO)
    is_st: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    first_seen_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    hit_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    max_break_pct: Mapped[float | None] = mapped_column(RATIO)
    max_volume_ratio: Mapped[float | None] = mapped_column(RATIO)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    event_published_at: Mapped[datetime | None] = mapped_column(TZ)
