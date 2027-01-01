"""marketdata 领域表结构（`docs/data-model.md` §1）。

四条口径：
1. **双时间戳**：日期型数据的事实时点是 `trade_date`、快照型是 `ts`；`ingested_at` 统一记录入库时点
   （采集任务写 `now()`，事实时点由数据源决定，见 `docs/time-semantics.md`）。
2. **缺数据不当 0**：拿不到的字段留 NULL 并配 `etl_error` 之类的标记列，不填 0 冒充。
3. **时序大表用自然复合主键**，不加 `id` 代理列：`kline_daily` 单表就是千万到亿级
   （全市场 × 30 年 ≈ 1800 万行），一个 bigint 代理主键意味着多养一棵 ~18M 条目的索引
   + 每行多 8 字节，纯浪费。`(code, trade_date)` / `(code, ts)` 本来就是唯一键，
   直接当主键——UNIQUE 索引与 PK 索引合一，少一棵树。
4. 低基数、体量表（`securities`、`config`…）保留/使用自然主键；需要按自增序读的
   事件流类表（`event`/`audit_log`）仍用 `id`，因为消费方按 id 游标翻页。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, REL_DIFF, TEXT, TZ
from app.shared.infra.db import Base


class Security(Base):
    """证券主数据。代码即主键：全市场唯一的 6 位代码，撞号的指数单独放 `index_kline`。"""

    __tablename__ = "securities"
    __table_args__ = (
        # 拼音模糊搜索走 prefix 匹配（`LIKE 'xx%'`），必须 text_pattern_ops 才能用上索引。
        # 这两个索引最早是裸 SQL 建的、没进 ORM，导致每次 autogenerate 都误报 drop_index——
        # 在这里声明出来，索引就由迁移统一管理了。
        Index("ix_securities_pinyin", "name_pinyin", postgresql_ops={"name_pinyin": "text_pattern_ops"}),
        Index("ix_securities_initials", "name_initials", postgresql_ops={"name_initials": "text_pattern_ops"}),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    market: Mapped[str] = mapped_column(TEXT, nullable=False)  # 主板/创业板/科创板/北交所
    board: Mapped[str | None] = mapped_column(TEXT)  # 细分板块
    is_st: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    name_pinyin: Mapped[str | None] = mapped_column(TEXT)
    name_initials: Mapped[str | None] = mapped_column(TEXT)
    listed_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    # 流通股本（股）= 换手率的分母。NULL 表示还没采到（停牌没价、次新未入主数据），**不当 0**。
    float_shares: Mapped[int | None] = mapped_column(ID)
    # 采到这个股本快照的交易日：股本只在送转/解禁时变，但派生它的流通市值每天在变，
    # 记下快照日，对账时能回答「这个分母是哪天采的」，也不会把它误读成除权日。
    float_shares_as_of: Mapped[date | None] = mapped_column(Date)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class StockStatusHistory(Base):
    """个股 ST 状态区间：`[start_date, end_date]` 内 `is_st` 是否为真（**两端都含**）。

    为什么 end_date 是「最后生效日」而不是右开端点：设计 §4.3 的点查是
    `:trade_date BETWEEN start_date AND COALESCE(end_date, '9999-12-31')`（BETWEEN 含端点）。
    变更当天旧区间 `end_date = 上一交易日`、新区间 `start_date = 变更日`，区间首尾相接，
    不会在变更日命中原有/新两条。若把 end 当开区间，旧区间会漏掉「上一交易日」那一天。

    为什么不按日存一行：ST 变化是稀疏事件（一年几百次），按日存会变成第二张
    `securities × 交易日` 的大表；区间表只记变更点。

    NULL = 仍在生效，由部分唯一索引保证每只票最多一个开放区间。

    无区间时查询回落 `securities.is_st` 并标 `st.history_unknown` gap——历史 ST 没有
    完整回溯源（只能从上线日观测 + 人工补录），不把当前状态伪装成历史事实。
    """

    __tablename__ = "dim_stock_status_history"
    __table_args__ = (
        CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name="status_history_range",
        ),
        # 点对点查询最怕同票同日命中两行、is_st 一真一假；开放区间唯一是写入侧
        # 「先关旧再开新」之外最便宜的防重。不用 EXCLUDE USING gist，避免 btree_gist 依赖。
        Index(
            "ux_status_history_open",
            "code",
            unique=True,
            postgresql_where=text("end_date IS NULL"),
        ),
        Index("ix_status_history_code_range", "code", "start_date", "end_date"),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    start_date: Mapped[date] = mapped_column(Date, primary_key=True)
    end_date: Mapped[date | None] = mapped_column(Date)
    is_st: Mapped[bool] = mapped_column(Boolean, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)  # observed / bootstrap / manual
    observed_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class KlineDaily(Base):
    """个股日线。主键 `(code, trade_date)`：单票取序列、全断面取截面都靠它。

    价格两套口径并存：`open/high/low/close` 是**不复权原价**（真实成交价，唯一事实，
    且不随未来分红而变——可审计可重放）；`adj_*` 是数据源给的**前复权**派生列，
    供回测/长周期指标使用。前复权在累计分红送转多的老票上会被算成 0 或负数
    （如 600000 2000-01-04 原价 25.57 → 前复权 -2.08），这类行 `adj_*` 落 NULL。
    """

    __tablename__ = "kline_daily"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        # 截面统计（涨跌家数、成交额分布）走 index-only scan：把要算的列挂进 INCLUDE，
        # 避免 1800 万行回表。
        Index(
            "ix_kline_daily_trade_date",
            "trade_date",
            postgresql_include=["close", "change_pct", "amount", "volume"],
        ),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)  # 原价（不复权）
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    # 前复权派生列：源侧算成 0/负数时为 NULL（缺数据不当 0）
    adj_open: Mapped[Decimal | None] = mapped_column(PRICE)
    adj_high: Mapped[Decimal | None] = mapped_column(PRICE)
    adj_low: Mapped[Decimal | None] = mapped_column(PRICE)
    adj_close: Mapped[Decimal | None] = mapped_column(PRICE)
    # 后复权派生列（hfq_*，回测/长周期收益用）
    hfq_open: Mapped[Decimal | None] = mapped_column(PRICE)
    hfq_high: Mapped[Decimal | None] = mapped_column(PRICE)
    hfq_low: Mapped[Decimal | None] = mapped_column(PRICE)
    hfq_close: Mapped[Decimal | None] = mapped_column(PRICE)
    volume: Mapped[int] = mapped_column(ID, nullable=False)  # 股
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 90 年代早期个别行缺成交额 → NULL
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class IndexKline(Base):
    """指数日线，与个股分表（000001 是上证指数，同时是平安银行，全靠分表消歧）。"""

    __tablename__ = "index_kline"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        Index("ix_index_kline_trade_date", "trade_date"),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)  # sh/sz/hs300/cyb...
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)  # 源未给时由相邻收盘价算出
    volume: Mapped[int] = mapped_column(ID, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 早期数据可能缺成交额 → NULL
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class QuoteTick(Base):
    """盘中行情快照 tick（30s collector 为主写方；开启 `QUOTE_STREAM_ENABLED` 时另有 3s 流）。

    `ts` 是 as_of；`etl_error` 标记采集异常（缺数据不当 0）。

    写入量最大的一张表。容量口径唯一定义在 `docs/collection-schedule.md`「盘中行情快照
    采集」（评审 F8，本注释只引用）：30s 快照 **collector-only** 配置上限
    `SNAPSHOT_MAX_SYMBOLS=200` × 30s × 4h ≈ 9.6 万行/天，全市场理论上限 ≈ 240 万行/天；
    该 9.6 万不含另一个写入方——可选的 3s quote_stream（`QUOTE_STREAM_ENABLED` 默认关，
    `QUOTE_STREAM_MAX_SYMBOLS` 默认 50、硬顶 100）开启时最多另计
    100 × (4h/3s) ≈ 48 万行/天（补单#5，别把 9.6 万当整表上限）。主键 `(code, ts)` 兼作
    「单票最新/序列」索引，另留一个 `ts` 索引给「某一时刻全市场截面」。
    """

    __tablename__ = "quote_tick"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        Index("ix_quote_tick_ts", "ts"),
        # 按 ts（Asia/Shanghai 自然日）声明式分区：主键已含 ts，唯一语义不变。
        {"postgresql_partition_by": "RANGE (ts)"},
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    ts: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    price: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    volume: Mapped[int | None] = mapped_column(ID)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    etl_error: Mapped[str | None] = mapped_column(TEXT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class QuoteBook(Base):
    """五档盘口快照。`ts` 是盘口时点——撮合算盘口年龄（>10s 不撮）就靠它。"""

    __tablename__ = "quote_book"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        Index("ix_quote_book_ts", "ts"),
        {"postgresql_partition_by": "RANGE (ts)"},
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    ts: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    ask1_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask1_vol: Mapped[int | None] = mapped_column(Integer)
    ask2_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask2_vol: Mapped[int | None] = mapped_column(Integer)
    ask3_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask3_vol: Mapped[int | None] = mapped_column(Integer)
    ask4_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask4_vol: Mapped[int | None] = mapped_column(Integer)
    ask5_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask5_vol: Mapped[int | None] = mapped_column(Integer)
    bid1_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid1_vol: Mapped[int | None] = mapped_column(Integer)
    bid2_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid2_vol: Mapped[int | None] = mapped_column(Integer)
    bid3_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid3_vol: Mapped[int | None] = mapped_column(Integer)
    bid4_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid4_vol: Mapped[int | None] = mapped_column(Integer)
    bid5_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid5_vol: Mapped[int | None] = mapped_column(Integer)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class _PoolColumns:
    """三个涨跌停池的公共列（zt/zb/dt 只差 `open_times`）。"""
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    name: Mapped[str | None] = mapped_column(TEXT)
    price: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    first_limit_time: Mapped[datetime | None] = mapped_column(TZ)  # 首封时间
    last_limit_time: Mapped[datetime | None] = mapped_column(TZ)  # 最后封板时间
    limit_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    seal_amount: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0")
    )
    seal_ratio: Mapped[Decimal | None] = mapped_column(RATIO)  # 封单额 / 流通市值
    float_cap: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 流通市值
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 成交额
    turnover_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    break_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    sector: Mapped[str | None] = mapped_column(TEXT)  # 所属行业（东财 hybk）
    zt_stat: Mapped[str | None] = mapped_column(TEXT)  # "N日M板"，仅涨停池
    status: Mapped[str | None] = mapped_column(TEXT)  # 最终封住/炸板
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ZtPool(_PoolColumns, Base):
    """涨停池（15:05 后才算当日最终）。`(trade_date, limit_days DESC)` 给「今日最高连板」类查询。"""

    __tablename__ = "zt_pool"
    __table_args__ = (
        Index("ix_zt_pool_trade_date", "trade_date"),
        Index("ix_zt_pool_date_days", "trade_date", "limit_days"),
    )


class ZbPool(_PoolColumns, Base):
    """炸板池：`open_times` 是炸板次数。"""

    __tablename__ = "zb_pool"
    __table_args__ = (Index("ix_zb_pool_trade_date", "trade_date"),)

    open_times: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))


class DtPool(_PoolColumns, Base):
    """跌停池。"""

    __tablename__ = "dt_pool"
    __table_args__ = (Index("ix_dt_pool_trade_date", "trade_date"),)


class SprintPool(Base):
    """强势股池定格（15:05 后当日榜不再变）。

    为什么要落库：上游 `getTopicQSPool` **只认当日**，盘后再打一次拿不到「昨天那份」，
    被限流时还会返回空——页面就只能标「盘中快照」。落一份定格行之后，盘后一律读库：
    `is_final=true`、可回溯、可对账，而不再是「每次请求当场编一份」。

    列与 `_PoolColumns` 不同（没有封板/连板概念），所以单独建表而不是复用 zt_pool。
    """

    __tablename__ = "sprint_pool"
    __table_args__ = (Index("ix_sprint_pool_trade_date", "trade_date"),)

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    name: Mapped[str | None] = mapped_column(TEXT)
    price: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    turnover_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    sector: Mapped[str | None] = mapped_column(TEXT)
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'eastmoney'"))
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ZtReason(Base):
    """涨停原因（同花顺涨停揭秘）：reason 原样整串，tags 为拆分后的 jsonb 数组。"""

    __tablename__ = "zt_reason"
    __table_args__ = (Index("ix_zt_reason_trade_date", "trade_date"),)

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    reason: Mapped[str | None] = mapped_column(TEXT)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    limit_up_type: Mapped[str | None] = mapped_column(TEXT)
    high_days: Mapped[str | None] = mapped_column(TEXT)
    first_seal: Mapped[str | None] = mapped_column(TEXT)
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'10jqka'"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorDaily(Base):
    """板块水位（行业/概念/申万四口径）。

    口径（读侧现算与写路径落库共用 `sector_flow_local.share_crowd`）：
    - `crowd` = 当日 share ÷ **前 5 个已收盘交易日** share 均值（不含当天）；
    - `rank_pct` = 当日 share 在**同 kind 板块横截面**中的名次（1=最高），
      不是「自身 60 日分位」；
    - `share_delta` = 当日 share − 上一已收盘交易日 share；缺前一日为 NULL；
    - `main_net` / `zt_count` 来自 `sector_flow_daily` / `zt_pool`∩成分。
    2026-12-10 起这五列由 `SqlSyncRepository.refresh_sector_daily_metrics` 在采集
    任务里落库、历史行由 `scripts.backfill_sector_daily_metrics` 回填。读侧历史
    已收盘交易日**直接读列**；当天行在 15:25 刷新前五列仍为 NULL，盘中读路径按
    同一口径现算（或 `sector_flow_tick` 回落），不把 NULL 当 0。
    """

    __tablename__ = "sector_daily"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        Index("ix_sector_daily_trade_date", "trade_date"),
        # 板块榜（同 kind 内按成交额占比排序）走 index-only scan
        Index(
            "ix_sector_daily_kind_date_share",
            "kind",
            "trade_date",
            postgresql_include=["board_code", "board_name", "share"],
        ),
    )

    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    kind: Mapped[str] = mapped_column(TEXT, primary_key=True)  # industry/concept/sw
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    board_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 板块成交额（元）
    share: Mapped[Decimal | None] = mapped_column(RATIO)  # 成交额占同 kind 比
    rank_pct: Mapped[Decimal | None] = mapped_column(RATIO)  # 当日 share 横截面名次（1=最高）
    crowd: Mapped[Decimal | None] = mapped_column(RATIO)  # share / 前 5 个已收盘交易日均值
    share_delta: Mapped[Decimal | None] = mapped_column(RATIO)  # share − 上一已收盘交易日 share
    # 板块榜行情列：涨跌家数与当日涨停数
    up_count: Mapped[int | None] = mapped_column(Integer)
    down_count: Mapped[int | None] = mapped_column(Integer)
    main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 同日 sector_flow_daily f62
    zt_count: Mapped[int | None] = mapped_column(Integer)  # 当日 zt_pool ∩ 成分；无池数据为 NULL
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorFlowDaily(Base):
    """板块资金流日线（fflow/daykline 口径）。

    与 `sector_daily`（水位/占比口径，来自 clist 当日快照）互补：这里按天存主力/超大/大/中/小单，
    可以回溯历史，`sector_daily` 只能从当日快照攒。
    """

    __tablename__ = "sector_flow_daily"
    __table_args__ = (Index("ix_sector_flow_daily_date", "trade_date"),)

    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    main_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    small_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    mid_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    big_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    super_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    close: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default="eastmoney")
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorMember(Base):
    """板块成分股（概念板块是重叠标签，一只股票可属多个板块）。"""

    __tablename__ = "sector_member"
    __table_args__ = (Index("ix_sector_member_code", "code"),)
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    board_name: Mapped[str | None] = mapped_column(TEXT)
    weight: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorMemberSnapshotBatch(Base):
    """按观测日归档成分，禁止把当前名单回填成过去某天。"""

    __tablename__ = "sector_member_snapshot_batch"
    __table_args__ = (
        # 保留期清理（数据一致性 P2-4）：按 snapshot_date 取待清理批次。
        Index("ix_sector_member_snapshot_batch_date", "snapshot_date"),
    )
    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, primary_key=True)
    board_name: Mapped[str | None] = mapped_column(TEXT)
    kind: Mapped[str | None] = mapped_column(TEXT)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_boards: Mapped[int] = mapped_column(Integer, nullable=False)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)


class SectorMemberSnapshot(Base):
    __tablename__ = "sector_member_snapshot"
    __table_args__ = (
        ForeignKeyConstraint(
            ["board_code", "snapshot_date"],
            [
                "sector_member_snapshot_batch.board_code",
                "sector_member_snapshot_batch.snapshot_date",
            ],
            ondelete="CASCADE",
        ),
        # 保留期清理 + as-of 查询（取 ≤ trade_date 的最新一批）的前导列是 snapshot_date。
        Index("ix_sector_member_snapshot_date", "snapshot_date", "board_code"),
    )
    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False)


class SectorDailyLocal(Base):
    """独立的本地成分成交额/水位历史；不是官方板块指数 K 线。"""

    __tablename__ = "sector_daily_local"
    __table_args__ = (Index("ix_sector_daily_local_date_kind", "trade_date", "kind"),)
    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    board_name: Mapped[str | None] = mapped_column(TEXT)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    share: Mapped[Decimal | None] = mapped_column(RATIO)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    priced_count: Mapped[int] = mapped_column(Integer, nullable=False)
    universe_complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False)


class SectorMeta(Base):
    """板块名称与拼音索引（板块名散落在 sector_daily/sector_member，搜索需要一处唯一来源）。"""

    __tablename__ = "sector_meta"
    __table_args__ = (
        Index(
            "ix_sector_meta_initials",
            "name_initials",
            postgresql_ops={"name_initials": "text_pattern_ops"},
        ),
    )

    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    board_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    kind: Mapped[str | None] = mapped_column(TEXT)  # industry / concept
    name_pinyin: Mapped[str | None] = mapped_column(TEXT)
    name_initials: Mapped[str | None] = mapped_column(TEXT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorFlowTick(Base):
    """盘中逐只资金流快照（`sector-flow-live` 每 5 分钟一拍，item 270）。

    `sector_flow_tick` 是盘中水位（`sector_water_get`）的**唯一**数据源：读路径只查这张表，
    不现场打上游，agent 再多也不会放大东财压力（owner 2026-11-27 明确要求）。

    粒度选个股而不是板块：板块级可以从个股级聚合，反过来不行；动态板块的成分每天重算，
    只有逐只原始值才能保持口径可追溯。一天约 48 拍 × 5570 只 ≈ 27 万行，
    保留期 `settings.sector_flow_tick_retention_days`（默认 20 天）由 16:36 清理任务删。
    """

    __tablename__ = "sector_flow_tick"
    __table_args__ = (
        # 读路径固定按 (trade_date, max(captured_at)) 取最新一拍
        Index("ix_sector_flow_tick_date_captured", "trade_date", "captured_at"),
    )

    captured_at: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    price: Mapped[Decimal | None] = mapped_column(PRICE)  # 现价（f2）
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)  # 当日涨跌幅（f3，ratio）
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 当日累计成交额（f6，元）
    main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 当日累计主力净额（f62，元）
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorFlowRecon(Base):
    """板块资金「本地 Σ成分股 vs 上游」的影子对拍留档（每天每 kind 一行，只留 5 天）。

    不是业务表：读路径不依赖它，唯一的用途是回答「本地口径能不能替代上游」——
    连续 5 天 `compared > 0 且 mismatched/compared ≤ 1%` 才算够格（见 `docs/changelog.md`
    item 170）。按 `(trade_date, kind)` 幂等 upsert，`prune` 由对拍用例自己清。
    """

    __tablename__ = "sector_flow_recon"
    __table_args__ = (Index("ix_sector_flow_recon_date", "trade_date"),)

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(TEXT, primary_key=True)
    boards: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    compared: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    mismatched: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_no_members: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_dynamic: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_missing: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # 相对偏差无上限（见 `columns.REL_DIFF`）：上游净额趋零时会到千级。
    max_rel_diff: Mapped[Decimal | None] = mapped_column(REL_DIFF)
    median_rel_diff: Mapped[Decimal | None] = mapped_column(REL_DIFF)
    details: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    as_of: Mapped[datetime | None] = mapped_column(TZ)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class News(Base):
    """资讯。id 带来源前缀（cls-/wscn-/ths-/em-），必须定时落库（源站会翻页丢失）。"""

    __tablename__ = "news"
    __table_args__ = (
        Index("ix_news_published_at", "published_at"),
        Index("ix_news_source_published", "source", "published_at"),
        Index("ix_news_topics_gin", "topics", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)
    title: Mapped[str] = mapped_column(TEXT, nullable=False)
    content: Mapped[str | None] = mapped_column(TEXT)
    topics: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    #: 原文链接；源站给不出稳定地址时 NULL（不拼假链接）
    url: Mapped[str | None] = mapped_column(TEXT)
    #: 平台分级 0=P0 / 1=P1 / 2=P2（`news_severity`，与 `topics.level` 的源站重要度无关）
    severity: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("2")
    )
    published_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AuctionDaily(Base):
    """集合竞价（09:25 定开盘价）。match_ratio = 竞价额 / 昨日成交额。"""

    __tablename__ = "auction_daily"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        # 竞价榜：同日按竞价额排序，一个索引兼顾「某日全量」和「某日头几名」
        Index(
            "ix_auction_daily_date_amount",
            "trade_date",
            "auction_amount",
            postgresql_include=["code", "auction_price"],
        ),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    auction_price: Mapped[Decimal | None] = mapped_column(PRICE)
    prev_close: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    limit_up: Mapped[Decimal | None] = mapped_column(PRICE)
    is_limit: Mapped[bool | None] = mapped_column(Boolean)  # 竞价即涨停
    auction_volume: Mapped[int | None] = mapped_column(ID)
    auction_amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    match_ratio: Mapped[Decimal | None] = mapped_column(RATIO)
    captured_at: Mapped[datetime | None] = mapped_column(TZ)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AuctionFrame(Base):
    """集合竞价过程帧（09:15–09:25 逐帧虚拟匹配状态）。

    与 `auction_daily` 的区别：后者一天一行、只留 09:25 定盘结果；本表按
    `(code, trade_date, captured_at)` 存过程，`captured_at` 是本地抓取时刻（截断到秒），
    `source_ts` 是源端时间戳。**不被 matcher / 风控读取**（竞价撮合规则是最大成交量，
    不是五档逐档吃单），只供复盘与 agent 查询。

    缺数据不当 0：拿不到的字段留 NULL；`change_pct` 是比例（+9.99% → 0.0999）。
    """

    __tablename__ = "auction_frame"
    __table_args__ = (
        # 按「某日某时段全市场」扫帧（复盘/覆盖率）走这个索引；按单票取序列走 PK 前缀。
        Index("ix_auction_frame_date_time", "trade_date", "captured_at"),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    captured_at: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    source_ts: Mapped[datetime | None] = mapped_column(TZ)  # 源端时间戳（新浪[31]/腾讯[30]/东财 f86）
    match_price: Mapped[Decimal | None] = mapped_column(PRICE)  # 虚拟匹配价；09:25 前≠开盘价
    match_volume: Mapped[int | None] = mapped_column(ID)  # 股
    match_amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 元
    unmatched_volume: Mapped[int | None] = mapped_column(ID)  # 股；推不出写 NULL
    unmatched_side: Mapped[str | None] = mapped_column(TEXT)  # 'bid' | 'ask'
    bid1_price: Mapped[Decimal | None] = mapped_column(PRICE)
    bid1_volume: Mapped[int | None] = mapped_column(ID)
    ask1_price: Mapped[Decimal | None] = mapped_column(PRICE)
    ask1_volume: Mapped[int | None] = mapped_column(ID)
    prev_close: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    source: Mapped[str | None] = mapped_column(TEXT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbRecord(Base):
    """龙虎榜个股榜单（盘后当晚陆续发布）。

    主键 `(trade_date, trade_id)`：东财一条 TRADE_ID 就是一条上榜记录（同一只股票可能因
    「日涨幅偏离」「连续三日」等多个原因各出一条），**金额不可跨记录相加**，所以不能按
    code 去重，否则会丢记录、金额也会算错。
    """

    __tablename__ = "lhb_record"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (
        Index("ix_lhb_record_trade_date", "trade_date"),
        Index("ix_lhb_record_code_date", "code", "trade_date"),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    trade_id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    trade_market: Mapped[str | None] = mapped_column(TEXT)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    buy_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    sell_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    close_price: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    turnover_rate: Mapped[Decimal | None] = mapped_column(RATIO)
    accum_amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    net_buy: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 买入席位合计 - 卖出席位合计
    buy_inst: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 机构专用席位买入合计
    sell_inst: Mapped[Decimal | None] = mapped_column(AMOUNT)
    reason: Mapped[str | None] = mapped_column(TEXT)  # 上榜原因（EXPLANATION）
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbSeat(Base):
    """龙虎榜席位明细：每只股票买/卖各至多 5 席，`rank` 为榜单名次。

    `seat_type` 是分类口径（`inst` 机构专用 / `north` 沪深股通 / `normal` 普通营业部），
    由适配器按席位名称判定，落库时固化，避免每次查询重算法则漂移。
    """

    __tablename__ = "lhb_seat"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL
    __table_args__ = (Index("ix_lhb_seat_code_date", "code", "trade_date"),)

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    trade_id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    side: Mapped[str] = mapped_column(TEXT, primary_key=True)  # buy/sell
    rank: Mapped[int] = mapped_column(Integer, primary_key=True)  # 1..5
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    seat_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    seat_code: Mapped[str | None] = mapped_column(TEXT)
    seat_type: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'normal'"))
    buy: Mapped[Decimal | None] = mapped_column(AMOUNT)
    sell: Mapped[Decimal | None] = mapped_column(AMOUNT)
    net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    total_buy_rio: Mapped[Decimal | None] = mapped_column(RATIO)  # 买入占总额比
    rise_prob_3d: Mapped[Decimal | None] = mapped_column(RATIO)  # 席位 3 日上涨概率
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class EmotionDaily(Base):
    """每日情绪指标（内部研究口径）。

    收盘后由三池 + 前一日情绪算出，`ladder` 是 {"1": 12, "2": 5} 这样的连板天梯分布；
    盘中首页走实时现算，不读这张表。
    """

    __tablename__ = "emotion_daily"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    zt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    zb_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    dt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    zb_rate: Mapped[Decimal | None] = mapped_column(RATIO)
    max_board: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    ladder: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    promote_rate: Mapped[Decimal | None] = mapped_column(RATIO)
    premium_avg: Mapped[Decimal | None] = mapped_column(RATIO)
    sentiment: Mapped[str | None] = mapped_column(TEXT)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    computed_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SealSnapshot(Base):
    """封单快照：5 个时点（10:00/11:00/13:30/14:30/15:00）拉涨停池，错过的时点不补。"""

    __tablename__ = "seal_snapshot"
    __table_args__ = (Index("ix_seal_snapshot_date_slot", "trade_date", "slot"),)

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    slot: Mapped[str] = mapped_column(TEXT, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str | None] = mapped_column(TEXT)
    price: Mapped[Decimal | None] = mapped_column(PRICE)
    seal_amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    float_cap: Mapped[Decimal | None] = mapped_column(AMOUNT)
    seal_ratio: Mapped[Decimal | None] = mapped_column(RATIO)
    break_count: Mapped[int | None] = mapped_column(Integer)
    first_limit_time: Mapped[datetime | None] = mapped_column(TZ)
    board_count: Mapped[int | None] = mapped_column(Integer)
    ts: Mapped[datetime | None] = mapped_column(TZ)
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default="eastmoney")
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class KlineMinute(Base):
    """5 分钟线：只采当日涨停/炸板/跌停/持仓/自选（<=800 只），60 天滚动。"""

    __tablename__ = "kline_minute"
    __table_args__ = (Index("ix_kline_minute_code_date", "code", "trade_date"),)

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    bar_time: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    klt: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("5"))
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    volume: Mapped[int] = mapped_column(ID, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default="eastmoney")
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class StockTheme(Base):
    """个股题材标签（东财 f100 行业 / f127 地域 / f129 概念）。"""

    __tablename__ = "stock_theme"
    __table_args__ = (Index("ix_stock_theme_trade_date", "trade_date"),)

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    name: Mapped[str | None] = mapped_column(TEXT)
    industry: Mapped[str | None] = mapped_column(TEXT)
    region: Mapped[str | None] = mapped_column(TEXT)
    themes: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default="eastmoney")
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class ThemeDaily(Base):
    """每日题材榜：按题材聚合涨停家数、最高板、涉及个股。"""

    __tablename__ = "theme_daily"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    theme: Mapped[str] = mapped_column(TEXT, primary_key=True)
    zt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_board: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    board_sum: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    codes: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class StockFlow(Base):
    """个股资金流（东财 ulist f62/f66/f72/f84 口径，比例字段已转 ratio）。"""

    __tablename__ = "stock_flow"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    main_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    super_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    super_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    big_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    big_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    small_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    small_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class FactValuation(Base):
    """日频估值/量比/市值（东财 `ulist` 当日快照，S2）。

    为什么单独一张表：估值来自东财 `ulist` 的另一次采集，只有「当前时点」值；
    OHLC 在 `kline_daily`、资金流在 `stock_flow`，三者的采集时点/失败模式/回补能力
    都不同。混表会让「OHLC 有、估值没采到」变成整行缺。

    - `pe_ttm` / `pb` 是倍数（亏损可为负），`volume_ratio` 是量比 multiple；
    - `total_cap` / `float_cap` 单位元；
    - 主键 `(code, trade_date)`：同日重跑只补 NULL，不覆盖已有值（见仓储 upsert）。
    """

    __tablename__ = "fact_valuation"
    __table_args__ = (
        Index(
            "ix_fact_valuation_date",
            "trade_date",
            postgresql_include=["pe_ttm", "pb", "volume_ratio", "total_cap", "float_cap"],
        ),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pe_ttm: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    pb: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    #: P1 起由 fact_finance 回填/现算；S2 采集器不写这一列。
    ps_ttm: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    volume_ratio: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    total_cap: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    float_cap: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default="eastmoney")
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class MarginTradeDaily(Base):
    """两融交易余额日频（融资 / 融券 / 合计），单位元。

    北向三列（两融标的数、北向成交额、额度余额）上游已结构性不可得：
    标的数不在 RPTA_RZRQ_LSHJ 返回里，北向净买入 2024-08 起停发、额度余额不再披露。
    曾用名 `margin_north_daily`，2026-11 瘦身改名。
    """

    __tablename__ = "margin_trade_daily"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    margin_balance: Mapped[Decimal | None] = mapped_column(AMOUNT)
    margin_finance: Mapped[Decimal | None] = mapped_column(AMOUNT)
    margin_securities: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class PoolFlow(Base):
    """板块资金池日频（板块主力净流入与涨停股主力净流入）。"""

    __tablename__ = "pool_flow"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(TEXT, primary_key=True)  # industry/concept/zt
    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    zt_main_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    share_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class IndexMeta(Base):
    """指数元数据（6 只：sh/sz/cyb/kc50/bj50/hs300）。"""

    __tablename__ = "index_meta"

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    secid: Mapped[str | None] = mapped_column(TEXT)
    kind: Mapped[str | None] = mapped_column(TEXT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class OverseasKline(Base):
    """外盘指数日线（纳指/道指/恒生等），`us_date` 是美股当地交易日。"""

    __tablename__ = "overseas_kline"
    source: Mapped[str | None] = mapped_column(TEXT)  # P3 来源标记：旧行为 NULL

    secid: Mapped[str] = mapped_column(TEXT, primary_key=True)
    us_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal | None] = mapped_column(PRICE)
    high: Mapped[Decimal | None] = mapped_column(PRICE)
    low: Mapped[Decimal | None] = mapped_column(PRICE)
    close: Mapped[Decimal | None] = mapped_column(PRICE)
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    volume: Mapped[int | None] = mapped_column(ID)
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class MarketIntraday(Base):
    """盘中情绪快照（每 3 分钟一行），用于首页盘中曲线。"""

    __tablename__ = "market_intraday"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    captured_at: Mapped[datetime] = mapped_column(TZ, primary_key=True)
    zt_count: Mapped[int | None] = mapped_column(Integer)
    zb_count: Mapped[int | None] = mapped_column(Integer)
    dt_count: Mapped[int | None] = mapped_column(Integer)
    zb_rate: Mapped[Decimal | None] = mapped_column(RATIO)
    max_board: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbOrg(Base):
    """龙虎榜机构专用席位统计（按上榜原因分组）。"""

    __tablename__ = "lhb_org"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    explanation: Mapped[str] = mapped_column(TEXT, primary_key=True)
    buy_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    sell_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ratio: Mapped[Decimal | None] = mapped_column(RATIO)
    buy_times: Mapped[int | None] = mapped_column(Integer)
    sell_times: Mapped[int | None] = mapped_column(Integer)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbStockStat(Base):
    """龙虎榜个股统计（派生）：机构净额、机构与席位差、资金拆分、集中度。"""

    __tablename__ = "lhb_stock_stat"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    primary_trade_id: Mapped[str | None] = mapped_column(TEXT)
    inst_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    seat_inst_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    north_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    active_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    normal_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    top_buy_seat: Mapped[str | None] = mapped_column(TEXT)
    concentration: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbMarketStat(Base):
    """龙虎榜全市场统计（派生）：上榜家数、资金合计、资金温度分。"""

    __tablename__ = "lhb_market_stat"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    lhb_count: Mapped[int | None] = mapped_column(Integer)
    record_count: Mapped[int | None] = mapped_column(Integer)
    net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    inst_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    active_net_amt: Mapped[Decimal | None] = mapped_column(AMOUNT)
    capital_score: Mapped[Decimal | None] = mapped_column(RATIO)
    capital_state: Mapped[str | None] = mapped_column(TEXT)
    top_net: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbSeatStats(Base):
    """席位画像（派生）：近 N 日买卖次数、次日/三日收益、连板命中、HHI、评分等级。"""

    __tablename__ = "lhb_seat_stats"

    seat_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    as_of_date: Mapped[date] = mapped_column(Date, primary_key=True)
    seat_name: Mapped[str | None] = mapped_column(TEXT)
    window_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("90"))
    n_buy: Mapped[int | None] = mapped_column(Integer)
    n_sell: Mapped[int | None] = mapped_column(Integer)
    net_sum: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ret1_mean: Mapped[Decimal | None] = mapped_column(RATIO)
    ret3_mean: Mapped[Decimal | None] = mapped_column(RATIO)
    win1: Mapped[Decimal | None] = mapped_column(RATIO)
    lianban_hit: Mapped[Decimal | None] = mapped_column(RATIO)
    inst_cooccur: Mapped[Decimal | None] = mapped_column(RATIO)
    hhi: Mapped[Decimal | None] = mapped_column(RATIO)
    score: Mapped[Decimal | None] = mapped_column(RATIO)
    grade: Mapped[str | None] = mapped_column(TEXT)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbSeatAlias(Base):
    """席位展示别名（一个席位一个别名，对应历史数据 lhb_seat_alias）。"""

    __tablename__ = "lhb_seat_alias"

    seat_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    alias: Mapped[str] = mapped_column(TEXT, nullable=False)
    style: Mapped[str | None] = mapped_column(TEXT)
    confidence: Mapped[Decimal | None] = mapped_column(RATIO)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbAliasSeat(Base):
    """别名与席位多对多（同一席位可被多个别名共用）。"""

    __tablename__ = "lhb_alias_seat"

    alias: Mapped[str] = mapped_column(TEXT, primary_key=True)
    seat_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    seat_name: Mapped[str | None] = mapped_column(TEXT)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)
    confidence: Mapped[Decimal | None] = mapped_column(RATIO)
    note: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbAliasProfile(Base):
    """游资/机构画像（别名维度聚合）：历史数据 lhb_alias_profile 投影。"""

    __tablename__ = "lhb_alias_profile"

    alias: Mapped[str] = mapped_column(TEXT, primary_key=True)
    alias_type: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'youzi'"))
    style: Mapped[str | None] = mapped_column(TEXT)
    description: Mapped[str | None] = mapped_column(TEXT)
    seat_count: Mapped[int | None] = mapped_column(Integer)
    window_days: Mapped[int | None] = mapped_column(Integer)
    n_buy: Mapped[int | None] = mapped_column(Integer)
    n_sell: Mapped[int | None] = mapped_column(Integer)
    n_days: Mapped[int | None] = mapped_column(Integer)
    n_codes: Mapped[int | None] = mapped_column(Integer)
    buy_sum: Mapped[Decimal | None] = mapped_column(AMOUNT)
    sell_sum: Mapped[Decimal | None] = mapped_column(AMOUNT)
    net_sum: Mapped[Decimal | None] = mapped_column(AMOUNT)
    avg_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ret1_mean: Mapped[Decimal | None] = mapped_column(RATIO)
    ret3_mean: Mapped[Decimal | None] = mapped_column(RATIO)
    gap1_mean: Mapped[Decimal | None] = mapped_column(RATIO)
    win1: Mapped[Decimal | None] = mapped_column(RATIO)
    lianban_hit: Mapped[Decimal | None] = mapped_column(RATIO)
    inst_cooccur: Mapped[Decimal | None] = mapped_column(RATIO)
    max_net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    max_net_code: Mapped[str | None] = mapped_column(TEXT)
    max_net_date: Mapped[date | None] = mapped_column(Date)
    activity_rank: Mapped[int | None] = mapped_column(Integer)
    score: Mapped[Decimal | None] = mapped_column(RATIO)
    grade: Mapped[str | None] = mapped_column(TEXT)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    top_seats: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    top_codes: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    last_active: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str | None] = mapped_column(TEXT)
    confidence: Mapped[Decimal | None] = mapped_column(RATIO)
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class MarketSource(Base):
    """行情源物化（P1 合一源注册表）：代码目录是事实源，本表只存运行期可调项。

    `market_source` / `market_source_capability` 由启动 seed 从
    `app/marketdata/domain/source_catalog.py` 物化；管理员只改这里的
    `enabled` / `priority`（以及能力的 `enabled` / `priority` / `equivalence` /
    `limitations`）。seed 不覆盖管理员值，目录里删掉的源只置 `enabled=false` 并留
    `notes` 痕迹，不物理删除（审计要能回看历史）。
    """

    __tablename__ = "market_source"

    name: Mapped[str] = mapped_column(TEXT, primary_key=True)
    label: Mapped[str] = mapped_column(TEXT, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    notes: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MarketSourceCapability(Base):
    """「源 × 能力」物化：哪些源能提供哪个能力，以及管理员调过的开关/优先级。

    `methods` / `mode` / `min_rows` 等是代码事实，不落库；这里只有可调项与
    `equivalence` / `limitations`（文案可被管理员修正）加上 `updated_at`。
    """

    __tablename__ = "market_source_capability"
    __table_args__ = (
        CheckConstraint(
            "equivalence IN ('exact', 'partial', 'derived')",
            name="equivalence",
        ),
        Index(
            "ix_msc_cap_priority",
            "capability",
            "priority",
            postgresql_where=text("enabled"),
        ),
    )

    source: Mapped[str] = mapped_column(
        TEXT,
        ForeignKey(
            "market_source.name",
            ondelete="CASCADE",
            name="fk_market_source_capability_source_market_source",
        ),
        primary_key=True,
    )
    capability: Mapped[str] = mapped_column(TEXT, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    equivalence: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'exact'")
    )
    limitations: Mapped[list[str]] = mapped_column(
        ARRAY(TEXT), nullable=False, server_default=text("'{}'::text[]")
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MarketSourceHealth(Base):
    """源级健康快照（P2）：一个 (源, 能力) 一行，路由与探活共用。

    **写入口只有** `marketdata/infrastructure/source_health.py` 的
    `SqlSourceHealthRepository.flush()`：进程内 `SourceHealthStore` 是权威，按
    `SOURCE_HEALTH_FLUSH_SECONDS` 批量 upsert，状态迁移时立即写一行（写放大护栏 R4）。
    因此本表允许「短暂落后于内存」，读取方（管理后台）要接受这一点。

    `status` 的状态机见 `marketdata/domain/source_health.py`；`cooling` 到期后由探活
    转 `unknown`（半开），`disabled` 只在目录禁用时出现。
    """

    __tablename__ = "market_source_health"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source", "capability"],
            [
                "market_source_capability.source",
                "market_source_capability.capability",
            ],
            name="fk_market_source_health_source_market_source_capability",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('ok', 'degraded', 'cooling', 'unknown', 'disabled')",
            name="status",
        ),
        Index("ix_msh_status", "status", "cooldown_until"),
    )

    source: Mapped[str] = mapped_column(TEXT, primary_key=True)
    capability: Mapped[str] = mapped_column(TEXT, primary_key=True)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'unknown'")
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    consecutive_successes: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    latency_ms_ewma: Mapped[int | None] = mapped_column(Integer)
    last_ok_at: Mapped[datetime | None] = mapped_column(TZ)
    last_error_at: Mapped[datetime | None] = mapped_column(TZ)
    last_error_kind: Mapped[str | None] = mapped_column(TEXT)
    cooldown_until: Mapped[datetime | None] = mapped_column(TZ)
    last_probe_at: Mapped[datetime | None] = mapped_column(TZ)
    last_switch_at: Mapped[datetime | None] = mapped_column(TZ)
    switches_24h: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    detail: Mapped[dict | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MarketDataGap(Base):
    """采集缺口行（P3.3）：一次调度数据点失败/空结果的显式记录。

    只记调度链路（sync_runner 的采集任务），实时读请求失败只更新源健康；
    例外是 `(lhb, partial)` 这类**日级完整性标记**：列表读侧未取尽也可写
    （第 6/7 轮评审），但它与采集侧同键（`source=''`）、且只记不 resolve、
    `reopen=False`——已 `resolved` 的行只更新留痕不重开（读侧的偶发失败不
    翻转已收口日期的已发布判据）。
    行按 `(trade_date, data_point, code, source)` 幂等累加 attempts，恢复后
    置 `resolved_at` 而不删除；保留任务只清已解决且超过保留天数的旧行。
    采集侧 `record` 默认 `reopen=True`：已 resolve 的同键行遇新失败会重新
    打开并 +attempts（窗口关后的手动重采失败必须重新可见）。
    """

    __tablename__ = "market_data_gap"
    __table_args__ = (
        UniqueConstraint(
            "trade_date",
            "data_point",
            "code",
            "source",
            name="uq_market_data_gap",
        ),
        Index(
            "ix_market_data_gap_open",
            "trade_date",
            "data_point",
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    data_point: Mapped[str] = mapped_column(TEXT, nullable=False)
    code: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    source: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    error_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    first_seen_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(TZ)
    detail: Mapped[dict | None] = mapped_column(JSONB)
    trace_id: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
