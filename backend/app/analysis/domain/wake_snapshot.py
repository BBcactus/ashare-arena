"""唤醒行情快照（item 269-A）：agent 醒来时零工具调用就能看到的最小行情面。

**为什么单独一个领域对象**：agent 判断「现在该不该动手」只需要五个事实——指数点位、
三池家数、持仓浮盈亏、自选异动、关注板块。这些事实分散在 marketdata / trading /
agent 三张库表里，直接塞进 prompt 会让 prompt.py 变成第二个数据层。

**库读 + 交易时段指数叠加实时**（owner 2026-11-27 e2053；2026-11-30 修指数段）：
五组事实默认全部来自**已落库的采集结果**（`index_kline` / `market_intraday` /
`oms_position` / `market.watch_hit` / `sector_flow_daily`）。唯一例外是指数：交易时段
日线永远落后一个交易日，若只读库，prompt 会把上周五的收盘写成「本轮行情」——所以
指数段在会话进行中叠一层实时报价（复用 `ListIndexes` 的批量 + 10s 缓存，不是每个
指数打一次上游）；拿不到就回落收盘并**显式标注**「实时不可用，回落到 X 收盘」。

多 agent 接入时，每唤醒一次各打一次实时接口会按 agent 数量放大上游压力，所以叠加
只走共享缓存，且休市/收盘后一次上游都不打（`_needs_live` 判定）。

**缺数据不当 0**（backend/CLAUDE.md §3 铁律）：某一组取不到就进 `gaps`、该组留
`None`，prompt 渲染成「缺失/陈旧于 HH:MM」，绝不拿旧值冒充最新。

**陈旧是显式的**：库里最新一根日线 / 最新一拍三池如果不是今天（或不是当前
分钟窗口），该组 `stale=True`——盘中的指数日线本来就是昨天收盘价，靠这个标记让
agent 知道「这不是实时点位」，而不是让 prompt 里出现一个看起来像现价的数字。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from app.marketdata.domain.trading_days import is_trading_day, previous_trading_day
from app.shared.kernel.time import to_cn, trade_date_of

#: 三池家数超过这个秒数就算陈旧（intraday-snapshot 每 3 分钟一拍，留两拍余量）
POOL_STALE_AFTER_SECONDS = 600
#: 持仓估值超过这个秒数就算陈旧（pulse 每 5 分钟按行情刷一次 `last_price`）
POSITION_STALE_AFTER_SECONDS = 900


@dataclass(frozen=True, slots=True)
class IndexQuote:
    """一个指数的最新点位：默认是 `index_kline` 最新一根日线，交易时段可被实时报价覆盖。

    `source` 区分口径——`db` 是**收盘价**（`as_of` 为交易日），`live` 是**盘中报价**
    （`observed_at` 为报价时间戳）。两者渲染出来必须一眼可辨：调用方不能拿一根
    上一交易日的收盘价冒充此刻的盘中点位（owner 2026-11-30 报的那个 bug）。
    """

    key: str
    name: str
    price: Decimal | None
    change_pct: Decimal | None
    as_of: date | None
    stale: bool
    #: `db` = 日线收盘；`live` = 交易时段实时报价（东财 ulist.np，10s 缓存）。
    source: str = "db"
    #: 实时报价自带的时间戳（只有 `source="live"` 时有值）；日线的时点看 `as_of`。
    observed_at: datetime | None = None
    #: 交易时段本该有实时价却没拿到时的原因（回落日线的证据，prompt 会写明回落）。
    fallback_reason: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "price": _number(self.price),
            "change_pct": _number(self.change_pct),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "stale": self.stale,
            "source": self.source,
            "observed_at": to_cn(self.observed_at).isoformat() if self.observed_at else None,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True, slots=True)
class PoolCounts:
    """三池家数（`market_intraday` 最新一行，盘中每 3 分钟一拍）。"""

    trade_date: date
    captured_at: datetime
    limit_up_count: int | None
    broken_board_count: int | None
    limit_down_count: int | None
    broken_board_rate: Decimal | None
    max_board: int | None
    stale: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            # 一律转北京时间再序列化：prompt 只取 `HH:MM`，UTC 会差 8 小时
            "as_of": to_cn(self.captured_at).isoformat(),
            "limit_up_count": self.limit_up_count,
            "broken_board_count": self.broken_board_count,
            "limit_down_count": self.limit_down_count,
            "broken_board_rate": _number(self.broken_board_rate),
            "max_board": self.max_board,
            "stale": self.stale,
        }


@dataclass(frozen=True, slots=True)
class PositionSummary:
    """持仓汇总：市值 / 浮盈亏 / 净值占比。

    `weight` 是「持仓市值 / 账户权益」，权益 = 可用现金 + 冻结现金 + 持仓市值
    （`docs/account-ledger.md` §五：`equity = cash + Σ(qty × last_price)`）。
    """

    count: int
    market_value: Decimal
    unrealized_pnl: Decimal
    weight: Decimal | None
    as_of: datetime | None
    stale: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "market_value": _number(self.market_value),
            "unrealized_pnl": _number(self.unrealized_pnl),
            "weight": _number(self.weight),
            "as_of": to_cn(self.as_of).isoformat() if self.as_of else None,
            "stale": self.stale,
        }


@dataclass(frozen=True, slots=True)
class WatchHit:
    """自选异动命中（`market.watch_hit` 事件，当天最近几条）。"""

    code: str
    name: str
    subject_kind: str
    trigger: str
    change_pct: Decimal | None
    as_of: datetime | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "subject_kind": self.subject_kind,
            "trigger": self.trigger,
            "change_pct": _number(self.change_pct),
            "as_of": to_cn(self.as_of).isoformat() if self.as_of else None,
        }


@dataclass(frozen=True, slots=True)
class SectorMove:
    """关注板块（持仓 ∪ 自选个股所属行业板块）的最新涨跌。"""

    board_code: str
    board_name: str
    change_pct: Decimal | None
    as_of: date | None
    stale: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "board_code": self.board_code,
            "board_name": self.board_name,
            "change_pct": _number(self.change_pct),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "stale": self.stale,
        }


@dataclass(frozen=True, slots=True)
class WakeSnapshot:
    """一次唤醒的快照：五组事实 + 缺口清单，全部可 JSON 化后随认领回执下发。

    `gaps` 里的每一条都必须是「哪一组、为什么」的人话（如
    `pools:market_intraday 无当日数据`）——prompt 会原样渲染给 agent，
    让它知道「不是我该看到的数没有，是这份数据没采到」。
    """

    as_of: datetime
    trade_date: date | None = None
    indexes: tuple[IndexQuote, ...] = ()
    pools: PoolCounts | None = None
    positions: PositionSummary | None = None
    watch_hits: tuple[WatchHit, ...] = ()
    sectors: tuple[SectorMove, ...] = ()
    gaps: tuple[str, ...] = field(default_factory=tuple)

    @property
    def empty(self) -> bool:
        """五组全空 = 没有可展示的事实（调用方据此干脆不发这一段）。"""
        return not (
            self.indexes or self.pools or self.positions or self.watch_hits or self.sectors
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "as_of": to_cn(self.as_of).isoformat(),
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "indexes": [item.to_payload() for item in self.indexes],
            "pools": self.pools.to_payload() if self.pools is not None else None,
            "positions": (
                self.positions.to_payload() if self.positions is not None else None
            ),
            "watch_hits": [item.to_payload() for item in self.watch_hits],
            "sectors": [item.to_payload() for item in self.sectors],
            "gaps": list(self.gaps),
        }


class WakeSnapshotPort(Protocol):
    """读唤醒快照的 port：实现见 `analysis/infrastructure/wake_snapshot_repository.py`。

    实现必须**只读库**，并且逐组独立降级——某一组查询失败不能把其它组一起带走
    （失败的那组进 `gaps`，其余照常返回）。
    """

    async def load(self, *, agent_id: UUID, now: datetime) -> WakeSnapshot:
        """返回这一刻的快照；一组都取不到时返回 `empty=True` 的快照。"""
        ...


def _number(value: Decimal | None) -> float | None:
    """Decimal → float（wire 用）；`None` 保持 `None`，不折成 0。"""
    return None if value is None else float(value)


def expected_trade_date(now: datetime) -> date:
    """`now` 当天或之前最近的交易日（周末/节假日取上一个交易日）。

    陈旧判定要用它而不是 `now.date()`：周六看周五的收盘数据是**最新**，不是「陈旧」。
    """
    today = trade_date_of(now)
    if is_trading_day(today):
        return today
    return previous_trading_day(today + timedelta(days=1))
