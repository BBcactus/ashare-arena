"""时间语义工具（唯一事实来源：docs/time-semantics.md）。

铁律：
- 时间字段一律带时区：存储用 UTC，交易日/展示用 Asia/Shanghai。
- "昨日" 一律走交易日历（`app/shared/infra/calendar.py`），禁止 `datetime - timedelta(days=1)`。
- 数据强制双时间戳：`as_of`（事实时点，由数据源决定）与 `ingested_at`（入库时点），
  禁止拿 `now()` 冒充 `as_of`。
"""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

CN_TZ = ZoneInfo("Asia/Shanghai")

# ---- 交易日关键边界（与 docs/time-semantics.md §1 一致） -------------------
PRE_MARKET_END = time(9, 15)
OPEN_AUCTION_LOCK = time(9, 20)
OPEN_AUCTION_END = time(9, 25)
CONTINUOUS_AM_START = time(9, 30)
CONTINUOUS_AM_END = time(11, 30)
CONTINUOUS_PM_START = time(13, 0)
CLOSING_AUCTION_START = time(14, 57)
MARKET_CLOSE = time(15, 0)

ZT_POOL_READY = time(15, 5)       # 涨停池当日完整名单
KLINE_READY = time(15, 30)        # 日线当日定格（收盘集合竞价后留 30 分钟余量）
REFLECT_AT = time(15, 10)         # agent 复盘时刻
DRAGON_TIGER_READY = time(16, 0)  # 当日龙虎榜公布
RESEARCH_AT = time(20, 0)         # agent 研究时刻

PLAN_AT = time(8, 50)             # agent 盘前剧本


class MarketPhase(StrEnum):
    """A 股交易时段（用 Asia/Shanghai 的墙上时间判断）。"""

    PRE_MARKET = "pre_market"                 # 00:00–09:15
    CALL_AUCTION_OPEN = "call_auction_open"   # 09:15–09:20 可撤单
    CALL_AUCTION_LOCKED = "call_auction_locked"  # 09:20–09:25 不可撤单
    AUCTION_SETTLED = "auction_settled"       # 09:25–09:30 开盘价已定
    MORNING = "morning"                       # 09:30–11:30 连续竞价
    LUNCH_BREAK = "lunch_break"               # 11:30–13:00
    AFTERNOON = "afternoon"                   # 13:00–14:57 连续竞价
    CLOSING_AUCTION = "closing_auction"       # 14:57–15:00
    CLOSED = "closed"                         # 15:00 之后


def now_utc() -> datetime:
    """当前 UTC 时间（带时区）。"""
    return datetime.now(tz=UTC)


def now_cn() -> datetime:
    """当前上海时间（带时区）。"""
    return datetime.now(tz=CN_TZ)


