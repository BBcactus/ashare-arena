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
    Date,
    Index,
    Integer,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT, TZ
from app.shared.infra.db import Base


class Security(Base):
    """证券主数据。代码即主键：全市场唯一的 6 位代码，撞号的指数单独放 `index_kline`。"""

    __tablename__ = "securities"

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    market: Mapped[str] = mapped_column(TEXT, nullable=False)  # 主板/创业板/科创板/北交所
    board: Mapped[str | None] = mapped_column(TEXT)  # 细分板块
    is_st: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    listed_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class KlineDaily(Base):
    """个股日线。主键 `(code, trade_date)`：单票取序列、全断面取截面都靠它。

    价格两套口径并存：`open/high/low/close` 是**不复权原价**（真实成交价，唯一事实，
    且不随未来分红而变——可审计可重放）；`adj_*` 是数据源给的**前复权**派生列，
    供回测/长周期指标使用。前复权在累计分红送转多的老票上会被算成 0 或负数
    （如 600000 2000-01-04 原价 25.57 → 前复权 -2.08），这类行 `adj_*` 落 NULL。
    """

    __tablename__ = "kline_daily"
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
    volume: Mapped[int] = mapped_column(ID, nullable=False)  # 股
    amount: Mapped[Decimal | None] = mapped_column(AMOUNT)  # 90 年代早期个别行缺成交额 → NULL
    change_pct: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class IndexKline(Base):
    """指数日线，与个股分表（000001 是上证指数，同时是平安银行，全靠分表消歧）。"""

    __tablename__ = "index_kline"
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
    """3 秒行情快照。`ts` 是 as_of；`etl_error` 标记采集异常（缺数据不当 0）。

    写入量最大的一张表（全市场 × 每 3 秒 ≈ 500 万行/天）：主键 `(code, ts)` 兼作
    「单票最新/序列」索引，另留一个 `ts` 索引给「某一时刻全市场截面」。
    """

    __tablename__ = "quote_tick"
    __table_args__ = (Index("ix_quote_tick_ts", "ts"),)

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
    __table_args__ = (Index("ix_quote_book_ts", "ts"),)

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
    """板块水位（行业/概念/申万四口径）。crowd = share / 5日均值。"""

    __tablename__ = "sector_daily"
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
    share: Mapped[Decimal | None] = mapped_column(RATIO)  # 成交额占同 kind 比
    rank_pct: Mapped[Decimal | None] = mapped_column(RATIO)  # 60 日分位
    crowd: Mapped[Decimal | None] = mapped_column(RATIO)
    share_delta: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class SectorFlowDaily(Base):
    """板块资金流日线（对应 longtou 的 board_flow：fflow/daykline 口径）。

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

    board_code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    board_name: Mapped[str | None] = mapped_column(TEXT)
    weight: Mapped[Decimal | None] = mapped_column(RATIO)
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
    published_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AuctionDaily(Base):
    """集合竞价（09:25 定开盘价）。match_ratio = 竞价额 / 昨日成交额。"""

    __tablename__ = "auction_daily"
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
    auction_volume: Mapped[int | None] = mapped_column(ID)
    auction_amount: Mapped[Decimal | None] = mapped_column(AMOUNT)
    match_ratio: Mapped[Decimal | None] = mapped_column(RATIO)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class LhbRecord(Base):
    """龙虎榜个股榜单（16:00 后公布）。主键 `(trade_date, code)`：一天一只一次。"""

    __tablename__ = "lhb_record"
    __table_args__ = (
        Index("ix_lhb_record_trade_date", "trade_date"),
        Index("ix_lhb_record_code_date", "code", "trade_date"),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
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
    __table_args__ = (Index("ix_lhb_seat_code_date", "code", "trade_date"),)

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    side: Mapped[str] = mapped_column(TEXT, primary_key=True)  # buy/sell
    rank: Mapped[int] = mapped_column(Integer, primary_key=True)  # 1..5
    seat_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    seat_type: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'normal'"))
    buy: Mapped[Decimal | None] = mapped_column(AMOUNT)
    sell: Mapped[Decimal | None] = mapped_column(AMOUNT)
    net: Mapped[Decimal | None] = mapped_column(AMOUNT)
    ingested_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
