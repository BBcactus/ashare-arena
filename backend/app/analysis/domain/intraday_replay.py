"""盘中确定性回放与同口径日内回测的纯领域引擎（item 636）。

设计要点（判断理由，详见 `docs/intraday-replay-backtest.md`）：

1. **确定性**：引擎不读时钟、不随机、不联网；所有时间由数据帧的 `ts` 驱动，
   相同输入（帧序列 + 请求）重复运行结果逐字节一致（`data_fingerprint` 用于追溯输入）。
2. **事件时间与决策时间分离**：决策发生在 `decision_time`，只能看见
   `ts <= decision_time - decision_lag_seconds` 的帧；撮合发生在决策之后的
   下一个事件时点，只能用当时仍新鲜的盘口（`book_gap`：>10s 不撮）。
   未来帧的变异不可能影响过去决策（测试 `test_no_lookahead_*` 验证）。
3. **与模拟盘同口径**：下单闸门镜像 `trading/application/orders.py`（时段、数量、
   涨跌停/价格笼子、现金/持仓、account_rules、mandate 四档），撮合直接复用
   `trading.domain.matching.plan_order_fills` + `QueueState`（五档吃单/滑点/贴板排队），
   费用复用 `calc_fee`/`fee_delta`，账务逐笔镜像 `trading/application/matching.settle_fills`
   （含买单冻结望远镜法）。差异点全部列在文档「与模拟盘口径差异」一节。
4. **缺数据写 gap 不当 0**：没有帧 = `quote.missing`；没有盘口 = `match:book.missing`；
   没有昨收 = `quote.no_prev_close`；无法估值 = `unpriced`（权益记空而非 0）。
5. **样本/覆盖不足不给结论**：`summary.conclusion_allowed` 同时要求非合成、
   平仓样本 ≥ 30 笔、缺失占比 ≤ 50%、交易日 ≥ 2；分组样本 < 10 笔打 `insufficient_sample`。
6. **可评估对象统一接口**：`ReplayStrategy.on_time(ctx, day) -> Sequence[OrderIntent]`；
   声明式/打法模板由 `DeclarativeStrategy` 表达，选股回测由 application 层求值候选后
   复用同一 `DeclarativeStrategy`；不 import `strategy` 域模型，打法模板由 application
   层从 `playbook` 表读出当前 active 最新 version 的 `template` 后映射字段（历史/版本化
   回放接入 `playbook_version` 留作后续）。
"""
from __future__ import annotations

import hashlib
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import combine_cn, parse_hhmmss, to_cn, trade_date_of
from app.shared.kernel.trading_rules import (
    Side,
    board_of,
    calc_fee,
    limit_prices,
    lot_rule,
    normalize_code,
    validate_buy_qty,
    validate_sell_qty,
)
from app.trading.domain.account_rules import (
    AccountRules,
    build_account_rules,
    check_account_rules,
)
from app.trading.domain.mandate import check_mandate, equity_snapshot
from app.trading.domain.matching import (
    QueueState,
    book_gap,
    fee_delta,
    plan_order_fills,
)
from app.trading.domain.models import (
    BookView,
    OrderStatus,
    Position,
    QuoteView,
    buy_frozen_remaining,
    money,
)
from app.trading.domain.price_band import check_price
from app.trading.domain.session import order_window

ENGINE_VERSION = "intraday-replay/1"
SCHEMA_VERSION = 1

MAX_REPLAY_DAYS = 20
MAX_REPLAY_CODES = 200
MAX_REPLAY_SIGNALS = 200
MAX_ORDERS_HARD_LIMIT = 2000
MAX_RECORDED_REJECTIONS = 500
MAX_GAP_EVENTS = 200
MAX_INTENTS_PER_DECISION = 50
MIN_CONCLUSION_TRADES = 30
MIN_BREAKDOWN_TRADES = 10
MAX_MISSING_FOR_CONCLUSION = 0.5
COVERAGE_WARN_RATIO = 0.2
MIN_CONSECUTIVE_DAYS_FOR_CONCLUSION = 2
#: 决策上下文 `recent` 每代码保留的可见帧上限（默认 120 帧 ≈ 360s 窗口，设计 §10）。
RECENT_WINDOW_FRAMES = 120

ZERO = Decimal(0)
REPLAY_CODE_PREFIX = "replay."


# ---------------------------------------------------------------------------
# 输入模型（帧 / 日 / 证券）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReplayInstrument:
    """证券主数据（来自 `securities` 表或 fixture）；`is_st` 仅用于展示，涨跌停按板块。"""

    code: str
    name: str = ""
    is_st: bool = False
    listed_date: date | None = None
    listing_trade_index: int | None = None


@dataclass(frozen=True, slots=True)
class ReplayFrame:
    """一帧行情：`ts` 是事件时间（as_of），`ingested_at` 是落库时间。

    `price=None` 表示该帧只有盘口/无有效成交价；整帧只有 `ts` 没有 `price` 也没有
    `book` 的帧会被引擎忽略（不当作 0）。
    """

    code: str
    ts: datetime
    price: Decimal | None = None
    volume: int | None = None
    change_pct: float | None = None
    book: BookView | None = None
    source: str = ""
    ingested_at: datetime | None = None
    trade_date: date | None = None


@dataclass(frozen=True, slots=True)
class ReplayDay:
    """一个交易日回放切片。"""

    trade_date: date
    prev_closes: Mapping[str, Decimal]
    frames: tuple[ReplayFrame, ...] = ()
    instruments: Mapping[str, ReplayInstrument] = field(default_factory=dict)
    regime: str | None = None


# ---------------------------------------------------------------------------
# 执行参数 / 策略接口
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutionParams:
    """声明式执行参数（百分比与小时刻；与打法模板 `template` 字段一一映射）。"""

    sizing_pct: float = 20.0  # 单笔预算占权益百分比 (0, 100]
    stop_loss_pct: float = 5.0  # 止损幅度百分比（正数；5 = 亏 5% 走）
    take_profit_pct: float | None = None  # 止盈幅度百分比（可选）
    entry_start: time = time(9, 30)
    entry_end: time = time(14, 30)
    exit_time: time = time(14, 55)
    trigger: str = "none"  # none | pullback | breakout
    trigger_pct: float = 0.0  # 触发幅度百分比（相对当日首个可见价）
    price_offset_bps: float = 0.0  # 0..500：买单限价上浮 / 卖单限价下调（bps）
    max_positions: int = 2
    auto_rules: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "sizing_pct": self.sizing_pct,
            "stop_loss_pct": self.stop_loss_pct,
            "take_profit_pct": self.take_profit_pct,
            "entry_start": self.entry_start.strftime("%H:%M:%S"),
            "entry_end": self.entry_end.strftime("%H:%M:%S"),
            "exit_time": self.exit_time.strftime("%H:%M:%S"),
            "trigger": self.trigger,
            "trigger_pct": self.trigger_pct,
            "price_offset_bps": self.price_offset_bps,
            "max_positions": self.max_positions,
            "auto_rules": self.auto_rules,
        }


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """策略在一次决策时点产生的下单意图；`price`/`qty` 可留空由引擎按规则推导。"""

    code: str
    side: Side
    qty: int | None = None
    sizing_pct: float | None = None  # 百分比；缺省用 ExecutionParams.sizing_pct
    price: Decimal | None = None
    price_offset_bps: float | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DecisionContext:
    """决策可见世界的只读快照（绝不含 `decision_time` 之后的任何帧）。"""

    now: datetime  # decision_time（决策时点）
    trade_date: date
    day_index: int
    day_regime: str | None
    latest: Mapping[str, ReplayFrame]  # 每只股票当前最新的可见帧（报价+盘口合并）
    quotes: Mapping[str, QuoteView]
    positions: Mapping[str, Position]
    open_buy_codes: frozenset[str]
    open_sell_codes: frozenset[str]
    cash: Decimal
    available_cash: Decimal
    equity: Decimal | None  # 有持仓无法估值时为 None（不伪造 0）
    orders_today: int
    first_prices: Mapping[str, Decimal]
    sold_today: frozenset[str] = frozenset()
    #: 每只代码最近 `RECENT_WINDOW_FRAMES` 帧可见帧（按 ts 升序，只含决策时点前可见的帧）。
    recent: Mapping[str, tuple[ReplayFrame, ...]] = field(default_factory=dict)


class ReplayStrategy(Protocol):
    kind: str
    name: str
    synthetic: bool

    def decision_times(self, day: ReplayDay) -> Sequence[datetime]: ...

    def on_time(self, ctx: DecisionContext, day: ReplayDay) -> Sequence[OrderIntent]: ...


@dataclass(frozen=True, slots=True)
class ExplicitSignal:
    """合成场景里的显式事件信号（只用于 fixture / 测试，不代表策略长期绩效）。"""

    code: str
    side: Side
    at: time
    date: date | None = None
    qty: int | None = None
    sizing_pct: float | None = None
    limit_price: Decimal | None = None
    price_offset_bps: float | None = None
    reason: str = "signal"


@dataclass(frozen=True, slots=True)
class DeclarativeStrategy:
    """声明式/打法模板/选股候选共用策略实现。

    - `signals` 非空：纯事件驱动（只在该时刻产生信号意图，自动止损止盈不生效）。
    - 否则：按 `params` 自动规则（入场触发 / 止损 / 止盈 / 时间退出）。
    - `candidates_by_day` 为空时，每天都扫描 `universe_codes`。
    """

    name: str
    params: ExecutionParams = field(default_factory=ExecutionParams)
    universe_codes: tuple[str, ...] = ()
    candidates_by_day: Mapping[date, tuple[str, ...]] = field(default_factory=dict)
    signals: tuple[ExplicitSignal, ...] = ()
    kind: str = "declarative"
    synthetic: bool = False
    playbook_key: str | None = None
    unsupported_template_keys: tuple[str, ...] = ()

    def decision_times(self, day: ReplayDay) -> Sequence[datetime]:
        out: list[datetime] = []
        for sig in self.signals:
            if sig.date is not None and sig.date != day.trade_date:
                continue
            out.append(combine_cn(day.trade_date, sig.at))
        return out

    def on_time(self, ctx: DecisionContext, day: ReplayDay) -> Sequence[OrderIntent]:
        if self.signals:
            return self._signal_intents(ctx)
        return self._auto_intents(ctx)

    def _signal_intents(self, ctx: DecisionContext) -> list[OrderIntent]:
        now_t = to_cn(ctx.now).timetz().replace(tzinfo=None)
        intents: list[OrderIntent] = []
        for sig in self.signals:
            if sig.date is not None and sig.date != ctx.trade_date:
                continue
            if sig.at != now_t:
                continue
            intents.append(
                OrderIntent(
                    code=sig.code,
                    side=sig.side,
                    qty=sig.qty,
                    sizing_pct=sig.sizing_pct,
                    price=sig.limit_price,
                    price_offset_bps=sig.price_offset_bps,
                    reason=sig.reason,
                )
            )
        return intents

    def _auto_intents(self, ctx: DecisionContext) -> list[OrderIntent]:
        p = self.params
        now_t = to_cn(ctx.now).time()
        intents: list[OrderIntent] = []

        # ---- 入场 ----
        if p.entry_start <= now_t <= p.entry_end:
            candidates = self.candidates_by_day.get(ctx.trade_date, self.universe_codes)
            held = {c for c, pos in ctx.positions.items() if pos.qty_total > 0}
            # 当日已卖出的票不追买：避免止损/止盈成交后同一决策时点立刻回补
            taken = set(held) | set(ctx.open_buy_codes) | set(ctx.sold_today)
            slots = p.max_positions - len(taken)
            if slots > 0:
                for code in candidates:
                    if slots <= 0:
                        break
                    if code in taken:
                        continue
                    frame = ctx.latest.get(code)
                    if frame is None or frame.price is None or frame.price <= 0:
                        continue
                    ref = ctx.first_prices.get(code, frame.price)
                    if not _triggered(p.trigger, p.trigger_pct, ref, frame.price):
                        continue
                    intents.append(
                        OrderIntent(
                            code=code,
                            side=Side.BUY,
                            sizing_pct=p.sizing_pct,
                            price_offset_bps=p.price_offset_bps,
                            reason=f"entry:{p.trigger}",
                        )
                    )
                    taken.add(code)
                    slots -= 1

        # ---- 退出 ----
        for code, pos in ctx.positions.items():
            if pos.qty_total <= 0 or pos.sellable_qty <= 0:
                continue
            if code in ctx.open_sell_codes:
                continue
            frame = ctx.latest.get(code)
            if frame is None or frame.price is None or frame.price <= 0:
                continue
            reason = _exit_reason(p, pos, frame.price, now_t)
            if reason is None:
                continue
            intents.append(
                OrderIntent(
                    code=code,
                    side=Side.SELL,
                    qty=pos.sellable_qty,
                    price_offset_bps=p.price_offset_bps,
                    reason=reason,
                )
            )
        return intents