def to_cn(dt: datetime) -> datetime:
    """转成 Asia/Shanghai 带时区时间；naive 时间按上海本地时间处理。

    naive 输入被视为"上海墙上时间"，这是项目内唯一允许的 naive 约定；
    跨进程/落库前必须转 UTC。
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)


def to_utc(dt: datetime) -> datetime:
    """转成 UTC 带时区时间。"""
    return to_cn(dt).astimezone(UTC)


def to_beijing_iso(dt: datetime | None) -> str | None:
    """面向用户的**时刻**字段统一序列化成北京时间 ISO 串（`+08:00` 偏移）。

    为什么在出口做而不是落库做（见 `docs/api-reference.md`「时间字段」）：
    - 库里 `timestamptz` 保持 UTC 是存储事实，改存储时区会污染历史数据与对账口径；
    - 前端（Web / CLI / MCP 客户端）拿到的是展示值，直接按字符串切片（`slice(11, 16)`）
      取时分，UTC 串会整体错 8 小时；
    - 每个页面各自猜时区必然漂移，所以在唯一出口统一转一次。

    日期字段（`trade_date`）不走这里——`date.isoformat()` 没有时区概念。
    """
    if dt is None:
        return None
    return to_cn(dt).isoformat()


def trade_date_of(dt: datetime) -> date:
    """取该时刻对应的交易日（自然日，是否交易日由日历判断）。"""
    return to_cn(dt).date()


def combine_cn(d: date, t: time) -> datetime:
    """把上海本地日期 + 时刻组合成带时区 datetime。"""
    return datetime.combine(d, t, tzinfo=CN_TZ)


def is_locked(trade_date: date, *, now: datetime | None = None, ready_at: time = ZT_POOL_READY) -> bool:
    """这个交易日的数据是否已经定格（`ready_at` 之后不再变，可以放心读库）。

    放在 shared kernel 里而不是库读适配器里：application 层要用它决定 `is_final`，
    而 application 不该 import infrastructure（DDD 依赖单向）。
    """
    current = now or now_cn()
    if trade_date < current.date():
        return True
    if trade_date > current.date():
        return False
    return current.timetz().replace(tzinfo=None) >= ready_at


def market_phase(dt: datetime | None = None) -> MarketPhase:
    """判断墙钟时刻处于哪个交易时段（不考虑是否交易日/节假日）。"""
    t = to_cn(dt or now_cn()).time()
    if t < PRE_MARKET_END:
        return MarketPhase.PRE_MARKET
    if t < OPEN_AUCTION_LOCK:
        return MarketPhase.CALL_AUCTION_OPEN
    if t < OPEN_AUCTION_END:
        return MarketPhase.CALL_AUCTION_LOCKED
    if t < CONTINUOUS_AM_START:
        return MarketPhase.AUCTION_SETTLED
    if t < CONTINUOUS_AM_END:
        return MarketPhase.MORNING
    if t < CONTINUOUS_PM_START:
        return MarketPhase.LUNCH_BREAK
    if t < CLOSING_AUCTION_START:
        return MarketPhase.AFTERNOON
    if t < MARKET_CLOSE:
        return MarketPhase.CLOSING_AUCTION
    return MarketPhase.CLOSED


def is_continuous_trading(dt: datetime | None = None) -> bool:
    """是否处于连续竞价时段（09:30–11:30 / 13:00–14:57）。"""
    return market_phase(dt) in (MarketPhase.MORNING, MarketPhase.AFTERNOON)


def is_open_auction(dt: datetime | None = None) -> bool:
    """是否处于开盘集合竞价（09:15–09:25）。"""
    return market_phase(dt) in (
        MarketPhase.CALL_AUCTION_OPEN,
        MarketPhase.CALL_AUCTION_LOCKED,
    )


def is_opening_auction_window(dt: datetime | None = None) -> bool:
    """开盘集合竞价全窗口（09:15–09:30，含 09:25 后的定价冻结段）。

    与 `is_open_auction` 的区别：后者只覆盖可撤单/不可撤单两个撮合前阶段
    （09:15–09:25），`AUCTION_SETTLED`（09:25–09:30）不算。但行情身份校验关心
    的是「开盘价已经定了、连续竞价还没开始」这段：09:26 正是 600459 串号事故
    的发生时刻，所以加固窗口必须把定价冻结段一起包进来。
    """
    return market_phase(dt) in (
        MarketPhase.CALL_AUCTION_OPEN,
        MarketPhase.CALL_AUCTION_LOCKED,
        MarketPhase.AUCTION_SETTLED,
    )


def parse_hhmmss(raw: str | int) -> time:
    """解析东财 `093000` / `92500` 形式的 HHMMSS 时刻。"""
    text = str(raw).strip().zfill(6)
    if not text.isdigit() or len(text) != 6:
        raise ValueError(f"非法 HHMMSS: {raw!r}")
    hour, minute, second = int(text[0:2]), int(text[2:4]), int(text[4:6])
    return time(hour, minute, second)


def snapshot_as_of(
    target: date,
    ready_at: time,
    *,
    now: datetime | None = None,
) -> datetime:
    """按「采集对齐」计算快照类数据的 as_of。

    - 历史交易日：数据在 `ready_at` 才完整 → as_of = 当日 ready_at。
    - 当日：未到 ready_at 时是「截至当前」（可能不完整），as_of = now；
      到了 ready_at 之后 as_of = 当日 ready_at。
    - 未来交易日：无数据，抛 ValueError（上层转成 gap）。
    """
    current = to_cn(now or now_cn())
    today = current.date()
    if target > today:
        raise ValueError(f"未来交易日无数据: {target}")
    if target < today:
        return combine_cn(target, ready_at)
    ready_dt = combine_cn(target, ready_at)
    return min(ready_dt, current)


def trading_day_offset(days: int, start: date | None = None) -> date:
    """自然日偏移的显式命名——**仅用于采集/调度窗口**，不得当作"昨日"。

    业务语义的"昨日"请用 `TradingCalendar.prev_trading_day()`。
    """
    return (start or now_cn().date()) + timedelta(days=days)
