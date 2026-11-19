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
    amount: AMOUNT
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
            "amount": str(self.amount),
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
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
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
class SectorFlow:
    """板块资金流 + 水位。"""

    sector_code: str
    sector_name: str
    net_inflow: AMOUNT
    level: dict = field(default_factory=dict)
    as_of: datetime | None = None
    ingested_at: datetime | None = None
    source: str = "eastmoney"

    def to_payload(self) -> dict:
        return {
            "sector_code": self.sector_code,
            "sector_name": self.sector_name,
            "net_inflow": str(self.net_inflow),
            "level": self.level,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "ingested_at": self.ingested_at.isoformat() if self.ingested_at else None,
            "source": self.source,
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