def _triggered(trigger: str, trigger_pct: float, ref: Decimal, price: Decimal) -> bool:
    if trigger == "none":
        return True
    if ref <= 0:
        return False
    change = (price - ref) / ref
    threshold = Decimal(str(trigger_pct / 100.0))
    if trigger == "pullback":
        return change <= -threshold
    if trigger == "breakout":
        return change >= threshold
    return False


def _exit_reason(p: ExecutionParams, pos: Position, price: Decimal, now_t: time) -> str | None:
    if pos.cost_price > 0:
        if p.stop_loss_pct > 0:
            stop = pos.cost_price * (Decimal(1) - Decimal(str(p.stop_loss_pct / 100.0)))
            if price <= stop:
                return "stop_loss"
        if p.take_profit_pct is not None and p.take_profit_pct > 0:
            take = pos.cost_price * (Decimal(1) + Decimal(str(p.take_profit_pct / 100.0)))
            if price >= take:
                return "take_profit"
    if p.exit_time is not None and now_t >= p.exit_time:
        return "time_exit"
    return None


# ---------------------------------------------------------------------------
# 配置与请求解析
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    initial_capital: Decimal = Decimal(1000000)
    max_book_age_seconds: float = 10.0
    max_quote_age_seconds: float = 60.0
    decision_lag_seconds: float = 0.0
    let_ratio: float = 0.0
    queue_enabled: bool = True
    max_orders: int = 200
    account_rules: AccountRules = field(default_factory=AccountRules.default)
    market_regimes: Mapping[date, str] = field(default_factory=dict)
    #: 应用层注入的候选标的（None = 未指定，由数据推导；空元组 = 显式无标的）。
    universe: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class StrategySpec:
    kind: str  # screen | playbook | declarative | rule
    name: str
    params: ExecutionParams = field(default_factory=ExecutionParams)
    screen_payload: Mapping[str, Any] | None = None
    playbook_key: str | None = None
    playbook_template: Mapping[str, Any] | None = None
    signals: tuple[ExplicitSignal, ...] = ()
    synthetic: bool = False
    unsupported_template_keys: tuple[str, ...] = ()
    #: `strategy.kind="rule"` 的声明式规则 spec（由 strategy 域注入的工厂构造策略）。
    rule_spec: Mapping[str, Any] | None = None
    spec_hash: str | None = None


@dataclass(frozen=True, slots=True)
class IntradayReplayRequest:
    start_date: date
    end_date: date
    codes: tuple[str, ...]
    strategy: StrategySpec
    config: ReplayConfig
    snapshot_id: str | None = None


def _req_error(message: str, **detail: Any) -> InvalidArgument:
    return InvalidArgument(message, code="replay.invalid_request", detail=detail or None)


def _as_mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _req_error(f"{field_name} 必须是对象", field=field_name)
    return value


def _as_date(value: Any, field_name: str) -> date:
    if isinstance(value, datetime):
        return to_cn(value).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            raise _req_error(f"{field_name} 必须是 YYYY-MM-DD", field=field_name) from exc
    raise _req_error(f"{field_name} 必须是 YYYY-MM-DD", field=field_name)


def _as_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise _req_error(f"{field_name} 必须是数字", field=field_name)
    try:
        out = Decimal(str(value))
    except Exception as exc:
        raise _req_error(f"{field_name} 必须是数字", field=field_name) from exc
    if not out.is_finite():
        raise _req_error(f"{field_name} 必须是有限数字", field=field_name)
    return out


def _as_float(value: Any, field_name: str) -> float:
    return float(_as_decimal(value, field_name))


def _as_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise _req_error(f"{field_name} 必须是整数", field=field_name)
    try:
        if isinstance(value, str) and (not value.strip() or not value.strip().lstrip("-").isdigit()):
            raise ValueError
        out = int(value)
    except Exception as exc:
        raise _req_error(f"{field_name} 必须是整数", field=field_name) from exc
    if isinstance(value, float) and value != out:
        raise _req_error(f"{field_name} 必须是整数", field=field_name)
    return out


def _as_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise _req_error(f"{field_name} 必须是布尔值", field=field_name)


def _as_time(value: Any, field_name: str) -> time:
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        raw = value.strip()
        parts = raw.split(":")
        if len(parts) in (2, 3):
            try:
                nums = [int(p) for p in parts]
                hour, minute = nums[0], nums[1]
                second = nums[2] if len(nums) == 3 else 0
                return time(hour, minute, second)
            except ValueError as exc:
                raise _req_error(f"{field_name} 必须是 HH:MM 或 HH:MM:SS", field=field_name) from exc
        try:
            return parse_hhmmss(raw)
        except Exception as exc:
            raise _req_error(f"{field_name} 必须是 HH:MM 或 HH:MM:SS", field=field_name) from exc
    raise _req_error(f"{field_name} 必须是 HH:MM 或 HH:MM:SS", field=field_name)


