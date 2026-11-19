"""marketdata 领域模型（纯 dataclass，零框架依赖）。

字段与 `docs/data-source-port.md` §三 一一对应；所有数据带双时间戳：
- `as_of`：事实时点（数据源决定，禁止拿 now() 冒充）
- `ingested_at`：入库时点
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

PRICE = Decimal
AMOUNT = Decimal
RATIO = Decimal


def _pt(price: Decimal | None) -> str | None:
    return None if price is None else str(price)


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


@dataclass(frozen=True, slots=True)
class Quote:
    """实时行情。`change_pct` 是比例（0.0512 = +5.12%）。"""

    code: str
    name: str
    price: PRICE
    change_pct: RATIO
    prev_close: PRICE
    limit_up: PRICE | None
    limit_down: PRICE | None
    volume: int          # 成交量（股）
    amount: AMOUNT       # 成交额（元）
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    open: PRICE | None = None
    high: PRICE | None = None
    low: PRICE | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "price": str(self.price),
            "change_pct": str(self.change_pct),
            "prev_close": str(self.prev_close),
            "limit_up": _pt(self.limit_up),
            "limit_down": _pt(self.limit_down),
            "volume": self.volume,
            "amount": str(self.amount),
            "open": _pt(self.open),
            "high": _pt(self.high),
            "low": _pt(self.low),
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class RankingItem:
    """全市场排行列表的一行。拿不到的字段为 None（进 gap），绝不填 0。

    `change_pct` / `turnover_rate` 与 Quote 一致，是比例（0.0512 = +5.12%）。
    """

    code: str
    name: str
    price: PRICE | None
    change_pct: RATIO | None
    volume: int | None      # 成交量（股）
    amount: AMOUNT | None   # 成交额（元）
    turnover_rate: RATIO | None
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "volume": self.volume,
            "amount": str(self.amount) if self.amount is not None else None,
            "turnover_rate": (
                str(self.turnover_rate) if self.turnover_rate is not None else None
            ),
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class StockExtras:
    """个股详情页的估值/资金字段（东财 ulist 专有，腾讯/新浪没有）。"""

    code: str
    turnover_rate: RATIO | None = None   # 换手率（比例）
    volume_ratio: RATIO | None = None    # 量比
    pe_ttm: RATIO | None = None          # 市盈率（动）
    pb: RATIO | None = None              # 市净率
    float_cap: AMOUNT | None = None      # 流通市值（元）
    total_cap: AMOUNT | None = None      # 总市值（元）
    main_net: AMOUNT | None = None       # 主力净流入（元）
    industry: str | None = None          # 所属行业（东财口径）

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "turnover_rate": _str(self.turnover_rate),
            "volume_ratio": _str(self.volume_ratio),
            "pe_ttm": _str(self.pe_ttm),
            "pb": _str(self.pb),
            "float_cap": _str(self.float_cap),
            "total_cap": _str(self.total_cap),
            "main_net": _str(self.main_net),
            "industry": self.industry,
        }


@dataclass(frozen=True, slots=True)
class DepthLevel:
    price: PRICE
    qty: int  # 股

    def to_payload(self) -> dict:
        return {"price": str(self.price), "qty": self.qty}


@dataclass(frozen=True, slots=True)
class Depth:
    """五档盘口（腾讯/新浪；东财不返回五档）。`ts` 用于撮合计算盘口年龄。"""

    code: str
    bids: tuple[DepthLevel, ...]  # 买一 → 买五
    asks: tuple[DepthLevel, ...]  # 卖一 → 卖五
    ts: datetime
    ingested_at: datetime
    source: str = "tencent"

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "bids": [level.to_payload() for level in self.bids],
            "asks": [level.to_payload() for level in self.asks],
            "ts": self.ts.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Kline:
    """日/周/月 K 线（价格已按复权口径）。"""

    code: str
    trade_date: date
    open: PRICE
    high: PRICE
    low: PRICE
    close: PRICE
    volume: int
    amount: AMOUNT | None
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "trade_date": self.trade_date.isoformat(),
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
            "volume": self.volume,
            "amount": str(self.amount) if self.amount is not None else None,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ZtStock:
    """涨停池个股。盘前=昨日最终；盘中=截至当前（可炸板）；15:05 后=当日最终。"""

    code: str
    name: str
    first_limit_time: datetime | None
    last_limit_time: datetime | None
    break_count: int
    seal_amount: AMOUNT
    turnover_pct: RATIO
    limit_days: int
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    price: PRICE | None = None
    change_pct: RATIO | None = None
    sector: str | None = None
    board_count: int | None = None      # 连板数（= lbc，与 limit_days 同源，语义更直观）
    zt_stat: str | None = None          # "N日M板"
    seal_ratio: RATIO | None = None     # 封单额 / 流通市值
    float_cap: AMOUNT | None = None     # 流通市值
    amount: AMOUNT | None = None        # 成交额

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "first_limit_time": self.first_limit_time.isoformat() if self.first_limit_time else None,
            "last_limit_time": self.last_limit_time.isoformat() if self.last_limit_time else None,
            "break_count": self.break_count,
            "seal_amount": str(self.seal_amount),
            "turnover_pct": str(self.turnover_pct),
            "limit_days": self.limit_days,
            "board_count": self.board_count if self.board_count is not None else self.limit_days,
            "zt_stat": self.zt_stat,
            "seal_ratio": str(self.seal_ratio) if self.seal_ratio is not None else None,
            "float_cap": str(self.float_cap) if self.float_cap is not None else None,
            "amount": str(self.amount) if self.amount is not None else None,
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "sector": self.sector,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ZbStock:
    """炸板池个股（曾涨停但收盘未封住）。"""

    code: str
    name: str
    first_limit_time: datetime | None
    break_count: int
    turnover_pct: RATIO
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    price: PRICE | None = None
    change_pct: RATIO | None = None
    sector: str | None = None
    amount: AMOUNT | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "first_limit_time": self.first_limit_time.isoformat() if self.first_limit_time else None,
            "break_count": self.break_count,
            "turnover_pct": str(self.turnover_pct),
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "sector": self.sector,
            "amount": str(self.amount) if self.amount is not None else None,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class DtStock:
    """跌停池个股。`days` 是连续跌停天数。"""

    code: str
    name: str
    days: int
    turnover_pct: RATIO
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    price: PRICE | None = None
    change_pct: RATIO | None = None
    sector: str | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "days": self.days,
            "turnover_pct": str(self.turnover_pct),
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "sector": self.sector,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class SprintStock:
    """强势股池（涨幅居前的非涨停股，仅当日口径，上游不认历史日期）。"""

    code: str
    name: str
    price: PRICE | None
    change_pct: RATIO | None
    turnover_pct: RATIO | None
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    sector: str | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "turnover_pct": str(self.turnover_pct) if self.turnover_pct is not None else None,
            "sector": self.sector,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class DragonTiger:
    """龙虎榜个股（16:00 后才公布当日数据）。"""

    code: str
    name: str
    trade_date: date
    net_buy: AMOUNT
    buy_inst: tuple[str, ...]
    sell_inst: tuple[str, ...]
    reason: str
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "trade_date": self.trade_date.isoformat(),
            "net_buy": str(self.net_buy),
            "buy_inst": list(self.buy_inst),
            "sell_inst": list(self.sell_inst),
            "reason": self.reason,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class LhbSeat:
    """龙虎榜席位（买/卖前五）。`seat_type` 用于快速筛机构/北向。"""

    name: str
    side: str               # buy / sell
    buy: AMOUNT
    sell: AMOUNT
    net: AMOUNT
    seat_type: str = "normal"   # inst / north / normal

    def to_payload(self) -> dict:
        return {
            "name": self.name,
            "side": self.side,
            "buy": str(self.buy),
            "sell": str(self.sell),
            "net": str(self.net),
            "seat_type": self.seat_type,
        }


@dataclass(frozen=True, slots=True)
class ZtReason:
    """涨停原因（同花顺涨停揭秘）：reason 原样存「A+B+C」，tags 是拆开的标签。"""

    trade_date: date
    code: str
    name: str
    reason: str | None
    tags: tuple[str, ...]
    limit_up_type: str | None
    high_days: str | None
    first_seal: str | None
    as_of: datetime
    ingested_at: datetime
    source: str = "10jqka"

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "code": self.code,
            "name": self.name,
            "reason": self.reason,
            "tags": list(self.tags),
            "limit_up_type": self.limit_up_type,
            "high_days": self.high_days,
            "first_seal": self.first_seal,
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class LhbDetail:
    """个股龙虎榜明细（含买卖席位），比 `DragonTiger` 多席位与换手/成交额。"""

    code: str
    name: str
    trade_date: date
    close_price: PRICE
    change_pct: RATIO
    turnover_rate: RATIO
    accum_amount: AMOUNT
    net_buy: AMOUNT
    buy_inst: AMOUNT
    sell_inst: AMOUNT
    reason: str
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney"
    seats_buy: tuple[LhbSeat, ...] = ()
    seats_sell: tuple[LhbSeat, ...] = ()

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "trade_date": self.trade_date.isoformat(),
            "close_price": _pt(self.close_price),
            "change_pct": str(self.change_pct),
            "turnover_rate": str(self.turnover_rate),
            "accum_amount": str(self.accum_amount),
            "net_buy": str(self.net_buy),
            "buy_inst": str(self.buy_inst),
            "sell_inst": str(self.sell_inst),
            "reason": self.reason,
            "seats_buy": [seat.to_payload() for seat in self.seats_buy],
            "seats_sell": [seat.to_payload() for seat in self.seats_sell],
            "as_of": self.as_of.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class SectorFlow:
    """板块资金流 + 水位。"""

    sector_code: str
    sector_name: str
    net_inflow: AMOUNT
    level: dict = field(default_factory=dict)
    as_of: datetime | None = None
    ingested_at: datetime | None = None
    source: str = "eastmoney"
    kind: str = "industry"              # industry / concept
    change_pct: RATIO = Decimal(0)
    turnover_pct: RATIO = Decimal(0)
    amount: AMOUNT = Decimal(0)
    up_count: int = 0
    down_count: int = 0

    def to_payload(self) -> dict:
        return {
            "sector_code": self.sector_code,
            "sector_name": self.sector_name,
            "kind": self.kind,
            "net_inflow": str(self.net_inflow),
            "change_pct": str(self.change_pct),
            "turnover_pct": str(self.turnover_pct),
            "amount": str(self.amount),
            "up_count": self.up_count,
            "down_count": self.down_count,
            "level": self.level,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "ingested_at": self.ingested_at.isoformat() if self.ingested_at else None,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class SectorMember:
    """板块成分股（东财 b:BKxxxx）。"""

    sector_code: str
    code: str
    name: str
    price: PRICE
    change_pct: RATIO
    amount: AMOUNT
    turnover_pct: RATIO

    def to_payload(self) -> dict:
        return {
            "sector_code": self.sector_code,
            "code": self.code,
            "name": self.name,
            "price": _pt(self.price),
            "change_pct": str(self.change_pct),
            "amount": str(self.amount),
            "turnover_pct": str(self.turnover_pct),
        }


@dataclass(frozen=True, slots=True)
class SectorFlowPoint:
    """板块资金流历史（fflow/daykline）。"""

    trade_date: date
    main_net: AMOUNT
    main_pct: RATIO
    small_net: AMOUNT
    mid_net: AMOUNT
    big_net: AMOUNT
    super_net: AMOUNT
    close: PRICE
    change_pct: RATIO

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "main_net": str(self.main_net),
            "main_pct": str(self.main_pct),
            "small_net": str(self.small_net),
            "mid_net": str(self.mid_net),
            "big_net": str(self.big_net),
            "super_net": str(self.super_net),
            "close": _pt(self.close),
            "change_pct": str(self.change_pct),
        }


@dataclass(frozen=True, slots=True)
class News:
    """资讯（财联社等，必须定时落库，不能翻页）。"""

    id: str
    source: str
    title: str
    content: str
    published_at: datetime
    ingested_at: datetime

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "title": self.title,
            "content": self.content,
            "published_at": self.published_at.isoformat(),
            "ingested_at": self.ingested_at.isoformat(),
        }
