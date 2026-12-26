"""marketdata 领域模型（纯 dataclass，零框架依赖）。

字段与 `docs/data-source-port.md` §三 一一对应；所有数据带双时间戳：
- `as_of`：事实时点（数据源决定，禁止拿 now() 冒充）
- `ingested_at`：入库时点
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from app.shared.events.domain.models import Severity
from app.shared.kernel.time import to_beijing_iso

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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class IndexQuote:
    """指数盘中实时报价（东财 `ulist`，与个股 `get_quotes` 不是同一套字段）。

    `change_pct` 是比例（0.0123 = +1.23%）。停牌/无现价的标的由适配器直接跳过，
    不会以 0 或昨收冒充——「拿不到」不能变成「没变化」。

    `open` 是当日开盘价（东财 `f17`）。它排在最后且带默认值：只有顶栏快照需要
    开盘价，别处构造报价不必关心；旧调用点不传就是 `None`，下游按「拿不到」处理。
    """

    secid: str
    code: str
    name: str
    price: PRICE
    change_pct: RATIO | None
    prev_close: PRICE | None
    high: PRICE | None
    low: PRICE | None
    amount: AMOUNT | None
    as_of: datetime
    ingested_at: datetime
    source: str = "eastmoney_ulist"
    open: PRICE | None = None


@dataclass(frozen=True, slots=True)
class RankingPage:
    """排行分页结果。`total` 来自上游 `data.total`；None 表示上游未返回，绝不伪造。"""

    items: list[RankingItem]
    total: int | None = None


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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
            "ts": to_beijing_iso(self.ts),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
    # 后复权口径（hfq_* 列）：raw 存原始价，hfq 存后复权，前复权只作 adj_* 派生
    hfq_open: PRICE | None = None
    hfq_high: PRICE | None = None
    hfq_low: PRICE | None = None
    hfq_close: PRICE | None = None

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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class DailySnapshot:
    """全市场当日日线快照（收盘后一次批量拉取的结果）。

    `bars` 只含当日确有成交的票；停牌/无成交的票不在里面（缺数据不当 0）。
    `failed_pages` / `truncated` 用于上层判断快照是否完整：不完整时仍可先落部分，
    但必须把缺口写进 `gap`，不能当成「全市场都齐了」。
    """

    trade_date: date
    bars: tuple[DailyBar, ...]
    pages: int = 0
    failed_pages: tuple[int, ...] = ()
    truncated: bool = False
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class DailyBar:
    """单日 K 线（主列口径 = 不复权原价，供 `kline_daily` 回补/增量）。

    与 `Kline` 的区别：这里是「只补缺」的写入单位，只要主列 + 涨跌幅，
    不带前/后复权派生列；`change_pct` 是**比例**（1.59% → 0.0159），
    与全库一致，见 `docs/data-bootstrap.md`。
    """

    code: str
    trade_date: date
    open: PRICE
    high: PRICE
    low: PRICE
    close: PRICE
    volume: int
    amount: AMOUNT | None
    change_pct: RATIO | None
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
            "change_pct": None if self.change_pct is None else str(self.change_pct),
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
            "first_limit_time": to_beijing_iso(self.first_limit_time),
            "last_limit_time": to_beijing_iso(self.last_limit_time),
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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
            "first_limit_time": to_beijing_iso(self.first_limit_time),
            "break_count": self.break_count,
            "turnover_pct": str(self.turnover_pct),
            "price": _pt(self.price),
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "sector": self.sector,
            "amount": str(self.amount) if self.amount is not None else None,
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class DragonTiger:
    """龙虎榜个股（盘后当晚才陆续发布，通常 19:20 后才稳定）。"""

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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
    seat_code: str | None = None
    total_buy_rio: RATIO | None = None    # 买入占当日总成交比
    rise_prob_3d: RATIO | None = None     # 席位近 3 日上涨概率

    def to_payload(self) -> dict:
        return {
            "name": self.name,
            "side": self.side,
            "buy": str(self.buy),
            "sell": str(self.sell),
            "net": str(self.net),
            "seat_type": self.seat_type,
            "seat_code": self.seat_code,
            "total_buy_rio": None if self.total_buy_rio is None else str(self.total_buy_rio),
            "rise_prob_3d": None if self.rise_prob_3d is None else str(self.rise_prob_3d),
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
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
    trade_id: str = ""          # 东财一条上榜记录的唯一 ID（金额不可跨记录相加）
    trade_market: str | None = None
    buy_amt: AMOUNT = Decimal(0)
    sell_amt: AMOUNT = Decimal(0)
    is_primary: bool = True     # 同一只股票多条上榜记录时，|净额| 最大的那条
    source: str = "eastmoney"
    seats_buy: tuple[LhbSeat, ...] = ()
    seats_sell: tuple[LhbSeat, ...] = ()

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "trade_date": self.trade_date.isoformat(),
            "trade_id": self.trade_id,
            "trade_market": self.trade_market,
            "is_primary": self.is_primary,
            "close_price": _pt(self.close_price),
            "change_pct": str(self.change_pct),
            "turnover_rate": str(self.turnover_rate),
            "accum_amount": str(self.accum_amount),
            "buy_amt": str(self.buy_amt),
            "sell_amt": str(self.sell_amt),
            "net_buy": str(self.net_buy),
            "buy_inst": str(self.buy_inst),
            "sell_inst": str(self.sell_inst),
            "reason": self.reason,
            "seats_buy": [seat.to_payload() for seat in self.seats_buy],
            "seats_sell": [seat.to_payload() for seat in self.seats_sell],
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
            "source": self.source,
        }


def target_day_details(details: Sequence[LhbDetail], trade_date: date) -> list[LhbDetail]:
    """本批落在 `trade_date` 的明细——raw 层与派生层共用的目标日判据。

    只有本批「完整覆盖」的交易日（`get_lhb_detail(target)` 按日取数）才能整日替换；
    其余交易日是上游混入的零散记录，只做精确替换或整体跳过。两层必须用同一判据：
    一层整日删、另一层跳过时，异常输入（全顺带日 / 空批）会把某一天的既有行删空。
    """
    return [detail for detail in details if detail.trade_date == trade_date]


@dataclass(frozen=True, slots=True)
class LhbBatch:
    """一次龙虎榜批量取数：明细列表 + 三报表完整性元数据。

    `partial_reports` 收录**未取尽**的报表名（页拉取失败、或达到翻页上限仍有剩余行）；
    空元组 = 三报表都翻到上游 total 的末尾、可按「完整落库」处理。为什么必须带这份
    元数据：`SyncLhb` 的窗口轮询用 `lhb_landed` 决定「当天已落库就不再爬」，若把
    只取到部分页的批次也当成完整，缺的行会永久静默缺失（评分侧再把缺失股票当
    「已发布未上榜」真 0）。消费方不允许把 partial 当成功——见
    `docs/collection-schedule.md` 龙虎榜窗口轮询一节。
    """

    details: tuple[LhbDetail, ...]
    partial_reports: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.partial_reports


@dataclass(frozen=True, slots=True)
class SectorFlow:
    """板块资金流 + 水位。

    资金流（`net_inflow` / `change_pct` / `amount`）与水位（`level.share` 等）是**两张表**
    两种口径，日期可能不同：
    - `flow_trade_date`：这一行资金流数值来自哪个交易日（`None` = 完全没有资金流行）；
    - `flow_missing`：该板块在 `flow_trade_date` 没有资金流行，金额类字段是 `None` 而不是 0
      （「没有数据」和「资金持平 0」必须能区分，见 `docs/api-reference.md` 板块资金流）；
    - `level["trade_date"]`：水位（成交额占比/crowd/rank_pct）的交易日。
    """

    sector_code: str
    sector_name: str
    net_inflow: AMOUNT | None
    level: dict = field(default_factory=dict)
    as_of: datetime | None = None
    ingested_at: datetime | None = None
    source: str = "eastmoney"
    kind: str = "industry"              # industry / concept
    change_pct: RATIO | None = None
    turnover_pct: RATIO | None = None
    amount: AMOUNT | None = None
    # 涨/跌家数：`None` = 这一行没有采集到（东财 clist 的 f104/f105 缺失，或历史
    # sector_daily 行没写这两列），不是「0 家上涨」。`level.limit_up_count` /
    # `level.limit_down_count` 恒为 None：上游 clist 只给涨/跌/平家数，没有板块涨停
    # 家数（item 139 复盘：旧实现把 f104/f105 同时冒充成涨跌家数与涨跌停家数）。
    up_count: int | None = None
    down_count: int | None = None
    flow_trade_date: date | None = None
    flow_missing: bool = False

    def to_payload(self) -> dict:
        return {
            "sector_code": self.sector_code,
            "sector_name": self.sector_name,
            "kind": self.kind,
            "net_inflow": _str(self.net_inflow),
            "change_pct": _str(self.change_pct),
            "turnover_pct": _str(self.turnover_pct),
            "amount": _str(self.amount),
            "up_count": self.up_count,
            "down_count": self.down_count,
            "flow_trade_date": self.flow_trade_date.isoformat() if self.flow_trade_date else None,
            "flow_missing": self.flow_missing,
            "level": self.level,
            "as_of": to_beijing_iso(self.as_of),
            "ingested_at": to_beijing_iso(self.ingested_at),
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
class SectorKlinePoint:
    """板块日 K（东财 `90.BKxxxx` kline/get）。

    `fflow/daykline` 只有资金流没有成交额；板块历史成交额只在 kline/get 的 f57
    （2026-12-07 实测 BK0475 可回溯 70 个交易日、单位元）。回补 `sector_daily`
    历史 share 需要它。
    """

    trade_date: date
    amount: AMOUNT
    close: PRICE
    change_pct: RATIO | None = None


@dataclass(frozen=True, slots=True)
class SectorFlowPoint:
    """板块资金流历史（fflow/daykline）。`source="db"` 表示来自 `sector_flow_daily`。"""

    trade_date: date
    main_net: AMOUNT
    main_pct: RATIO
    small_net: AMOUNT
    mid_net: AMOUNT
    big_net: AMOUNT
    super_net: AMOUNT
    close: PRICE
    change_pct: RATIO
    source: str = "eastmoney"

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
    url: str | None = None
    severity: Severity = Severity.P2

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "title": self.title,
            "content": self.content,
            "published_at": to_beijing_iso(self.published_at),
            "ingested_at": to_beijing_iso(self.ingested_at),
            "url": self.url,
            "severity": int(self.severity),
        }


@dataclass(frozen=True, slots=True)
class NewsItem:
    """资讯采集的**写入模型**（源站原始事实，`ingested_at` 由落库时点补）。

    与 `News`（读模型，带 `ingested_at`）分开：采集侧只关心源站给了什么，
    入库存哪一刻是仓储的事，避免用例里伪造 `ingested_at`。

    `topics` 统一存 `{"sectors": [...], "stocks": [...], "level": ...}`，
    与历史数据口径一致（`news.topics` 是 JSONB 对象）。

    `url` 是原文链接（源站给不出稳定地址时留 `None`，不拼假链接）；
    `severity` 是**平台**分级（0=P0 / 1=P1 / 2=P2），由 `CollectNews` 按关键词规则判定，
    与 `topics.level`（源站自己的重要度）不是一回事。
    """

    id: str
    source: str
    title: str
    content: str | None
    topics: dict
    published_at: datetime
    url: str | None = None
    severity: Severity = Severity.P2


@dataclass(frozen=True, slots=True)
class AuctionTick:
    """集合竞价撮合结果（09:25 定开盘价后的全市场快照一行）。

    `change_pct` 是比例（0.05 = +5%），与 `Quote` 口径一致；
    `match_ratio`（竞价额 / 昨日成交额）在查询时现算，这里留空（见 docs/collection-schedule.md）。
    """

    code: str
    auction_price: PRICE
    prev_close: PRICE | None = None
    change_pct: RATIO | None = None
    auction_volume: int | None = None
    auction_amount: AMOUNT | None = None
    limit_up: PRICE | None = None
    is_limit: bool | None = None
    match_ratio: RATIO | None = None
    # 名称只用于 ST 判定（主板 ST 与普通股同为 10%），不落 auction_daily，由采集用例随行携带
    name: str | None = None


@dataclass(frozen=True, slots=True)
class AuctionFetch:
    """一次竞价全市场翻页的结果 + 完整性元数据（与 `LhbBatch` 同一规矩）。

    `failed_pages`：重试后仍失败的页数（首页失败会直接抛 `DataUnavailable`，不计入）；
    `truncated`：上游 `total` 要求的页数超过翻页上限（`MAX_PAGES`），或中途出现
    「未满页但 total 说还有行」的静默少给。任一非零/为真 = 本批**不完整**：
    采集用例不得据此声明当天已采齐（`stored` 语义），必须落 partial 缺口让窗口内
    继续补采，见 `docs/collection-schedule.md` 竞价一节。
    """

    ticks: tuple[AuctionTick, ...]
    failed_pages: int = 0
    truncated: bool = False

    @property
    def complete(self) -> bool:
        return self.failed_pages == 0 and not self.truncated


@dataclass(frozen=True, slots=True)
class AuctionFrame:
    """集合竞价过程的一帧（09:15–09:25 某一时刻的虚拟匹配状态）。

    与 `AuctionTick`（09:25 定盘后的唯一快照）是两张表：本实体按
    `(code, trade_date, captured_at)` 逐帧落库，`captured_at` 是**本地抓取时刻**
    （截断到秒），`source_ts` 是源端时间戳——两者都要留，才能事后判断源是不是
    「活的」（源时间戳不前进 = 这 5 分钟它没更新）。

    **缺数据不当 0**：拿不到的字段一律 `None`（写库即 NULL）。`unmatched_volume` /
    `unmatched_side` 推不出就留空，不写 0；`change_pct` 是比例（+9.99% → 0.0999），
    与 `Quote` / `AuctionTick` 同口径。
    """

    code: str
    trade_date: date
    captured_at: datetime
    source_ts: datetime | None = None
    match_price: PRICE | None = None
    match_volume: int | None = None
    match_amount: AMOUNT | None = None
    unmatched_volume: int | None = None
    unmatched_side: str | None = None  # 'bid' | 'ask'
    bid1_price: PRICE | None = None
    bid1_volume: int | None = None
    ask1_price: PRICE | None = None
    ask1_volume: int | None = None
    prev_close: PRICE | None = None
    change_pct: RATIO | None = None
    source: str | None = None
    ingested_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MinuteBar:
    """分钟 K 线；`bar_time` 是 K 线结束时刻，`klt=5` 表示 5 分钟。"""

    bar_time: datetime
    open: PRICE
    high: PRICE
    low: PRICE
    close: PRICE
    volume: int
    amount: AMOUNT | None = None
    klt: int = 5
    source: str = "eastmoney"
    ingested_at: datetime | None = None

    def to_payload(self) -> dict:
        return {
            "bar_time": to_beijing_iso(self.bar_time),
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
            "volume": self.volume,
            "amount": None if self.amount is None else str(self.amount),
            "klt": self.klt,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class StockFlowRow:
    """个股资金流一行（比例已转 ratio）。"""

    code: str
    main_net: AMOUNT | None = None
    main_pct: RATIO | None = None
    super_net: AMOUNT | None = None
    super_pct: RATIO | None = None
    big_net: AMOUNT | None = None
    big_pct: RATIO | None = None
    small_net: AMOUNT | None = None
    small_pct: RATIO | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "main_net": None if self.main_net is None else str(self.main_net),
            "main_pct": None if self.main_pct is None else str(self.main_pct),
            "super_net": None if self.super_net is None else str(self.super_net),
            "big_net": None if self.big_net is None else str(self.big_net),
            "small_net": None if self.small_net is None else str(self.small_net),
        }


@dataclass(frozen=True, slots=True)
class ValuationRow:
    """一只个股在某个交易日的估值/量比/市值快照（东财 ulist，S2）。

    - `pe_ttm` / `pb` 是倍数，**亏损时可以为负**，缺值留 `None`（不填 0）；
    - `volume_ratio` 是量比，multiple（2.0 = 2 倍），不是百分数；
    - `total_cap` / `float_cap` 单位元（上游 `f20`/`f21` 已是元，不是亿元）；
    - `as_of` 是上游快照时点（`f124`），拿不到才回落采集时刻。
    """

    code: str
    pe_ttm: Decimal | None = None
    pb: Decimal | None = None
    volume_ratio: Decimal | None = None
    float_cap: Decimal | None = None
    total_cap: Decimal | None = None
    as_of: datetime | None = None

    def has_any_value(self) -> bool:
        """是否至少有一个估值字段——全空的「壳行」不写库、不计覆盖率。"""
        return any(
            value is not None
            for value in (
                self.pe_ttm,
                self.pb,
                self.volume_ratio,
                self.float_cap,
                self.total_cap,
            )
        )

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "pe_ttm": None if self.pe_ttm is None else str(self.pe_ttm),
            "pb": None if self.pb is None else str(self.pb),
            "volume_ratio": None if self.volume_ratio is None else str(self.volume_ratio),
            "float_cap": None if self.float_cap is None else str(self.float_cap),
            "total_cap": None if self.total_cap is None else str(self.total_cap),
        }


@dataclass(frozen=True, slots=True)
class ValuationBatch:
    """一次全市场 ulist 批量采集的结果。

    `failed_batches` / `failed_codes` 是**重试后仍失败**的批次与代码；上游正常
    不返回（退市/停牌）的行不在这里，它们在 `empty_codes`（壳行，未写库）。
    """

    rows: tuple[ValuationRow, ...] = ()
    requested: int = 0
    failed_batches: int = 0
    failed_codes: tuple[str, ...] = ()
    empty_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LiveScreenQuote:
    """盘中全市场选股扫描的一只个股快照（东财 ulist，S1）。

    - `price` / `prev_close` 单位元；`change_pct` 是 ratio（0.2 = +20%），不是百分数；
    - `volume` 单位**股**（上游 `f5` 是手，适配器已 ×100）；`amount` 单位元；
    - `volume_ratio` 是量比 multiple（2.0 = 2 倍），缺值留 `None`（缺 f10 不放行 C2）；
    - `as_of` 是上游 `f124` 快照时点，拿不到才回落采集时刻。
    """

    code: str
    name: str
    price: PRICE
    change_pct: RATIO | None = None
    prev_close: PRICE | None = None
    volume: int | None = None
    amount: AMOUNT | None = None
    volume_ratio: RATIO | None = None
    as_of: datetime | None = None
    #: 当日开盘/最高/最低（f17/f15/f16，元）；上游缺失或 <=0 留 None，不补 0。
    open: PRICE | None = None
    high: PRICE | None = None
    low: PRICE | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "price": str(self.price),
            "change_pct": None if self.change_pct is None else str(self.change_pct),
            "prev_close": None if self.prev_close is None else str(self.prev_close),
            "volume": self.volume,
            "amount": None if self.amount is None else str(self.amount),
            "volume_ratio": None if self.volume_ratio is None else str(self.volume_ratio),
            "as_of": None if self.as_of is None else self.as_of.isoformat(),
            "open": None if self.open is None else str(self.open),
            "high": None if self.high is None else str(self.high),
            "low": None if self.low is None else str(self.low),
        }


@dataclass(frozen=True, slots=True)
class LiveScreenQuoteBatch:
    """一次全市场盘中扫描快照的批量采集结果。

    `failed_batches` 是重试后仍失败的批次数；上游正常不返回（停牌/退市）的代码
    在 `empty_codes`。`as_of_stats` 是每个成功批次里最大的 `f124`，供调用方判断
    快照是否整体陈旧（`screen_live.stale_snapshot`）。
    """

    rows: tuple[LiveScreenQuote, ...] = ()
    requested: int = 0
    failed_batches: int = 0
    empty_codes: tuple[str, ...] = ()
    as_of_stats: tuple[datetime, ...] = ()


@dataclass(frozen=True, slots=True)
class FlowTick:
    """一只个股在某一拍的资金流四件事（盘中 `ulist` f62 / f6 / f3 / f2）。

    `f62` 是**当日累计**主力净额（不是瞬时增量），`f6` 是当日累计成交额，`f3` 是涨跌幅
    （ratio），`f2` 是现价。四个字段都可能单独缺失：缺就留 `None`，聚合时不计入
    （缺数据不当 0）。
    """

    main_net: AMOUNT | None = None
    amount: AMOUNT | None = None
    change_pct: RATIO | None = None
    price: PRICE | None = None


#: 两融余额按「元」口径的量级下限：单日全市场两融余额是万亿量级（≈2e12），
#: 而「亿元」口径只有万量级（≈2e4）。低于 10 亿元只可能是把亿元当元写了。
#: item 155：2026-11-19 的旧 importer 就是这么把 9 行亿元值写进来的。
MARGIN_YUAN_FLOOR = Decimal(1_000_000_000)


def margin_amounts_look_yuan(*amounts: Decimal | None) -> bool:
    """三列两融金额的数量级是否像契约口径「元」。

    只做量级判断，不猜单位：非空金额的绝对值都必须 >= `MARGIN_YUAN_FLOOR`。
    `None` 表示这一列没采到（如 11-09 全 NULL 行），不参与判断；三列全 `None` 也返回 True
    （「没有值」不是「单位错了」，别让修数脚本去动它）。
    """
    return all(value is None or abs(value) >= MARGIN_YUAN_FLOOR for value in amounts)


@dataclass(frozen=True, slots=True)
class MarginTradeRow:
    """两融交易余额（融资 / 融券 / 合计），单位元。"""

    trade_date: date
    margin_balance: AMOUNT | None = None
    margin_finance: AMOUNT | None = None
    margin_securities: AMOUNT | None = None

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "margin_balance": None if self.margin_balance is None else str(self.margin_balance),
            "margin_finance": None if self.margin_finance is None else str(self.margin_finance),
            "margin_securities": None if self.margin_securities is None else str(self.margin_securities),
        }


@dataclass(frozen=True, slots=True)
class SecurityMaster:
    """一只 A 股的证券主数据快照（`securities` 行的采集源）。

    东财 `clist` 一次翻页同时给出代码 / 名称 / 细分行业 / 上市日 / 流通市值 + 最新价，
    所以主数据与流通股本同源、同一次请求：

    - `listed_date` 取 `f26`（YYYYMMDD 整数）。拿不到就是 `None`——**不拿 kline 首日或
      「今天」顶替**；缺口的兜底顺序仍然只在 `infrastructure/listing.py` 里。
    - `float_shares = f21 ÷ f2`；缺价/缺市值（停牌、待上市）就是 `None`，不填 0。
    - `market` 由代码前缀派生（`shared.kernel.trading_rules.market_of`），
      `board` 是细分行业（`f100`），可能为空。
    """

    code: str
    name: str
    market: str
    board: str | None
    is_st: bool
    listed_date: date | None
    float_shares: int | None = None
    float_cap: AMOUNT | None = None
    price: PRICE | None = None
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class SecuritySyncResult:
    """一次证券主数据同步的结果（仓储只报数，fact/gap 由用例翻译）。

    - `inserted`：新入库的 `(code, listed_date)`；只有拿到**真实上市日**的新代码才入库
    - `listed_filled`：库内原本为 NULL、这次补上的 `(code, listed_date)`
    - `listed_conflicts`：库内非空且与上游不一致的 `(code, 库内值, 上游值)`——只报告，不覆盖
    - `skipped_no_date`：上游是新代码但没给上市日（多为待上市/申购中），本次不入库
    - `float_updated`：本轮写入流通股本的行数（已有行 UPDATE + 新 INSERT 行都算）；
      它是覆盖率分子，空库首次全量不能因为「全是 INSERT」算成 0
    - `changed_name / changed_market / changed_board / changed_st`：已有行的维度刷新计数
      （`name` 变化同时重算拼音）；只数真正变了的值，重跑同一份上游数据全是 0
    """

    upstream: int = 0
    inserted: tuple[tuple[str, date], ...] = ()
    float_updated: int = 0
    listed_filled: tuple[tuple[str, date], ...] = ()
    listed_conflicts: tuple[tuple[str, date, date], ...] = ()
    skipped_no_date: tuple[str, ...] = ()
    listed_null_before: int = 0  # 同步前 securities.listed_date 的空值行数（对比用）
    changed_name: int = 0
    changed_market: int = 0
    changed_board: int = 0
    changed_st: int = 0


@dataclass(frozen=True, slots=True)
class SecurityStatusSnapshot:
    """风险警示板（或退回全市场）的 ST 状态快照。

    `complete` 只在「上游 total 与返回条数一致」时为 True：只有完整列表才能把
    「库里已是 ST、本次没出现」的票置 false；列表被截断/上游失败时只置 true，
    不批量洗掉 ST（否则一次抖动会把全市场 ST 静默漏排）。`upstream_total` 是上游
    自报的 `tc`，缺失时是 None。
    """

    rows: tuple[SecurityMaster, ...] = ()
    complete: bool = False
    upstream_total: int | None = None


@dataclass(frozen=True, slots=True)
class SecurityStatusSyncResult:
    """盘前 ST 快照落库结果。

    - `updated`：`securities` 真正改动的行数（名称/ST 变化）
    - `st_set_true`：由非 ST 置为 ST 的数量
    - `st_cleared`：完整列表下由 ST 置回非 ST 的数量
    - `observations`：交给历史区间写入的观测（命中行 + 被清掉的行，用库内名称兜底）
    - `skipped_unknown`：库里没有或非 active 的代码
    """

    upstream: int = 0
    complete: bool = False
    updated: int = 0
    st_set_true: int = 0
    st_cleared: int = 0
    observations: tuple[StockStatusObservation, ...] = ()
    skipped_unknown: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StockStatusObservation:
    """某只票在某个观测日的名称 + ST 状态（历史区间的原料）。"""

    code: str
    name: str
    is_st: bool


@dataclass(frozen=True, slots=True)
class StockStatusHistoryResult:
    """一次 ST 历史区间落库的结果（仓储只报数，fact/gap 由用例翻译）。"""

    bootstrapped: int = 0  # 首次观测、从部署日起开区间
    opened: int = 0  # 状态/名称变化新开区间
    closed: int = 0  # 变化前关掉的旧开放区间
    updated: int = 0  # 同一观测日内的纠正（08:30 先观测、15:06 全量修正名称）
    unchanged: int = 0  # 状态与名称都没变（只刷新观测时刻，供健康检查）
    skipped_unknown: tuple[str, ...] = ()  # 库里没有或非 active 的代码


@dataclass(frozen=True, slots=True)
class MarketFlowTickBatch:
    """一拍全市场逐只快照 + 缺批统计。

    `stale_codes`：这些代码这一拍抓失败，沿用上一拍的值（缺口可见，不是静默少 100 只）；
    `failed_batches`：整批失败次数（一次 `ulist` 断连就是一批 = 100 只）。
    """

    ticks: Mapping[str, FlowTick] = field(default_factory=dict)
    requested: int = 0
    failed_batches: int = 0
    stale_codes: int = 0


@dataclass(frozen=True, slots=True)
class PoolFlowRow:
    kind: str
    board_code: str
    main_net: AMOUNT | None = None
    zt_main_net: AMOUNT | None = None
    share_pct: RATIO | None = None


@dataclass(frozen=True, slots=True)
class StockThemeRow:
    code: str
    name: str | None = None
    industry: str | None = None
    region: str | None = None
    themes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ThemeDailyRow:
    theme: str
    zt_count: int = 0
    max_board: int = 1
    board_sum: int = 0
    codes: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        return {
            "theme": self.theme,
            "zt_count": self.zt_count,
            "max_board": self.max_board,
            "board_sum": self.board_sum,
            "codes": list(self.codes),
        }


@dataclass(frozen=True, slots=True)
class SealRow:
    """封单快照一行（一个时点一只票）。"""

    code: str
    name: str | None = None
    price: PRICE | None = None
    seal_amount: AMOUNT | None = None
    float_cap: AMOUNT | None = None
    seal_ratio: RATIO | None = None
    break_count: int | None = None
    first_limit_time: datetime | None = None
    board_count: int | None = None
    ts: datetime | None = None
    late: bool = False
    source: str = "eastmoney"


@dataclass(frozen=True, slots=True)
class IntradayRow:
    trade_date: date
    captured_at: datetime
    zt_count: int | None = None
    zb_count: int | None = None
    dt_count: int | None = None
    zb_rate: RATIO | None = None
    max_board: int | None = None
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IndexMetaRow:
    code: str
    name: str
    secid: str | None = None
    kind: str | None = None


@dataclass(frozen=True, slots=True)
class LhbStockStatRow:
    code: str
    primary_trade_id: str | None = None
    inst_net_amt: AMOUNT | None = None
    seat_inst_net_amt: AMOUNT | None = None
    north_net_amt: AMOUNT | None = None
    active_net_amt: AMOUNT | None = None
    normal_net_amt: AMOUNT | None = None
    top_buy_seat: str | None = None
    concentration: RATIO | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "primary_trade_id": self.primary_trade_id,
            "inst_net_amt": None if self.inst_net_amt is None else str(self.inst_net_amt),
            "north_net_amt": None if self.north_net_amt is None else str(self.north_net_amt),
            "active_net_amt": None if self.active_net_amt is None else str(self.active_net_amt),
            "normal_net_amt": None if self.normal_net_amt is None else str(self.normal_net_amt),
            "top_buy_seat": self.top_buy_seat,
            "concentration": None if self.concentration is None else str(self.concentration),
        }


@dataclass(frozen=True, slots=True)
class LhbOrgRow:
    code: str
    explanation: str
    buy_amt: AMOUNT | None = None
    sell_amt: AMOUNT | None = None
    net_amt: AMOUNT | None = None
    ratio: RATIO | None = None
    buy_times: int | None = None
    sell_times: int | None = None
    is_primary: bool = True


@dataclass(frozen=True, slots=True)
class LhbMarketStatRow:
    trade_date: date
    lhb_count: int | None = None
    record_count: int | None = None
    net_amt: AMOUNT | None = None
    inst_net_amt: AMOUNT | None = None
    active_net_amt: AMOUNT | None = None
    capital_score: RATIO | None = None
    capital_state: str | None = None
    top_net: tuple[dict, ...] = ()
    metrics: dict = field(default_factory=dict)

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "lhb_count": self.lhb_count,
            "record_count": self.record_count,
            "net_amt": None if self.net_amt is None else str(self.net_amt),
            "inst_net_amt": None if self.inst_net_amt is None else str(self.inst_net_amt),
            "active_net_amt": None if self.active_net_amt is None else str(self.active_net_amt),
            "capital_score": None if self.capital_score is None else str(self.capital_score),
            "capital_state": self.capital_state,
            "top_net": list(self.top_net),
            "metrics": self.metrics,
        }


@dataclass(frozen=True, slots=True)
class LhbSeatStatsRow:
    seat_code: str
    as_of_date: date
    seat_name: str | None = None
    window_days: int = 90
    n_buy: int | None = None
    n_sell: int | None = None
    net_sum: AMOUNT | None = None
    # 买入/卖出总额只用于别名画像聚合，不落 `lhb_seat_stats` 表（表里没有这两列）。
    buy_sum: AMOUNT | None = None
    sell_sum: AMOUNT | None = None
    ret1_mean: RATIO | None = None
    ret3_mean: RATIO | None = None
    win1: RATIO | None = None
    lianban_hit: RATIO | None = None
    inst_cooccur: RATIO | None = None
    hhi: RATIO | None = None
    score: RATIO | None = None
    grade: str | None = None
    tags: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        return {
            "seat_code": self.seat_code,
            "as_of_date": self.as_of_date.isoformat(),
            "seat_name": self.seat_name,
            "n_buy": self.n_buy,
            "n_sell": self.n_sell,
            "net_sum": None if self.net_sum is None else str(self.net_sum),
            "ret1_mean": None if self.ret1_mean is None else str(self.ret1_mean),
            "ret3_mean": None if self.ret3_mean is None else str(self.ret3_mean),
            "win1": None if self.win1 is None else str(self.win1),
            "lianban_hit": None if self.lianban_hit is None else str(self.lianban_hit),
            "hhi": None if self.hhi is None else str(self.hhi),
            "score": None if self.score is None else str(self.score),
            "grade": self.grade,
            "tags": list(self.tags),
        }


@dataclass(frozen=True, slots=True)
class LhbSeatEvent:
    """席位在龙虎榜上的一次出现（按 `(trade_date, code, side)` 一行）。

    `ret1` / `ret3` 是该股后续 1/3 个交易日的收盘收益，`next_lianban` 是次日与
    T+2 是否连续收盘涨停；三者由 `seat_events_with_returns` 用日线补齐，缺数据留 None。
    """

    trade_date: date
    code: str
    seat_code: str
    seat_name: str
    side: str
    buy: AMOUNT | None = None
    sell: AMOUNT | None = None
    net: AMOUNT | None = None
    seat_type: str = "normal"
    ret1: RATIO | None = None
    ret3: RATIO | None = None
    next_lianban: bool | None = None


@dataclass(frozen=True, slots=True)
class LhbAliasProfileRow:
    """游资别名画像的刷新结果；只会更新已存在别名，不新建/删除别名。"""

    alias: str
    alias_type: str = "youzi"
    style: str | None = None
    seat_count: int = 0
    window_days: int = 90
    n_buy: int | None = None
    n_sell: int | None = None
    buy_sum: AMOUNT | None = None
    sell_sum: AMOUNT | None = None
    net_sum: AMOUNT | None = None
    avg_net: AMOUNT | None = None
    ret1_mean: RATIO | None = None
    ret3_mean: RATIO | None = None
    win1: RATIO | None = None
    lianban_hit: RATIO | None = None
    inst_cooccur: RATIO | None = None
    activity_rank: int | None = None
    score: RATIO | None = None
    grade: str | None = None
    tags: tuple[str, ...] = ()
    top_seats: tuple[dict, ...] = ()
    last_active: date | None = None