def _parse_codes(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise _req_error(f"{field_name} 必须是证券代码数组", field=field_name)
    if len(value) > MAX_REPLAY_CODES:
        raise _req_error(f"{field_name} 最多 {MAX_REPLAY_CODES} 只", field=field_name, limit=MAX_REPLAY_CODES)
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise _req_error(f"{field_name} 的每一项必须是字符串", field=field_name)
        try:
            code = normalize_code(item)
        except InvalidArgument as exc:
            raise _req_error(f"{field_name} 含非法证券代码: {item!r}", field=field_name) from exc
        if code not in seen:
            seen.add(code)
            out.append(code)
    return tuple(out)


_PARAM_KEYS = {
    "sizing_pct",
    "stop_loss_pct",
    "take_profit_pct",
    "entry_start",
    "entry_end",
    "exit_time",
    "trigger",
    "trigger_pct",
    "price_offset_bps",
    "max_positions",
    "auto_rules",
}
#: 打法模板里引擎能解释的键；其余键记 `unsupported_template_keys` 告警，不硬耦合打法模型字段。
_TEMPLATE_SUPPORTED_KEYS = _PARAM_KEYS | {"mode", "entry_window", "exit", "trigger_pct", "name"}


def _parse_params(
    raw: Mapping[str, Any],
    *,
    field_prefix: str = "strategy.params",
) -> ExecutionParams:
    unknown = sorted(set(raw) - _PARAM_KEYS)
    if unknown:
        raise _req_error(f"{field_prefix} 含未知字段: {', '.join(unknown)}", fields=unknown)
    sizing_pct = _as_float(raw.get("sizing_pct", 20.0), f"{field_prefix}.sizing_pct")
    if not (0 < sizing_pct <= 100):
        raise _req_error(f"{field_prefix}.sizing_pct 必须在 (0, 100] 区间", field="sizing_pct")
    stop_loss_pct = _as_float(raw.get("stop_loss_pct", 5.0), f"{field_prefix}.stop_loss_pct")
    if not (0 < stop_loss_pct <= 100):
        raise _req_error(f"{field_prefix}.stop_loss_pct 必须在 (0, 100] 区间（幅度百分数）", field="stop_loss_pct")
    take_profit_raw = raw.get("take_profit_pct")
    take_profit_pct: float | None = None
    if take_profit_raw is not None:
        take_profit_pct = _as_float(take_profit_raw, f"{field_prefix}.take_profit_pct")
        if not (0 < take_profit_pct <= 1000):
            raise _req_error(f"{field_prefix}.take_profit_pct 必须在 (0, 1000] 区间", field="take_profit_pct")
    entry_start = _as_time(raw.get("entry_start", "09:30:00"), f"{field_prefix}.entry_start")
    entry_end = _as_time(raw.get("entry_end", "14:30:00"), f"{field_prefix}.entry_end")
    exit_time = _as_time(raw.get("exit_time", "14:55:00"), f"{field_prefix}.exit_time")
    if entry_start > entry_end:
        raise _req_error(f"{field_prefix}.entry_start 不能晚于 entry_end", field="entry_window")
    trigger = raw.get("trigger", "none")
    if trigger not in {"none", "pullback", "breakout"}:
        raise _req_error(f"{field_prefix}.trigger 必须是 none/pullback/breakout", field="trigger")
    trigger_pct = _as_float(raw.get("trigger_pct", 0.0), f"{field_prefix}.trigger_pct")
    if not (0 <= trigger_pct <= 50):
        raise _req_error(f"{field_prefix}.trigger_pct 必须在 [0, 50] 区间", field="trigger_pct")
    if trigger != "none" and trigger_pct <= 0:
        raise _req_error(f"{field_prefix}.trigger_pct 必须大于 0（trigger={trigger}）", field="trigger_pct")
    price_offset_bps = _as_float(raw.get("price_offset_bps", 0.0), f"{field_prefix}.price_offset_bps")
    if not (0 <= price_offset_bps <= 500):
        raise _req_error(f"{field_prefix}.price_offset_bps 必须在 [0, 500] 区间", field="price_offset_bps")
    max_positions = _as_int(raw.get("max_positions", 2), f"{field_prefix}.max_positions")
    if not (1 <= max_positions <= 20):
        raise _req_error(f"{field_prefix}.max_positions 必须在 [1, 20] 区间", field="max_positions")
    auto_rules = _as_bool(raw.get("auto_rules", True), f"{field_prefix}.auto_rules")
    return ExecutionParams(
        sizing_pct=sizing_pct,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
        entry_start=entry_start,
        entry_end=entry_end,
        exit_time=exit_time,
        trigger=trigger,
        trigger_pct=trigger_pct,
        price_offset_bps=price_offset_bps,
        max_positions=max_positions,
        auto_rules=auto_rules,
    )


def _parse_signals(value: Any) -> tuple[ExplicitSignal, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise _req_error("strategy.signals 必须是数组", field="strategy.signals")
    if len(value) > MAX_REPLAY_SIGNALS:
        raise _req_error(
            f"strategy.signals 最多 {MAX_REPLAY_SIGNALS} 条",
            field="strategy.signals",
            limit=MAX_REPLAY_SIGNALS,
        )
    allowed = {"code", "side", "at", "date", "qty", "sizing_pct", "limit_price", "price_offset_bps", "reason"}
    out: list[ExplicitSignal] = []
    for idx, raw in enumerate(value):
        prefix = f"strategy.signals[{idx}]"
        if not isinstance(raw, Mapping):
            raise _req_error(f"{prefix} 必须是对象", field=prefix)
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise _req_error(f"{prefix} 含未知字段: {', '.join(unknown)}", fields=unknown)
        if "code" not in raw or "side" not in raw or "at" not in raw:
            raise _req_error(f"{prefix} 必须含 code/side/at", field=prefix)
        try:
            code = normalize_code(str(raw["code"]))
        except InvalidArgument as exc:
            raise _req_error(f"{prefix}.code 非法", field=f"{prefix}.code") from exc
        side_raw = str(raw["side"]).strip().upper()
        if side_raw not in {"BUY", "SELL"}:
            raise _req_error(f"{prefix}.side 必须是 BUY 或 SELL", field=f"{prefix}.side")
        at = _as_time(raw["at"], f"{prefix}.at")
        sig_date = _as_date(raw["date"], f"{prefix}.date") if raw.get("date") is not None else None
        qty = _as_int(raw["qty"], f"{prefix}.qty") if raw.get("qty") is not None else None
        if qty is not None and qty <= 0:
            raise _req_error(f"{prefix}.qty 必须大于 0", field=f"{prefix}.qty")
        sizing_pct = (
            _as_float(raw["sizing_pct"], f"{prefix}.sizing_pct")
            if raw.get("sizing_pct") is not None
            else None
        )
        if sizing_pct is not None and not (0 < sizing_pct <= 100):
            raise _req_error(f"{prefix}.sizing_pct 必须在 (0, 100] 区间", field=f"{prefix}.sizing_pct")
        limit_price = (
            _as_decimal(raw["limit_price"], f"{prefix}.limit_price")
            if raw.get("limit_price") is not None
            else None
        )
        if limit_price is not None and limit_price <= 0:
            raise _req_error(f"{prefix}.limit_price 必须大于 0", field=f"{prefix}.limit_price")
        offset = (
            _as_float(raw["price_offset_bps"], f"{prefix}.price_offset_bps")
            if raw.get("price_offset_bps") is not None
            else None
        )
        if offset is not None and not (0 <= offset <= 500):
            raise _req_error(f"{prefix}.price_offset_bps 必须在 [0, 500] 区间", field=f"{prefix}.price_offset_bps")
        reason = str(raw.get("reason") or "signal")[:80]
        out.append(
            ExplicitSignal(
                code=code,
                side=Side(side_raw.lower()),
                at=at,
                date=sig_date,
                qty=qty,
                sizing_pct=sizing_pct,
                limit_price=limit_price,
                price_offset_bps=offset,
                reason=reason,
            )
        )
    return tuple(out)


def _params_from_playbook_template(template: Mapping[str, Any]) -> tuple[ExecutionParams, tuple[str, ...]]:
    """把打法模板映射成 `ExecutionParams`；无法解释的键返回为告警，不丢弃原文。"""
    raw: dict[str, Any] = {}
    if template.get("sizing_pct") is not None:
        raw["sizing_pct"] = template["sizing_pct"]
    if template.get("stop_loss_pct") is not None:
        raw["stop_loss_pct"] = abs(_as_float(template["stop_loss_pct"], "template.stop_loss_pct"))
    if template.get("take_profit_pct") is not None:
        raw["take_profit_pct"] = abs(_as_float(template["take_profit_pct"], "template.take_profit_pct"))
    window = template.get("entry_window")
    if window is not None:
        if isinstance(window, Mapping):
            start, end = window.get("start"), window.get("end")
        elif isinstance(window, (list, tuple)) and len(window) == 2:
            start, end = window[0], window[1]
        else:
            raise _req_error("template.entry_window 必须是 [start, end] 或 {start,end}", field="entry_window")
        if start is not None:
            raw["entry_start"] = start
        if end is not None:
            raw["entry_end"] = end
    exit_raw = template.get("exit")
    if exit_raw is not None:
        if isinstance(exit_raw, Mapping):
            if exit_raw.get("time") is not None:
                raw["exit_time"] = exit_raw["time"]
        elif isinstance(exit_raw, str):
            raw["exit_time"] = exit_raw
        else:
            raise _req_error("template.exit 必须是时间字符串或对象", field="exit")
    if template.get("exit_time") is not None:
        raw["exit_time"] = template["exit_time"]
    if template.get("trigger") is not None:
        raw["trigger"] = template["trigger"]
    if template.get("trigger_pct") is not None:
        raw["trigger_pct"] = template["trigger_pct"]
    if template.get("price_offset_bps") is not None:
        raw["price_offset_bps"] = template["price_offset_bps"]
    if template.get("max_positions") is not None:
        raw["max_positions"] = template["max_positions"]
    if template.get("auto_rules") is not None:
        raw["auto_rules"] = template["auto_rules"]
    params = _parse_params(raw, field_prefix="template")
    unsupported = tuple(sorted(str(k) for k in template if k not in _TEMPLATE_SUPPORTED_KEYS))
    return params, unsupported


def parse_replay_config(raw: Any) -> ReplayConfig:
    data = _as_mapping(raw, "config")
    allowed = {
        "initial_capital",
        "max_book_age_seconds",
        "max_quote_age_seconds",
        "decision_lag_seconds",
        "let_ratio",
        "queue_enabled",
        "max_orders",
        "account_rules",
        "market_regimes",
    }
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise _req_error(f"config 含未知字段: {', '.join(unknown)}", fields=unknown)
    initial_capital = _as_decimal(data.get("initial_capital", "1000000"), "config.initial_capital")
    if not (Decimal(1000) <= initial_capital <= Decimal(1000000000)):
        raise _req_error("config.initial_capital 必须在 [1000, 1e9] 区间", field="initial_capital")
    max_book_age = _as_float(data.get("max_book_age_seconds", 10.0), "config.max_book_age_seconds")
    if not (0.1 <= max_book_age <= 120):
        raise _req_error("config.max_book_age_seconds 必须在 [0.1, 120] 区间", field="max_book_age_seconds")
    max_quote_age = _as_float(data.get("max_quote_age_seconds", 60.0), "config.max_quote_age_seconds")
    if not (0.1 <= max_quote_age <= 600):
        raise _req_error("config.max_quote_age_seconds 必须在 [0.1, 600] 区间", field="max_quote_age_seconds")
    decision_lag = _as_float(data.get("decision_lag_seconds", 0.0), "config.decision_lag_seconds")
    if not (0 <= decision_lag <= 60):
        raise _req_error("config.decision_lag_seconds 必须在 [0, 60] 区间", field="decision_lag_seconds")
    let_ratio = _as_float(data.get("let_ratio", 0.0), "config.let_ratio")
    if not (0 <= let_ratio <= 1):
        raise _req_error("config.let_ratio 必须在 [0, 1] 区间", field="let_ratio")
    queue_enabled = _as_bool(data.get("queue_enabled", True), "config.queue_enabled")
    max_orders = _as_int(data.get("max_orders", 200), "config.max_orders")
    if not (1 <= max_orders <= MAX_ORDERS_HARD_LIMIT):
        raise _req_error(
            f"config.max_orders 必须在 [1, {MAX_ORDERS_HARD_LIMIT}] 区间",
            field="max_orders",
        )
    rules_raw = data.get("account_rules")
    if rules_raw is None:
        rules = AccountRules.default()
    else:
        rules_map = _as_mapping(rules_raw, "config.account_rules")
        try:
            rules = build_account_rules(explicit=dict(rules_map))
        except InvalidArgument as exc:
            raise _req_error(f"config.account_rules 非法：{exc.message}", field="account_rules") from exc
    regimes_raw = data.get("market_regimes")
    regimes: dict[date, str] = {}
    if regimes_raw is not None:
        reg_map = _as_mapping(regimes_raw, "config.market_regimes")
        if len(reg_map) > 60:
            raise _req_error("config.market_regimes 最多 60 条", field="market_regimes")
        for key, value in reg_map.items():
            d = _as_date(key, "config.market_regimes")
            if not isinstance(value, str) or not value.strip() or len(value) > 32:
                raise _req_error("config.market_regimes 的值必须是 1-32 字符标签", field="market_regimes")
            regimes[d] = value.strip()
    return ReplayConfig(
        initial_capital=initial_capital,
        max_book_age_seconds=max_book_age,
        max_quote_age_seconds=max_quote_age,
        decision_lag_seconds=decision_lag,
        let_ratio=let_ratio,
        queue_enabled=queue_enabled,
        max_orders=max_orders,
        account_rules=rules,
        market_regimes=regimes,
    )


def parse_intraday_replay_request(payload: Mapping[str, Any]) -> IntradayReplayRequest:
    """校验并归一化回放请求（REST/MCP 共用）。"""
    if not isinstance(payload, Mapping):
        raise _req_error("请求体必须是对象")
    allowed = {"start_date", "end_date", "codes", "strategy", "config", "snapshot_id"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise _req_error(f"未知字段: {', '.join(unknown)}", fields=unknown)
    if "start_date" not in payload or "end_date" not in payload:
        raise _req_error("必须提供 start_date 与 end_date")
    start_date = _as_date(payload["start_date"], "start_date")
    end_date = _as_date(payload["end_date"], "end_date")
    if end_date < start_date:
        raise _req_error("end_date 不能早于 start_date")
    if (end_date - start_date).days > 90:
        raise _req_error("回放区间跨度不能超过 90 个自然日", field="end_date")
    codes = _parse_codes(payload.get("codes"), "codes")
    snapshot_id_raw = payload.get("snapshot_id")
    snapshot_id = None
    if snapshot_id_raw is not None:
        if not isinstance(snapshot_id_raw, str) or not snapshot_id_raw.strip() or len(snapshot_id_raw) > 128:
            raise _req_error("snapshot_id 必须是 1-128 字符字符串", field="snapshot_id")
        snapshot_id = snapshot_id_raw.strip()

    strategy_raw = _as_mapping(payload.get("strategy"), "strategy")
    strategy_allowed = {
        "kind",
        "name",
        "screen",
        "playbook_key",
        "template",
        "params",
        "signals",
        "rule_spec",
        "spec_hash",
    }
    unknown = sorted(set(strategy_raw) - strategy_allowed)
    if unknown:
        raise _req_error(f"strategy 含未知字段: {', '.join(unknown)}", fields=unknown)
    signals = _parse_signals(strategy_raw.get("signals"))
    screen_raw = strategy_raw.get("screen")
    template_raw = strategy_raw.get("template")
    playbook_key = strategy_raw.get("playbook_key")
    if playbook_key is not None and (not isinstance(playbook_key, str) or not playbook_key.strip()):
        raise _req_error("strategy.playbook_key 必须是非空字符串", field="strategy.playbook_key")

    kind_raw = strategy_raw.get("kind")
    if kind_raw is None:
        if signals:
            kind = "declarative"
        elif screen_raw is not None:
            kind = "screen"
        elif strategy_raw.get("rule_spec") is not None:
            kind = "rule"
        elif playbook_key is not None or template_raw is not None:
            kind = "playbook"
        else:
            kind = "declarative"
    else:
        kind = str(kind_raw)
        if kind not in {"screen", "playbook", "declarative", "rule"}:
            raise _req_error(
                "strategy.kind 必须是 screen/playbook/declarative/rule",
                field="strategy.kind",
            )

    params_raw = _as_mapping(strategy_raw.get("params"), "strategy.params")
    unsupported: tuple[str, ...] = ()
    screen_payload: Mapping[str, Any] | None = None
    template_map: Mapping[str, Any] | None = None
    rule_spec: Mapping[str, Any] | None = None
    spec_hash: str | None = None
    synthetic = bool(signals)

    if kind == "screen":
        if screen_raw is None:
            raise _req_error("strategy.kind=screen 时必须提供 strategy.screen", field="strategy.screen")
        screen_map = _as_mapping(screen_raw, "strategy.screen")
        screen_extra = sorted(set(screen_map) - {"where", "order_by", "limit", "codes"})
        if screen_extra:
            raise _req_error(
                f"strategy.screen 含未知字段: {', '.join(screen_extra)}",
                fields=screen_extra,
            )
        screen_codes = _parse_codes(screen_map.get("codes"), "strategy.screen.codes")
        if screen_codes and not codes:
            codes = screen_codes
        screen_payload = dict(screen_map)
        params = _parse_params(params_raw, field_prefix="strategy.params")
    elif kind == "playbook":
        if signals:
            raise _req_error("strategy.kind=playbook 不支持 signals（请用 declarative）", field="strategy.signals")
        if template_raw is not None:
            template_map = _as_mapping(template_raw, "strategy.template")
        if template_map is None and playbook_key is None:
            raise _req_error("strategy.kind=playbook 时必须提供 playbook_key 或 template", field="strategy.template")
        if template_map is not None:
            params, unsupported = _params_from_playbook_template(template_map)
            # 显式 params 覆盖模板值
            if params_raw:
                overrides = _parse_params({**params.to_payload(), **params_raw}, field_prefix="strategy.params")
                params = overrides
        else:
            params = _parse_params(params_raw, field_prefix="strategy.params")
        if params_raw and template_map is not None:
            unknown_params = sorted(set(params_raw) - _PARAM_KEYS)
            if unknown_params:
                raise _req_error(
                    f"strategy.params 含未知字段: {', '.join(unknown_params)}",
                    fields=unknown_params,
                )
    elif kind == "rule":
        if (
            signals
            or screen_raw is not None
            or template_raw is not None
            or playbook_key is not None
            or params_raw
        ):
            raise _req_error(
                "strategy.kind=rule 不接受 screen/template/playbook_key/params/signals",
                field="strategy.kind",
            )
        rule_spec_raw = strategy_raw.get("rule_spec")
        if not isinstance(rule_spec_raw, Mapping):
            raise _req_error(
                "strategy.kind=rule 时必须提供 strategy.rule_spec 对象",
                field="strategy.rule_spec",
            )
        spec_hash_raw = strategy_raw.get("spec_hash")
        if (
            not isinstance(spec_hash_raw, str)
            or not spec_hash_raw.strip()
            or len(spec_hash_raw.strip()) > 64
        ):
            raise _req_error(
                "strategy.spec_hash 必须是 1-64 字符字符串", field="strategy.spec_hash"
            )
        rule_spec = dict(rule_spec_raw)
        spec_hash = spec_hash_raw.strip()
        params = ExecutionParams()
        if not codes:
            universe = rule_spec.get("universe")
            raw_codes = universe.get("codes") if isinstance(universe, Mapping) else None
            if isinstance(raw_codes, (list, tuple)) and raw_codes:
                codes = _parse_codes(list(raw_codes), "strategy.rule_spec.universe.codes")
        if not codes:
            raise _req_error(
                "rule 策略必须提供 codes 或 rule_spec.universe.codes", field="codes"
            )
    else:
        if screen_raw is not None or template_raw is not None or playbook_key is not None:
            raise _req_error(
                "strategy.kind=declarative 不接受 screen/template/playbook_key",
                field="strategy.kind",
            )
        params = _parse_params(params_raw, field_prefix="strategy.params")
        if not signals and not codes:
            raise _req_error("declarative 策略必须提供 codes 或 signals", field="codes")

    if kind != "rule" and ("rule_spec" in strategy_raw or "spec_hash" in strategy_raw):
        raise _req_error(
            "strategy.rule_spec/spec_hash 仅适用于 strategy.kind=rule",
            field="strategy.kind",
        )

    if kind in {"playbook", "declarative"} and not signals and not codes:
        raise _req_error("必须提供 codes（扫描池）或 signals", field="codes")

    name_raw = strategy_raw.get("name")
    name = str(name_raw).strip()[:80] if name_raw is not None else ""
    if not name:
        if kind == "screen":
            name = "screen"
        elif kind == "playbook":
            name = playbook_key or "playbook_inline"
        elif kind == "rule":
            name = "rule"
        else:
            name = "declarative"

    # 显式信号的日期必须落在回放区间内
    for sig in signals:
        if sig.date is not None and not (start_date <= sig.date <= end_date):
            raise _req_error("strategy.signals.date 必须在回放区间内", field="strategy.signals")

    config = parse_replay_config(payload.get("config"))
    return IntradayReplayRequest(
        start_date=start_date,
        end_date=end_date,
        codes=codes,
        strategy=StrategySpec(
            kind=kind,
            name=name,
            params=params,
            screen_payload=screen_payload,
            playbook_key=playbook_key.strip() if playbook_key else None,
            playbook_template=template_map,
            signals=signals,
            synthetic=synthetic,
            unsupported_template_keys=unsupported,
            rule_spec=rule_spec,
            spec_hash=spec_hash,
        ),
        config=config,
        snapshot_id=snapshot_id,
    )


# ---------------------------------------------------------------------------
# 结果模型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ReplayOrder:
    """回放里的委托（字段与 `trading.domain.models.Order` 对齐，只存引擎需要的）。"""

    id: int
    code: str
    side: Side
    price: Decimal
    qty: int
    est_fee: Decimal = ZERO
    status: OrderStatus = OrderStatus.SUBMITTED
    reason: str = ""
    submitted_at: datetime | None = None
    completed_at: datetime | None = None
    filled_qty: int = 0
    filled_amount: Decimal = ZERO
    fees_total: Decimal = ZERO
    queue_ahead: int | None = None
    queue_ref_volume: int | None = None
    queue_ref_seal: int | None = None
    queue_queued_at: datetime | None = None
    last_gap: str | None = None

    @property
    def remaining_qty(self) -> int:
        return max(0, self.qty - self.filled_qty)

    @property
    def avg_fill_price(self) -> Decimal:
        if self.filled_qty <= 0:
            return ZERO
        return money(self.filled_amount / self.filled_qty)

    def frozen_target(self, filled_qty: int | None = None) -> Decimal:
        if self.side is not Side.BUY:
            return ZERO
        return buy_frozen_remaining(
            price=self.price,
            qty=self.qty,
            est_fee=self.est_fee,
            filled_qty=self.filled_qty if filled_qty is None else filled_qty,
        )

    def frozen_remaining(self) -> Decimal:
        return money(self.frozen_target(self.filled_qty))

    def enter_terminal(self, status: OrderStatus, *, at: datetime) -> None:
        """回放委托终态统一入口：置状态 + 盖 `completed_at`。

        契约与 `Order.enter_terminal` 对齐（只接受终态目标、只接受在途来源），
        避免调用点裸写 `order.status = OrderStatus.<终态>`。回放委托只有单一完成
        时间列 `completed_at`（回放输出契约），不拆 `filled_at/expired_at`；调用方
        负责与状态同一时刻的动作（如收盘废单释放冻结）。
        """
        if not status.is_terminal:
            raise InvalidArgument(
                f"终态转换只接受 filled / cancelled / expired，收到 {status}",
                code="order.status_not_terminal",
            )
        if not self.status.is_open:
            raise Conflict(
                f"只有在途委托（submitted / partial）能进终态，当前 {self.status}",
                code="order.status_not_open",
            )
        self.status = status
        self.completed_at = at


@dataclass(frozen=True, slots=True)
class ReplayFill:
    order_id: int
    code: str
    side: Side
    ts: datetime
    price: Decimal
    qty: int
    amount: Decimal
    fee_total: Decimal
    fee_commission: Decimal
    fee_stamp_tax: Decimal
    fee_transfer_fee: Decimal
    benchmark: Decimal | None
    slippage_bps: float | None
    level: int
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    code: str
    board: str
    qty: int
    entry_ts: datetime | None
    exit_ts: datetime
    entry_price: Decimal  # 含买入费用的持仓成本价
    exit_price: Decimal
    entry_amount: Decimal
    exit_amount: Decimal
    pnl: Decimal  # 净盈亏（已扣买卖费用）
    return_pct: float
    fees: Decimal
    holding_minutes: float
    entry_reason: str
    exit_reason: str
    entry_session: str
    entry_regime: str | None


@dataclass(frozen=True, slots=True)
class ReplayRejection:
    ts: datetime
    code: str
    side: Side
    reason_code: str
    message: str
    reason: str = ""
    price: Decimal | None = None
    qty: int | None = None


@dataclass(frozen=True, slots=True)
class GapEvent:
    ts: datetime
    code: str
    gap: str
    order_id: int | None = None


# ---------------------------------------------------------------------------
# 引擎实现
# ---------------------------------------------------------------------------


def _aware(dt: datetime) -> datetime:
    """naive 视为上海时间；aware 统一转上海时区。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=to_cn(datetime.now()).tzinfo)
    return to_cn(dt)


def session_bucket(ts: datetime) -> str:
    t = to_cn(ts).time()
    if t < time(10, 0):
        return "open_0930_1000"
    if t < time(11, 30):
        return "am_1000_1130"
    if t < time(14, 30):
        return "pm_1300_1430"
    return "late_1430_1500"


def _dec(value: Decimal | None) -> str | None:
    """金额/费用：统一两位小数（`Decimal("5")` 也输出 `5.00`）。"""
    if value is None:
        return None
    return str(Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _dec4(value: Decimal | None) -> str | None:
    """成本价：四位小数（含买入费用的每股成本）。"""
    if value is None:
        return None
    return str(Decimal(value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _price(value: Decimal | None) -> str | None:
    """基准价等非金额价格：保留原精度（盘口中间价可能是半分位）。"""
    return None if value is None else str(value)


def _ratio(value: Decimal | float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _iso(ts: datetime | None) -> str | None:
    return None if ts is None else to_cn(ts).isoformat()


def _frame_fingerprint(days: Sequence[ReplayDay], data_method: str) -> str:
    """输入指纹：交易日/昨收/每一帧（含盘口）的稳定摘要，用于追溯与结果对比。"""
    h = hashlib.sha256()
    h.update(f"{ENGINE_VERSION}|{data_method}|".encode())
    for day in days:
        h.update(f"{day.trade_date.isoformat()}|{day.regime or ''}|".encode())
        for code in sorted(day.prev_closes):
            h.update(f"pc:{code}:{day.prev_closes[code]}|".encode())
    for day in days:
        for fr in day.frames:
            parts = [
                fr.code,
                _aware(fr.ts).isoformat(),
                "" if fr.price is None else str(fr.price),
                "" if fr.volume is None else str(fr.volume),
            ]
            if fr.book is not None:
                parts.append(str(fr.book.ts))
                parts.append(",".join(f"{l.price}x{l.qty}" for l in fr.book.bids))
                parts.append(",".join(f"{l.price}x{l.qty}" for l in fr.book.asks))
            h.update("|".join(parts).encode())
            h.update(b"\n")
    return h.hexdigest()[:16]


class _Engine:
    def __init__(
        self,
        days: Sequence[ReplayDay],
        strategy: ReplayStrategy,
        config: ReplayConfig,
        *,
        source: str,
        snapshot_id: str | None,
        data_method: str,
    ) -> None:
        self.days = tuple(days)
        self.strategy = strategy
        self.config = config
        self.source = source
        self.snapshot_id = snapshot_id
        self.data_method = data_method
        self.fingerprint = _frame_fingerprint(self.days, data_method)
        self._universe_set: set[str] = set()
        self._current_regime: str | None = None
        self.cash = money(config.initial_capital)
        self.frozen_cash = ZERO
        self.positions: dict[str, Position] = {}
        self.orders: list[ReplayOrder] = []
        self._open: list[ReplayOrder] = []
        self.fills: list[ReplayFill] = []
        self.closed_trades: list[ClosedTrade] = []
        self.rejections: list[ReplayRejection] = []
        self.rejection_counts: Counter[str] = Counter()
        self.rejections_total = 0
        self.t1_blocks = 0
        self.gap_counts: Counter[str] = Counter()
        self.gap_events: list[GapEvent] = []
        self.daily: list[dict[str, Any]] = []
        self._next_order_id = 1
        self.orders_submitted = 0
        self.orders_today = 0
        self.day_start_equity: Decimal | None = None
        self.realized_pnl = ZERO
        self.fees_total = ZERO
        self.slippage_cost = ZERO
        self.slippage_qty = 0
        self.slippage_bps_weighted = 0.0
        self.traded_amount = ZERO
        self.entry_fees: dict[str, Decimal] = {}
        self.entry_ts: dict[str, datetime] = {}
        self.entry_reason: dict[str, str] = {}
        self.entry_regime: dict[str, str | None] = {}
        self.sold_today: set[str] = set()
        # 当前日的可见状态
        self.latest_quote: dict[str, ReplayFrame] = {}
        self.latest_book: dict[str, ReplayFrame] = {}
        self.recent_frames: dict[str, deque[ReplayFrame]] = {}
        self.first_prices: dict[str, Decimal] = {}
        self.day_frames: set[str] = set()
        self.day_books: set[str] = set()
        self.universe: tuple[str, ...] = ()
        self.source_names: set[str] = set()
        self.frame_count = 0
        self.tick_count = 0
        self.book_count = 0
        self.ignored_off_day = 0
        self.frames_without_price = 0
        self.ingested_min: datetime | None = None
        self.ingested_max: datetime | None = None

    # ---- 公共入口 ----

    def run(self) -> dict[str, Any]:
        self._validate_days()
        self._resolve_universe()
        for day_index, day in enumerate(self.days):
            self._run_day(day, day_index)
        summary = self._summary()
        payload = {
            "schema_version": SCHEMA_VERSION,
            "engine_version": ENGINE_VERSION,
            "input": self._input_payload(),
            "strategy": self._strategy_payload(),
            "config": self._config_payload(),
            "summary": summary,
            "metrics_by": self._breakdowns(),
            "daily": self.daily,
            "closed_trades": [self._trade_payload(t) for t in self.closed_trades],
            "fills": [self._fill_payload(f) for f in self.fills],
            "orders": [self._order_payload(o) for o in self.orders],
            "rejections": [self._rejection_payload(r) for r in self.rejections],
            "gaps": {
                "counts": dict(sorted(self.gap_counts.items())),
                "events": [
                    {"ts": _iso(e.ts), "code": e.code, "gap": e.gap, "order_id": e.order_id}
                    for e in self.gap_events
                ],
                "events_truncated": sum(self.gap_counts.values()) > len(self.gap_events),
            },
            "data_quality": self._data_quality(),
            "limits": {
                "max_days": MAX_REPLAY_DAYS,
                "max_codes": MAX_REPLAY_CODES,
                "max_signals": MAX_REPLAY_SIGNALS,
                "max_orders": self.config.max_orders,
                "min_conclusion_trades": MIN_CONCLUSION_TRADES,
                "min_breakdown_trades": MIN_BREAKDOWN_TRADES,
                "max_missing_for_conclusion": MAX_MISSING_FOR_CONCLUSION,
            },
        }
        return payload

    # ---- 校验与准备 ----

    def _validate_days(self) -> None:
        if not self.days:
            raise InvalidArgument("没有可回放的交易日（交易日历为空）", code="replay.no_trading_days")
        if len(self.days) > MAX_REPLAY_DAYS:
            raise InvalidArgument(
                f"回放交易日最多 {MAX_REPLAY_DAYS} 天，实际 {len(self.days)} 天",
                code="replay.too_many_days",
                detail={"days": len(self.days), "limit": MAX_REPLAY_DAYS},
            )
        seen: set[date] = set()
        prev: date | None = None
        for day in self.days:
            if day.trade_date in seen:
                raise InvalidArgument(f"重复的交易日: {day.trade_date}", code="replay.invalid_days")
            if prev is not None and day.trade_date < prev:
                raise InvalidArgument("ReplayDay 必须按交易日升序排列", code="replay.invalid_days")
            seen.add(day.trade_date)
            prev = day.trade_date

    def _resolve_universe(self) -> None:
        if self.config.universe is not None:
            self.universe = tuple(self.config.universe)
            self._universe_set = set(self.universe)
            return
        seen: dict[str, None] = {}
        for day in self.days:
            for code in day.prev_closes:
                seen.setdefault(code)
            for code in day.instruments:
                seen.setdefault(code)
            for fr in day.frames:
                seen.setdefault(fr.code)
        self.universe = tuple(seen)
        self._universe_set = set(self.universe)

    # ---- 一天的回放 ----

    def _run_day(self, day: ReplayDay, day_index: int) -> None:
        regime = self.config.market_regimes.get(day.trade_date, day.regime)
        self._current_regime = regime
        frames = self._normalize_frames(day)
        self.latest_quote = {}
        self.latest_book = {}
        self.recent_frames = {}
        self.first_prices = {}
        self.day_frames = set()
        self.day_books = set()
        self.orders_today = 0
        self.sold_today = set()
        # T+1：上一交易日买入的次日解锁
        if day_index > 0:
            for pos in self.positions.values():
                pos.qty_available = pos.qty_total
        # 日初按昨收标记持仓
        for code, pos in self.positions.items():
            prev = day.prev_closes.get(code)
            if prev is not None and prev > 0:
                pos.last_price = prev
        equity, _unpriced, _snap = self._equity()
        self.day_start_equity = equity
        day_fills_start = len(self.fills)
        day_orders_start = len(self.orders)
        day_rej_start = self.rejections_total

        # 当日声明的决策时点（信号）
        decision_times: set[datetime] = set()
        for raw_t in self.strategy.decision_times(day):
            if isinstance(raw_t, datetime):
                t = _aware(raw_t)
            else:
                t = combine_cn(day.trade_date, raw_t)
            if trade_date_of(t) != day.trade_date:
                t = combine_cn(day.trade_date, to_cn(t).time())
            decision_times.add(t)
        for fr in frames:
            decision_times.add(_aware(fr.ts))

        i = 0
        lag = timedelta(seconds=self.config.decision_lag_seconds)
        for t in sorted(decision_times):
            # 1) 先用「上一决策之后可见」的盘口撮合在途单（此时新帧尚未进入可见集）
            self._match_open_orders(day, t)
            # 2) 把 ts <= t - lag 的帧纳入决策可见集（滞后一拍，杜绝未来函数）
            cutoff = t - lag
            while i < len(frames) and _aware(frames[i].ts) <= cutoff:
                self._apply_frame(frames[i])
                i += 1
            # 3) 策略决定
            ctx = self._decision_context(day, day_index, regime, t)
            intents = list(self.strategy.on_time(ctx, day))[:MAX_INTENTS_PER_DECISION]
            for intent in intents:
                self._submit(intent, day, t)

        # 4) 收盘：当日委托失效；剩余 open 单记 expired
        expire_at = combine_cn(day.trade_date, time(15, 0))
        for order in self._open:
            if not order.status.is_open:
                continue
            order.enter_terminal(OrderStatus.EXPIRED, at=expire_at)
            self._release_freeze(order)
        self._open.clear()

        # 5) 日终权益与日线记录
        end_equity, unpriced, snap = self._equity()
        pos_value = snap.market_value if end_equity is not None else None
        day_fills = self.fills[day_fills_start:]
        day_buys = sum(1 for f in day_fills if f.side is Side.BUY)
        day_sells = sum(1 for f in day_fills if f.side is Side.SELL)
        day_orders = self.orders[day_orders_start:]
        expired = sum(1 for o in day_orders if o.status is OrderStatus.EXPIRED)
        filled_orders = sum(1 for o in day_orders if o.status is OrderStatus.FILLED)
        day_fees = sum((f.fee_total for f in day_fills), ZERO)
        day_realized = sum((t.pnl for t in self.closed_trades if to_cn(t.exit_ts).date() == day.trade_date), ZERO)
        if end_equity is not None:
            day_return = float((end_equity - self.day_start_equity) / self.day_start_equity) if self.day_start_equity else None
        else:
            day_return = None
        self.daily.append(
            {
                "trade_date": day.trade_date.isoformat(),
                "regime": regime,
                "start_equity": _dec(self.day_start_equity),
                "end_equity": _dec(end_equity),
                "return_pct": _ratio(day_return),
                "cash": _dec(self.cash),
                "position_value": _dec(pos_value),
                "exposure_ratio": _ratio(pos_value / end_equity) if (end_equity and end_equity > 0 and pos_value is not None) else None,
                "unpriced_codes": list(unpriced),
                "fills": len(day_fills),
                "buys": day_buys,
                "sells": day_sells,
                "orders_submitted": len(day_orders),
                "orders_filled": filled_orders,
                "orders_expired": expired,
                "rejections": self.rejections_total - day_rej_start,
                "fees": _dec(day_fees),
                "realized_pnl": _dec(money(day_realized)),
                "frames": len(frames),
                "codes_with_frames": len(self.day_frames),
                "codes_with_book": len(self.day_books),
            }
        )

    def _normalize_frames(self, day: ReplayDay) -> list[ReplayFrame]:
        out: list[ReplayFrame] = []
        for fr in day.frames:
            ts = _aware(fr.ts)
            if trade_date_of(ts) != day.trade_date:
                self.ignored_off_day += 1
                continue
            ingested = _aware(fr.ingested_at) if fr.ingested_at is not None else ts
            book = fr.book
            if book is not None:
                book_ts = _aware(book.ts) if book.ts is not None else ts
                book_ingested = _aware(book.ingested_at) if book.ingested_at is not None else ingested
                book = BookView(
                    code=book.code,
                    bids=book.bids,
                    asks=book.asks,
                    ts=book_ts,
                    ingested_at=book_ingested,
                    trade_date=trade_date_of(book_ts),
                    source=book.source or fr.source,
                )
            norm = ReplayFrame(
                code=fr.code,
                ts=ts,
                price=money(fr.price) if fr.price is not None else None,
                volume=fr.volume,
                change_pct=fr.change_pct,
                book=book,
                source=fr.source,
                ingested_at=ingested,
                trade_date=day.trade_date,
            )
            out.append(norm)
            self.frame_count += 1
            if fr.price is not None and fr.price > 0:
                self.tick_count += 1
            else:
                self.frames_without_price += 1
            if book is not None:
                self.book_count += 1
            if norm.source:
                self.source_names.add(norm.source)
            if norm.ingested_at is not None:
                if self.ingested_min is None or norm.ingested_at < self.ingested_min:
                    self.ingested_min = norm.ingested_at
                if self.ingested_max is None or norm.ingested_at > self.ingested_max:
                    self.ingested_max = norm.ingested_at
        out.sort(key=lambda f: (_aware(f.ts), f.code))
        return out

    def _apply_frame(self, frame: ReplayFrame) -> None:
        code = frame.code
        tracked = code in self._universe_set
        if frame.price is not None and frame.price > 0:
            self.latest_quote[code] = frame
            if tracked:
                self.day_frames.add(code)
            self.first_prices.setdefault(code, frame.price)
            pos = self.positions.get(code)
            if pos is not None and pos.qty_total > 0:
                pos.last_price = frame.price
        if frame.book is not None:
            self.latest_book[code] = frame
            if tracked:
                self.day_books.add(code)
                self.day_frames.add(code)
        if frame.price is None and frame.book is None:
            self._note_gap(None, code, "frame.empty", frame.ts)
            return
        window = self.recent_frames.get(code)
        if window is None:
            window = deque(maxlen=RECENT_WINDOW_FRAMES)
            self.recent_frames[code] = window
        window.append(frame)

    def _visible_frame(self, code: str) -> ReplayFrame | None:
        fq = self.latest_quote.get(code)
        fb = self.latest_book.get(code)
        if fq is None and fb is None:
            return None
        if fq is None:
            return ReplayFrame(
                code=code,
                ts=fb.ts,
                price=None,
                volume=fb.volume,
                change_pct=fb.change_pct,
                book=fb.book,
                source=fb.source,
                ingested_at=fb.ingested_at,
                trade_date=fb.trade_date,
            )
        if fb is None or fq is fb or (fb.book is not None and fb.ts <= fq.ts):
            return fq
        return ReplayFrame(
            code=code,
            ts=fq.ts,
            price=fq.price,
            volume=fq.volume,
            change_pct=fq.change_pct,
            book=fb.book,
            source=fq.source,
            ingested_at=fq.ingested_at,
            trade_date=fq.trade_date,
        )

    def _build_quote(self, day: ReplayDay, code: str) -> tuple[QuoteView | None, str | None]:
        fq = self.latest_quote.get(code)
        if fq is None or fq.price is None or fq.price <= 0:
            return None, "quote.missing"
        prev = day.prev_closes.get(code)
        if prev is None or prev <= 0:
            return None, "quote.no_prev_close"
        inst = day.instruments.get(code)
        limits = limit_prices(
            prev,
            code,
            name=inst.name if inst else "",
            listing_trade_index=inst.listing_trade_index if inst else None,
            listed_date=inst.listed_date if inst else None,
        )
        quote = QuoteView(
            code=code,
            name=inst.name if inst else "",
            price=fq.price,
            prev_close=prev,
            limit_up=limits.up,
            limit_down=limits.down,
            as_of=fq.ts,
            ingested_at=fq.ingested_at or fq.ts,
            trade_date=fq.trade_date or trade_date_of(fq.ts),
            volume=fq.volume,
            source=fq.source,
        )
        return quote, None

    def _empty_book(self, code: str, ts: datetime) -> BookView:
        return BookView(code=code, bids=(), asks=(), ts=None, ingested_at=ts, trade_date=None)

    def _equity(self) -> tuple[Decimal | None, tuple[str, ...], Any]:
        snapshot = equity_snapshot(self.cash, list(self.positions.values()))
        if snapshot.unpriced:
            return None, snapshot.unpriced, snapshot
        return snapshot.equity, (), snapshot

    def _decision_context(
        self,
        day: ReplayDay,
        day_index: int,
        regime: str | None,
        decision_time: datetime,
    ) -> DecisionContext:
        codes = set(self.latest_quote) | set(self.latest_book) | set(self.positions)
        latest: dict[str, ReplayFrame] = {}
        quotes: dict[str, QuoteView] = {}
        for code in codes:
            vf = self._visible_frame(code)
            if vf is not None:
                latest[code] = vf
            quote, _gap = self._build_quote(day, code)
            if quote is not None:
                quotes[code] = quote
        open_buys = frozenset(o.code for o in self._open if o.side is Side.BUY and o.status.is_open)
        open_sells = frozenset(o.code for o in self._open if o.side is Side.SELL and o.status.is_open)
        equity, _unpriced, _snap = self._equity()
        return DecisionContext(
            now=decision_time,
            trade_date=day.trade_date,
            day_index=day_index,
            day_regime=regime,
            latest=latest,
            quotes=quotes,
            positions=dict(self.positions),
            open_buy_codes=open_buys,
            open_sell_codes=open_sells,
            cash=self.cash,
            available_cash=money(self.cash - self.frozen_cash),
            equity=equity,
            orders_today=self.orders_today,
            first_prices=dict(self.first_prices),
            sold_today=frozenset(self.sold_today),
            recent={code: tuple(dq) for code, dq in self.recent_frames.items()},
        )

    # ---- 下单闸门（镜像 trading/application/orders.py） ----

    def _reject(
        self,
        *,
        ts: datetime,
        code: str,
        side: Side,
        reason_code: str,
        message: str,
        reason: str = "",
        price: Decimal | None = None,
        qty: int | None = None,
    ) -> None:
        self.rejection_counts[reason_code] += 1
        self.rejections_total += 1
        if side is Side.SELL and reason_code == "risk.insufficient_position":
            held = self.positions.get(code)
            if held is not None and held.qty_total > 0 and held.sellable_qty == 0:
                # 持仓在但一股不可卖（T+1 锁定），在拒单当时计数，不随后续卖出归零。
                self.t1_blocks += 1
        if len(self.rejections) < MAX_RECORDED_REJECTIONS:
            self.rejections.append(
                ReplayRejection(
                    ts=ts,
                    code=code,
                    side=side,
                    reason_code=reason_code,
                    message=message,
                    reason=reason,
                    price=price,
                    qty=qty,
                )
            )

    def _note_gap(self, order: ReplayOrder | None, code: str, gap: str, ts: datetime) -> None:
        if order is not None and order.last_gap == gap:
            return
        self.gap_counts[gap] += 1
        if len(self.gap_events) < MAX_GAP_EVENTS:
            self.gap_events.append(GapEvent(ts=ts, code=code, gap=gap, order_id=order.id if order else None))
        if order is not None:
            order.last_gap = gap

    def _submit(self, intent: OrderIntent, day: ReplayDay, ts: datetime) -> None:
        if not isinstance(intent, OrderIntent):
            return
        try:
            code = normalize_code(intent.code)
        except InvalidArgument:
            return
        side = intent.side
        reason = intent.reason or ""
        instrument = day.instruments.get(code)
        if instrument is None:
            self._reject(ts=ts, code=code, side=side, reason_code="stock.not_found",
                         message=f"{code} 不存在于证券主数据", reason=reason)
            return
        window = order_window(ts)
        if not window.can_place or trade_date_of(ts) != day.trade_date:
            self._reject(ts=ts, code=code, side=side, reason_code="order.session_closed",
                         message=f"{code} 当前时段不可委托（{window.phase}）", reason=reason)
            return
        quote, gap = self._build_quote(day, code)
        if quote is None:
            self._reject(ts=ts, code=code, side=side, reason_code=gap or "quote.missing",
                         message=f"{code} 行情不可用（{gap}）", reason=reason)
            return

        # ---- 价格：显式限价 或 最新价 ± 偏移（受涨跌停约束） ----
        offset_bps = intent.price_offset_bps if intent.price_offset_bps is not None else None
        if intent.price is not None:
            price = money(intent.price)
        else:
            px = quote.price
            if offset_bps is None:
                offset_bps = 0.0
            offset = Decimal(str(offset_bps / 10000.0))
            if side is Side.BUY:
                raw = px * (Decimal(1) + offset)
                price = money(raw)
                if quote.limit_up is not None and price > quote.limit_up:
                    price = quote.limit_up
            else:
                raw = px * (Decimal(1) - offset)
                price = money(raw)
                if quote.limit_down is not None and price < quote.limit_down:
                    price = quote.limit_down
        if price <= 0:
            self._reject(ts=ts, code=code, side=side, reason_code="risk.bad_price",
                         message=f"{code} 委托价必须大于 0", reason=reason, price=price)
            return

        # ---- 行情新鲜度（与 orders._quote_and_band_check 同口径） ----
        age = (ts - quote.as_of).total_seconds()
        if quote.trade_date != trade_date_of(ts):
            self._reject(ts=ts, code=code, side=side, reason_code="quote.stale",
                         message=f"{code} 行情不是今天的（as_of={quote.as_of.isoformat()}）",
                         reason=reason, price=price)
            return
        if not window.is_queued and age > self.config.max_quote_age_seconds:
            self._reject(ts=ts, code=code, side=side, reason_code="quote.stale",
                         message=f"{code} 行情已过期 {age:.0f}s > {self.config.max_quote_age_seconds:.0f}s",
                         reason=reason, price=price)
            return

        # ---- 数量 ----
        qty_reason: str | None = None
        qty = intent.qty
        if side is Side.BUY:
            if qty is None:
                pct = intent.sizing_pct if intent.sizing_pct is not None else self._sizing_pct()
                equity = self._equity()[0]
                if equity is None or equity <= 0:
                    self._reject(ts=ts, code=code, side=side, reason_code="replay.equity_unavailable",
                                 message=f"{code} 账户权益无法估值，不能按比例定仓", reason=reason, price=price)
                    return
                budget = money(equity * Decimal(str(pct)) / Decimal(100))
                raw_qty = int(budget / price)
                qty = _align_lot(code, raw_qty)
                if qty <= 0:
                    self._reject(ts=ts, code=code, side=side, reason_code="replay.qty_too_small",
                                 message=f"{code} 预算 {budget} 不足一手（{lot_rule(code).min_lot} 股 @ {price}）",
                                 reason=reason, price=price)
                    return
            # 可用资金约束：按限价 + 预估费
            while qty > 0 and money(price * qty) + calc_fee(Side.BUY, money(price * qty)).total > self.cash - self.frozen_cash:
                lot = lot_rule(code)
                step = lot.step if qty > lot.min_lot else qty
                qty -= step
            if qty <= 0:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.insufficient_cash",
                             message=f"{code} 可用资金不足以买入一手 @ {price}", reason=reason, price=price)
                return
            ok, msg = validate_buy_qty(code, qty)
            if not ok:
                qty_reason = msg
        else:
            position = self.positions.get(code)
            holding = position.qty_total if position else 0
            sellable = position.sellable_qty if position else 0
            if qty is None:
                qty = sellable
            if qty <= 0 or qty > sellable:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.insufficient_position",
                             message=f"{code} 可卖数量不足（T+1 可卖 {sellable}，持仓 {holding}，委托 {qty}）",
                             reason=reason, price=price, qty=qty)
                return
            ok, msg = validate_sell_qty(code, qty, holding)
            if not ok:
                qty_reason = msg
        if qty is None or qty <= 0:
            self._reject(ts=ts, code=code, side=side, reason_code="risk.bad_qty",
                         message=f"{code} 委托数量必须大于 0", reason=reason, price=price, qty=qty)
            return
        if qty_reason is not None:
            self._reject(ts=ts, code=code, side=side, reason_code="risk.bad_qty",
                         message=f"{code} {qty_reason}", reason=reason, price=price, qty=qty)
            return

        # ---- 价格笼子 + 涨跌停 ----
        book = self.latest_book.get(code)
        book_view = book.book if (book is not None and book.book is not None) else self._empty_book(code, ts)
        gaps = check_price(code, side, price, quote, book_view, skip_cage=window.opening_auction)
        if gaps:
            self._reject(ts=ts, code=code, side=side, reason_code="risk.price_out_of_cage",
                         message=f"{code} 申报价 {price} 超出涨跌停/价格笼子", reason=reason, price=price, qty=qty)
            return

        # ---- 资金 / 持仓 / 账户规则 / mandate ----
        amount = money(price * qty)
        est_fee = ZERO
        if side is Side.BUY:
            est_fee = calc_fee(Side.BUY, amount).total
            available = money(self.cash - self.frozen_cash)
            required = money(amount + est_fee)
            if available < required:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.insufficient_cash",
                             message=f"{code} 可用资金 {available} 不足（需 {required}）",
                             reason=reason, price=price, qty=qty)
                return
            violation = check_account_rules(
                self.config.account_rules,
                side=Side.BUY,
                code=code,
                playbook=self._playbook_for_rules(),
            )
            if violation is not None:
                self._reject(ts=ts, code=code, side=side, reason_code=violation.code,
                             message=violation.message, reason=reason, price=price, qty=qty)
                return
            positions = list(self.positions.values())
            snapshot = equity_snapshot(self.cash, positions)
            if snapshot.unpriced:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.mandate.equity_unpriced",
                             message=f"持仓无法估值（{','.join(snapshot.unpriced)}），mandate 无法核验",
                             reason=reason, price=price, qty=qty)
                return
            if snapshot.equity <= 0:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.mandate.equity_invalid",
                             message="账户权益 <= 0，mandate 无法核验", reason=reason, price=price, qty=qty)
                return
            violations = check_mandate(
                self.config.account_rules.mandate,
                side=Side.BUY,
                code=code,
                order_amount=amount,
                positions=positions,
                snapshot=snapshot,
                day_start_equity=self.day_start_equity,
                orders_today=self.orders_today,
            )
            if violations:
                first = violations[0]
                self._reject(ts=ts, code=code, side=side, reason_code=first.code,
                             message=first.message, reason=reason, price=price, qty=qty)
                return
        else:
            position = self.positions.get(code)
            if position is None or position.sellable_qty < qty:
                self._reject(ts=ts, code=code, side=side, reason_code="risk.insufficient_position",
                             message=f"{code} 可卖数量不足", reason=reason, price=price, qty=qty)
                return

        if self.orders_submitted >= self.config.max_orders:
            self._reject(ts=ts, code=code, side=side, reason_code="replay.max_orders",
                         message=f"回放委托总数达到上限 {self.config.max_orders}，后续意图不再受理",
                         reason=reason, price=price, qty=qty)
            return

        # ---- 入队 + 冻结 ----
        order = ReplayOrder(
            id=self._next_order_id,
            code=code,
            side=side,
            price=price,
            qty=qty,
            est_fee=est_fee,
            reason=reason,
            submitted_at=ts,
        )
        self._next_order_id += 1
        self.orders.append(order)
        self._open.append(order)
        self.orders_submitted += 1
        self.orders_today += 1
        if side is Side.BUY:
            self.frozen_cash = money(self.frozen_cash + money(amount + est_fee))
        else:
            position = self.positions[code]
            position.frozen_qty += qty

    def _sizing_pct(self) -> float:
        params = getattr(self.strategy, "params", None)
        return float(params.sizing_pct) if params is not None else 20.0

    def _playbook_for_rules(self) -> str | None:
        key = getattr(self.strategy, "playbook_key", None)
        return str(key) if key else None

    # ---- 撮合（复用 trading.domain.matching） ----

    def _match_open_orders(self, day: ReplayDay, now: datetime) -> None:
        window = order_window(now)
        if window.opening_auction or window.close_cancel_locked or not window.can_match:
            return
        if trade_date_of(now) != day.trade_date:
            return
        if not self._open:
            return
        for order in list(self._open):
            if order.status.is_open:
                self._match_order(order, day, now)
        self._open = [o for o in self._open if o.status.is_open]

    def _release_freeze(self, order: ReplayOrder) -> None:
        """委托失效（收盘废单）时释放剩余冻结（与撤单退冻结同口径）。"""
        if order.side is Side.BUY:
            self.frozen_cash = money(max(ZERO, self.frozen_cash - order.frozen_remaining()))
        else:
            pos = self.positions.get(order.code)
            if pos is not None:
                pos.frozen_qty = max(0, pos.frozen_qty - order.remaining_qty)

    def _match_order(self, order: ReplayOrder, day: ReplayDay, now: datetime) -> None:
        code = order.code
        fq = self.latest_quote.get(code)
        if fq is None or fq.price is None or fq.price <= 0:
            self._note_gap(order, code, "quote.missing", now)
            return
        fb = self.latest_book.get(code)
        if fb is None or fb.book is None:
            self._note_gap(order, code, "book.missing", now)
            return
        book = fb.book
        gap = book_gap(book, now=now, max_age_seconds=self.config.max_book_age_seconds)
        if gap is not None:
            self._note_gap(order, code, gap, now)
            return
        quote, qgap = self._build_quote(day, code)
        if quote is None:
            self._note_gap(order, code, qgap or "quote.missing", now)
            return
        inst = day.instruments.get(code)
        if inst is None:
            self._note_gap(order, code, "stock.not_found", now)
            return
        state = QueueState(
            queue_ahead=order.queue_ahead,
            ref_volume=order.queue_ref_volume,
            ref_seal=order.queue_ref_seal,
            queued_at=order.queue_queued_at,
        )
        position = self.positions.get(code)
        if order.side is Side.BUY:
            cash_for_order = money(self.cash - self.frozen_cash + order.frozen_remaining())
            qty_for_order = order.remaining_qty
        else:
            cash_for_order = None
            qty_for_order = min(
                order.remaining_qty,
                position.frozen_qty if position else 0,
                position.qty_available if position else 0,
            )
        plan = plan_order_fills(
            side=order.side,
            limit_price=order.price,
            remaining_qty=order.remaining_qty,
            book=book,
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
            state=state,
            let_ratio=self.config.let_ratio,
            volume_now=fq.volume,
            prior_amount=order.filled_amount,
            cash_for_order=cash_for_order,
            qty_for_order=qty_for_order,
            queue_enabled=self.config.queue_enabled,
            fill_probability=None,
            order_key=str(order.id),
            now=now,
        )
        order.queue_ahead = plan.state.queue_ahead
        order.queue_ref_volume = plan.state.ref_volume
        order.queue_ref_seal = plan.state.ref_seal
        order.queue_queued_at = plan.state.queued_at
        if not plan.plan.fills:
            skip_gap = next((g for g in plan.plan.gaps if g != "slippage"), None)
            if skip_gap is not None:
                self._note_gap(order, code, skip_gap, now)
            elif not getattr(plan, "progressed", False):
                self._note_gap(order, code, "book.no_fill_in_limit", now)
            elif plan.progressed:
                order.last_gap = None
            return
        order.last_gap = None
        self._settle(order, plan, now, day, quote)

    def _settle(self, order: ReplayOrder, plan: Any, now: datetime, day: ReplayDay, quote: QuoteView) -> None:
        code = order.code
        side = order.side
        benchmark = plan.plan.benchmark
        prior_amount = order.filled_amount
        for fill in plan.plan.fills:
            fee = fee_delta(side, prior_amount, fill.amount)
            amount = money(fill.amount)
            if side is Side.BUY:
                cost = money(amount + fee.total)
                if self.cash < cost:
                    self._note_gap(order, code, "risk.cash", now)
                    break
                self.cash = money(self.cash - cost)
                unfreeze = order.frozen_target(order.filled_qty) - order.frozen_target(order.filled_qty + fill.qty)
                self.frozen_cash = money(max(ZERO, self.frozen_cash - unfreeze))
                pos = self.positions.get(code)
                if pos is None:
                    pos = Position(account_id=0, code=code)
                    self.positions[code] = pos
                was_flat = pos.qty_total == 0
                new_qty = pos.qty_total + fill.qty
                pos.cost_price = ((pos.cost_price * pos.qty_total + amount + fee.total) / new_qty).quantize(
                    Decimal("0.0001")
                )
                pos.qty_total = new_qty
                pos.last_price = fill.price
                if was_flat:
                    self.entry_ts[code] = now
                    self.entry_reason[code] = order.reason
                    self.entry_regime[code] = self._current_regime
                self.entry_fees[code] = self.entry_fees.get(code, ZERO) + fee.total
            else:
                pos = self.positions.get(code)
                if pos is None or pos.frozen_qty < fill.qty or pos.qty_available < fill.qty:
                    self._note_gap(order, code, "risk.available", now)
                    break
                proceeds = money(amount - fee.total)
                self.cash = money(self.cash + proceeds)
                qty_before = pos.qty_total
                pos.qty_total -= fill.qty
                pos.qty_available -= fill.qty
                pos.frozen_qty = max(0, pos.frozen_qty - fill.qty)
                pos.last_price = fill.price
                self.sold_today.add(code)
                entry_fee_part = (
                    money(self.entry_fees.get(code, ZERO) * Decimal(fill.qty) / Decimal(qty_before))
                    if qty_before > 0
                    else ZERO
                )
                self.entry_fees[code] = self.entry_fees.get(code, ZERO) - entry_fee_part
                entry_price = pos.cost_price
                cost_basis = money(entry_price * fill.qty)
                pnl = money(amount - fee.total - cost_basis)
                self.realized_pnl = money(self.realized_pnl + pnl)
                if pos.qty_total <= 0:
                    pos.qty_total = 0
                    pos.qty_available = 0
                    pos.cost_price = Decimal("0.0000")
                    entry_ts = self.entry_ts.pop(code, None)
                    entry_reason = self.entry_reason.pop(code, "entry")
                    entry_regime = self.entry_regime.pop(code, None)
                    holding_minutes = (now - entry_ts).total_seconds() / 60 if entry_ts else 0.0
                    self.closed_trades.append(
                        ClosedTrade(
                            code=code,
                            board=board_of(code).value,
                            qty=fill.qty,
                            entry_ts=entry_ts,
                            exit_ts=now,
                            entry_price=entry_price,
                            exit_price=fill.price,
                            entry_amount=cost_basis,
                            exit_amount=amount,
                            pnl=pnl,
                            return_pct=float(pnl / cost_basis) if cost_basis > 0 else 0.0,
                            fees=money(entry_fee_part + fee.total),
                            holding_minutes=round(holding_minutes, 3),
                            entry_reason=entry_reason,
                            exit_reason=order.reason,
                            entry_session=session_bucket(entry_ts or now),
                            entry_regime=entry_regime,
                        )
                    )
                    self.entry_fees[code] = ZERO
            order.filled_qty += fill.qty
            order.filled_amount = money(prior_amount + amount)
            prior_amount = order.filled_amount
            order.fees_total = money(order.fees_total + fee.total)
            self.fees_total = money(self.fees_total + fee.total)
            self.traded_amount = money(self.traded_amount + amount)
            # 滑点（相对撮合时可见盘口基准）
            slip_bps: float | None = None
            if benchmark is not None and benchmark > 0:
                sign = 1 if side is Side.BUY else -1
                slip_bps = float((fill.price - benchmark) / benchmark * 10000 * sign)
                self.slippage_cost = money(self.slippage_cost + money((fill.price - benchmark) * fill.qty * sign))
                self.slippage_qty += fill.qty
                self.slippage_bps_weighted += slip_bps * fill.qty
            self.fills.append(
                ReplayFill(
                    order_id=order.id,
                    code=code,
                    side=side,
                    ts=now,
                    price=fill.price,
                    qty=fill.qty,
                    amount=amount,
                    fee_total=fee.total,
                    fee_commission=fee.commission,
                    fee_stamp_tax=fee.stamp_tax,
                    fee_transfer_fee=fee.transfer_fee,
                    benchmark=benchmark,
                    slippage_bps=round(slip_bps, 4) if slip_bps is not None else None,
                    level=fill.level,
                    reason=order.reason,
                )
            )
        if order.filled_qty >= order.qty:
            order.enter_terminal(OrderStatus.FILLED, at=now)
        elif order.filled_qty > 0:
            order.status = OrderStatus.PARTIAL

    # ---- 汇总 ----

    def _data_quality(self) -> dict[str, Any]:
        total = len(self.universe) * len(self.days)
        with_frames = sum(d["codes_with_frames"] for d in self.daily)
        with_book = sum(d["codes_with_book"] for d in self.daily)
        with_frames = min(with_frames, total) if total else 0
        with_book = min(with_book, total) if total else 0
        missing_frames = max(0, total - with_frames)
        missing_book = max(0, total - with_book)
        return {
            "symbol_days_total": total,
            "symbol_days_with_frames": with_frames,
            "symbol_days_with_book": with_book,
            "symbol_days_missing_frames": missing_frames,
            "symbol_days_missing_book": missing_book,
            "missing_frame_ratio": _ratio(missing_frames / total) if total else None,
            "missing_book_ratio": _ratio(missing_book / total) if total else None,
            "missing_data_ratio": _ratio((missing_frames + missing_book) / (2 * total)) if total else None,
            "frame_count": self.frame_count,
            "tick_count": self.tick_count,
            "book_count": self.book_count,
            "frames_without_price": self.frames_without_price,
            "ignored_off_day_frames": self.ignored_off_day,
            "symbols_requested": len(self.universe),
            "trading_days": len(self.days),
        }

    def _summary(self) -> dict[str, Any]:
        dq = self._data_quality()
        final_equity_raw, unpriced, _snap = self._equity()
        initial = money(self.config.initial_capital)
        final_equity = final_equity_raw if final_equity_raw is not None else self.cash
        total_return = float((final_equity - initial) / initial) if initial > 0 else None

        # 最大回撤（日终权益序列，起始含初始资金）
        peak = initial
        mdd = ZERO
        for d in self.daily:
            eq_str = d["end_equity"]
            if eq_str is None:
                continue
            eq = Decimal(eq_str)
            peak = max(peak, eq)
            if peak > 0:
                dd = (peak - eq) / peak
                mdd = max(mdd, dd)
        day_equities = [Decimal(d["end_equity"]) for d in self.daily if d["end_equity"] is not None]
        avg_equity = (sum(day_equities, ZERO) / Decimal(len(day_equities))) if day_equities else initial
        exposures = [Decimal(str(d["exposure_ratio"])) for d in self.daily if d["exposure_ratio"] is not None]
        avg_exposure = (sum(exposures, ZERO) / Decimal(len(exposures))) if exposures else None
        flat_days = sum(1 for d in self.daily if d["position_value"] in (None, "0.00"))
        flat_ratio = flat_days / len(self.daily) if self.daily else None

        trades = self.closed_trades
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl < 0]
        gross_profit = sum((t.pnl for t in wins), ZERO)
        gross_loss = -sum((t.pnl for t in losses), ZERO)
        win_rate = (len(wins) / len(trades)) if trades else None
        # 无盈利单时盈亏比无定义（不能输出 0 误导成"极差盈亏比"），与无亏损单一致留空
        pl_ratio = float(gross_profit / gross_loss) if wins and gross_loss > 0 else None
        expectancy = float(sum((t.pnl for t in trades), ZERO) / Decimal(len(trades))) if trades else None
        avg_return = (sum(t.return_pct for t in trades) / len(trades)) if trades else None

        orders_filled = sum(1 for o in self.orders if o.status is OrderStatus.FILLED)
        orders_expired = sum(1 for o in self.orders if o.status is OrderStatus.EXPIRED)
        partial_expired = sum(1 for o in self.orders if o.status is OrderStatus.EXPIRED and o.filled_qty > 0)
        fill_rate = (orders_filled / self.orders_submitted) if self.orders_submitted else None
        turnover = float(self.traded_amount / avg_equity) if avg_equity > 0 else None
        slippage_bps_avg = (self.slippage_bps_weighted / self.slippage_qty) if self.slippage_qty > 0 else None
        t1_blocks = self.t1_blocks

        # 浮动盈亏（成本价含买入费用）
        unrealized: Decimal | None = None
        if not unpriced:
            unrealized = money(
                sum(((p.last_price - p.cost_price) * p.qty_total for p in self.positions.values() if p.qty_total > 0), ZERO)
            )

        missing_ratio = dq["missing_data_ratio"]
        warnings: list[dict[str, str]] = []
        synthetic = bool(getattr(self.strategy, "synthetic", False))
        if synthetic:
            warnings.append({
                "code": "synthetic_input",
                "message": "合成/固定 fixture 场景，仅用于验证回放与撮合口径，不代表策略长期绩效",
            })
        if len(trades) == 0:
            warnings.append({"code": "no_trades", "message": "无平仓交易，胜率/盈亏比/期望不可评估"})
        elif len(trades) < MIN_CONCLUSION_TRADES:
            warnings.append({
                "code": "sample_insufficient",
                "message": f"平仓样本 {len(trades)} 笔 < {MIN_CONCLUSION_TRADES} 笔，不能作为结论",
            })
        if missing_ratio is not None and missing_ratio > MAX_MISSING_FOR_CONCLUSION:
            warnings.append({
                "code": "coverage_low",
                "message": f"数据缺失占比 {missing_ratio:.0%} > {MAX_MISSING_FOR_CONCLUSION:.0%}，覆盖不足不能作为结论",
            })
        elif missing_ratio is not None and missing_ratio > COVERAGE_WARN_RATIO:
            warnings.append({
                "code": "coverage_partial",
                "message": f"数据缺失占比 {missing_ratio:.0%}，结论需谨慎",
            })
        if len(self.days) < 5:
            warnings.append({
                "code": "history_short",
                "message": f"回放仅 {len(self.days)} 个交易日，不足以评估跨日稳定性",
            })
        if wins and not losses:
            warnings.append({
                "code": "no_losses",
                "message": "样本无亏损交易，盈亏比不可计算",
            })
        if unpriced:
            warnings.append({
                "code": "open_positions_unvalued",
                "message": f"收盘持仓无法估值（缺最新价/昨收）：{','.join(unpriced)}",
            })
        if not any(t.entry_regime is not None for t in trades):
            warnings.append({
                "code": "market_phase_unavailable",
                "message": "未提供市场阶段标注（config.market_regimes / day.regime），市场阶段拆分不可用",
            })

        conclusion_allowed = (
            not synthetic
            and len(trades) >= MIN_CONCLUSION_TRADES
            and (missing_ratio is not None and missing_ratio <= MAX_MISSING_FOR_CONCLUSION)
            and len(self.days) >= MIN_CONSECUTIVE_DAYS_FOR_CONCLUSION
        )
        if not conclusion_allowed:
            reasons = []
            if synthetic:
                reasons.append("合成场景")
            if len(trades) < MIN_CONCLUSION_TRADES:
                reasons.append(f"样本 {len(trades)} 笔 < {MIN_CONCLUSION_TRADES}")
            if missing_ratio is None or missing_ratio > MAX_MISSING_FOR_CONCLUSION:
                reasons.append("数据覆盖不足")
            if len(self.days) < MIN_CONSECUTIVE_DAYS_FOR_CONCLUSION:
                reasons.append("交易日不足")
            conclusion_note = "不可作为结论：" + "；".join(reasons)
        else:
            conclusion_note = "样本/覆盖/交易日达到最低门槛；仍需结合样本外与市场阶段判断"

        return {
            "initial_capital": _dec(initial),
            "final_equity": _dec(final_equity),
            "total_return": _ratio(total_return),
            "realized_pnl": _dec(self.realized_pnl),
            "unrealized_pnl": _dec(unrealized),
            "max_drawdown": _ratio(mdd),
            "trading_days": len(self.days),
            "orders_submitted": self.orders_submitted,
            "orders_filled": orders_filled,
            "orders_expired": orders_expired,
            "partial_filled_expired": partial_expired,
            "fill_rate": _ratio(fill_rate),
            "fills": len(self.fills),
            "closed_trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": _ratio(win_rate),
            "profit_loss_ratio": _ratio(pl_ratio),
            "expectancy": _ratio(expectancy, 4),
            "avg_return": _ratio(avg_return),
            "gross_profit": _dec(money(gross_profit)),
            "gross_loss": _dec(money(gross_loss)),
            "fees_total": _dec(self.fees_total),
            "slippage_cost": _dec(self.slippage_cost),
            "slippage_bps_avg": round(slippage_bps_avg, 4) if slippage_bps_avg is not None else None,
            "turnover_ratio": _ratio(turnover),
            "avg_exposure": _ratio(avg_exposure),
            "flat_days": flat_days,
            "flat_day_ratio": _ratio(flat_ratio),
            "rejections": self.rejections_total,
            "rejection_counts": dict(sorted(self.rejection_counts.items())),
            "t1_blocks": t1_blocks,
            "missing_data_ratio": _ratio(missing_ratio),
            "warnings": warnings,
            "conclusion_allowed": conclusion_allowed,
            "conclusion_note": conclusion_note,
        }

    def _trade_metrics(self, trades: Sequence[ClosedTrade]) -> dict[str, Any]:
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl < 0]
        gross_profit = sum((t.pnl for t in wins), ZERO)
        gross_loss = -sum((t.pnl for t in losses), ZERO)
        out: dict[str, Any] = {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": _ratio(len(wins) / len(trades)) if trades else None,
            "profit_loss_ratio": (
                _ratio(gross_profit / gross_loss) if wins and gross_loss > 0 else None
            ),
            "expectancy": _ratio(sum((t.pnl for t in trades), ZERO) / Decimal(len(trades)), 4) if trades else None,
            "avg_return": _ratio(sum(t.return_pct for t in trades) / len(trades)) if trades else None,
            "pnl": _dec(money(sum((t.pnl for t in trades), ZERO))),
            "fees": _dec(money(sum((t.fees for t in trades), ZERO))),
        }
        if trades and len(trades) < MIN_BREAKDOWN_TRADES:
            out["insufficient_sample"] = True
            out["warning"] = f"分组样本 {len(trades)} 笔 < {MIN_BREAKDOWN_TRADES} 笔，不足以单独下结论"
        else:
            out["insufficient_sample"] = False
        return out

    def _breakdowns(self) -> dict[str, Any]:
        trades = self.closed_trades
        boards: dict[str, list[ClosedTrade]] = {}
        sessions: dict[str, list[ClosedTrade]] = {}
        regimes: dict[str, list[ClosedTrade]] = {}
        for t in trades:
            boards.setdefault(t.board, []).append(t)
            sessions.setdefault(t.entry_session, []).append(t)
            if t.entry_regime is not None:
                regimes.setdefault(t.entry_regime, []).append(t)
        by_regime: dict[str, Any] = {
            "available": bool(regimes),
            "min_samples": MIN_BREAKDOWN_TRADES,
            "groups": {k: self._trade_metrics(v) for k, v in sorted(regimes.items())},
        }
        if not regimes:
            by_regime["gap"] = "market_phase_unavailable"
            by_regime["note"] = "需要在回放日上提供 regime（fixture）或 config.market_regimes（日期→阶段标签）"
        return {
            "by_board": {
                "available": bool(boards),
                "min_samples": MIN_BREAKDOWN_TRADES,
                "groups": {k: self._trade_metrics(v) for k, v in sorted(boards.items())},
            },
            "by_session": {
                "available": bool(sessions),
                "min_samples": MIN_BREAKDOWN_TRADES,
                "group_by": "entry_fill_time",
                "groups": {k: self._trade_metrics(v) for k, v in sorted(sessions.items())},
            },
            "by_market_phase": by_regime,
        }

    def _input_payload(self) -> dict[str, Any]:
        days = [d.trade_date.isoformat() for d in self.days]
        payload: dict[str, Any] = {
            "source": self.source,
            "snapshot_id": self.snapshot_id,
            "data_fingerprint": self.fingerprint,
            "data_method": self.data_method,
            "start_date": days[0] if days else None,
            "end_date": days[-1] if days else None,
            "trade_dates": days,
            "granularity": (
                "event_time_frames(quote_tick+5level_book+kline_minute_5m_fallback)"
                if "kline_minute" in self.source_names
                else "event_time_frames(quote_tick+5level_book)"
            ),
            "sources": sorted(self.source_names),
            "ingested_at_range": [_iso(self.ingested_min), _iso(self.ingested_max)],
            "symbols": list(self.universe),
            "frame_count": self.frame_count,
            "synthetic": bool(getattr(self.strategy, "synthetic", False)),
        }
        # 规则策略元数据（其他策略不输出这些键，保持既有 payload 不变）。
        for key in ("spec_hash", "feature_catalog_version", "dsl_version"):
            value = getattr(self.strategy, key, None)
            if value is not None:
                payload[key] = value
        if payload.get("spec_hash") is not None:
            payload["engine_version"] = ENGINE_VERSION
        return payload

    def _strategy_payload(self) -> dict[str, Any]:
        strategy = self.strategy
        return {
            "kind": getattr(strategy, "kind", "custom"),
            "name": getattr(strategy, "name", type(strategy).__name__),
            "playbook_key": getattr(strategy, "playbook_key", None),
            "params": strategy.params.to_payload() if hasattr(strategy, "params") else None,
            "unsupported_template_keys": list(getattr(strategy, "unsupported_template_keys", ())),
            "synthetic": bool(getattr(strategy, "synthetic", False)),
        }

    def _config_payload(self) -> dict[str, Any]:
        c = self.config
        rules = c.account_rules
        return {
            "initial_capital": _dec(c.initial_capital),
            "max_book_age_seconds": c.max_book_age_seconds,
            "max_quote_age_seconds": c.max_quote_age_seconds,
            "decision_lag_seconds": c.decision_lag_seconds,
            "let_ratio": c.let_ratio,
            "queue_enabled": c.queue_enabled,
            "max_orders": c.max_orders,
            "account_rules": {
                "allowed_boards": sorted(b.value for b in rules.allowed_boards),
                "allowed_playbooks": list(rules.allowed_playbooks),
                "forbidden": list(rules.forbidden),
                "mandate": {
                    "max_position_pct": str(rules.mandate.max_position_pct),
                    "max_gross_pct": str(rules.mandate.max_gross_pct),
                    "max_daily_loss_pct": str(rules.mandate.max_daily_loss_pct),
                    "max_trades_per_day": rules.mandate.max_trades_per_day,
                },
            },
            "market_regimes": {d.isoformat(): label for d, label in sorted(c.market_regimes.items())},
        }

    def _trade_payload(self, t: ClosedTrade) -> dict[str, Any]:
        return {
            "code": t.code,
            "board": t.board,
            "qty": t.qty,
            "entry_ts": _iso(t.entry_ts),
            "exit_ts": _iso(t.exit_ts),
            "entry_price": _dec4(t.entry_price),
            "exit_price": _dec(t.exit_price),
            "entry_amount": _dec(t.entry_amount),
            "exit_amount": _dec(t.exit_amount),
            "pnl": _dec(t.pnl),
            "return_pct": _ratio(t.return_pct),
            "fees": _dec(t.fees),
            "holding_minutes": t.holding_minutes,
            "entry_reason": t.entry_reason,
            "exit_reason": t.exit_reason,
            "entry_session": t.entry_session,
            "entry_regime": t.entry_regime,
        }

    def _fill_payload(self, f: ReplayFill) -> dict[str, Any]:
        return {
            "order_id": f.order_id,
            "code": f.code,
            "side": f.side.value,
            "ts": _iso(f.ts),
            "price": _dec(f.price),
            "qty": f.qty,
            "amount": _dec(f.amount),
            "fee_total": _dec(f.fee_total),
            "fee_commission": _dec(f.fee_commission),
            "fee_stamp_tax": _dec(f.fee_stamp_tax),
            "fee_transfer_fee": _dec(f.fee_transfer_fee),
            "benchmark": _price(f.benchmark),
            "slippage_bps": f.slippage_bps,
            "level": f.level,
            "reason": f.reason,
        }

    def _order_payload(self, o: ReplayOrder) -> dict[str, Any]:
        return {
            "id": o.id,
            "code": o.code,
            "side": o.side.value,
            "price": _dec(o.price),
            "qty": o.qty,
            "filled_qty": o.filled_qty,
            "filled_amount": _dec(o.filled_amount),
            "avg_fill_price": _dec(o.avg_fill_price),
            "est_fee": _dec(o.est_fee),
            "fees_total": _dec(o.fees_total),
            "status": o.status.value,
            "reason": o.reason,
            "submitted_at": _iso(o.submitted_at),
            "completed_at": _iso(o.completed_at),
        }

    def _rejection_payload(self, r: ReplayRejection) -> dict[str, Any]:
        return {
            "ts": _iso(r.ts),
            "code": r.code,
            "side": r.side.value,
            "reason_code": r.reason_code,
            "message": r.message,
            "reason": r.reason,
            "price": _dec(r.price),
            "qty": r.qty,
        }


def _align_lot(code: str, raw_qty: int) -> int:
    """按板块申报单位向下取整（不做小数股）。"""
    if raw_qty <= 0:
        return 0
    rule = lot_rule(code)
    if raw_qty < rule.min_lot:
        return 0
    return rule.min_lot + ((raw_qty - rule.min_lot) // rule.step) * rule.step


def run_intraday_replay(
    days: Sequence[ReplayDay],
    strategy: ReplayStrategy,
    config: ReplayConfig,
    *,
    source: str = "unspecified",
    snapshot_id: str | None = None,
    data_method: str = "db",
) -> dict[str, Any]:
    """执行确定性回放，返回可 JSON 化的完整结果字典。

    纯函数：不读数据库、不读时钟、不随机；同一输入重复调用结果一致。
    `source`/`snapshot_id`/`data_method` 只写进 `input` 用于追溯。
    """
    engine = _Engine(
        days,
        strategy,
        config,
        source=source,
        snapshot_id=snapshot_id,
        data_method=data_method,
    )
    return engine.run()
