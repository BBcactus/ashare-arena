"""Agent 交易规则：把复盘教训沉淀成**确定性**的委托前硬约束（片 B）。

与 `account_rules.py` 的分工：

- `account_rules` 是 **owner / 平台** 给账户定的边界（mandate、板块白名单、打法白名单）；
- 本模块是 **agent 自己** 从复盘里总结出来的交易纪律（单票仓位、不追涨停、板块禁买、
  止损线、日频上限）。规则只归创建它的 agent，不跨 agent 生效。

三条口径：

1. **只做结构化规则**：类型 + 参数，检查是纯函数。自然语言规则要 LLM 判命中，
   不可复现、不可测，做不成「硬约束」。
2. **只拦 BUY（唯一例外是 `min_sell_amount`）**：默认所有规则只作用于买入委托，
   卖出永远放行——否则 agent 被自己的规则锁在裸仓里，风控方向反了。
   `min_sell_amount` 是唯一只作用于 SELL 的规则（防碎单卖出），对其他方向的委托放行；
   没有任何规则会同时拦买入和卖出。
3. **不碰撮合**：检查发生在 `place_order` / `replace_order` 建委托之前，拒单不入队；
   规则本身不改变撮合、账务与风控（mandate / 熔断）的任何行为。
4. **时间只用注入时钟**：`buy_time_window` 读 `RuleContext.now`（由应用层用 `now_cn()` /
   调用方传入的 `now` 装配），领域层不调用 `datetime.now()`，也不按机器本地时区判。

规则的归属与持久化见 `docs/data-model.md` 的 `trade_rule` 表；参数校验与拒单原因都在
本模块，`application/rules.py` 只做仓储编排，`place_order` 只调用 `evaluate_rules`。
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn
from app.shared.kernel.trading_rules import MARKET_LABELS, Board, Side, board_of

ZERO = Decimal(0)
_CENT = Decimal("0.01")
#: 金额类参数上限（元）：足够覆盖任何模拟盘单笔委托，同时挡住明显写错的量级（如把分写成元×10000）。
MONEY_THRESHOLD_MAX = Decimal(100000000)
_HHMM_PATTERN = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")

CODE_INVALID_PARAMS = "rule.invalid_params"
CODE_UNKNOWN_TYPE = "rule.unknown_type"

#: 每个 agent 最多几条规则（防止把规则表当日志写，也保证下单前检查是常数级）。
MAX_RULES_PER_AGENT = 20


class RuleType(StrEnum):
    """预定义结构化规则类型。新增类型必须同时给参数校验、检查实现与 `rule_catalog`。"""

    MAX_POSITION_PCT = "max_position_pct"
    NO_BUY_AFTER_LIMIT_UP = "no_buy_after_limit_up"
    FORBID_BOARD_BUY = "forbid_board_buy"
    STOP_LOSS = "stop_loss"
    MAX_ORDERS_PER_DAY = "max_orders_per_day"
    #: 近 N 个已结束交易日至少 min_times 次收盘涨停是买入的必要条件：
    #: hit 才放行；完整无命中拒绝（不符合必要条件）；资料不足待核实并拒买。
    REQUIRE_LIMIT_UP_WITHIN = "require_limit_up_within"
    #: 单笔买入委托金额下限（元，按限价×数量）。
    MIN_ORDER_AMOUNT = "min_order_amount"
    #: 允许买入的北京时间时间窗（HH:MM，同日闭区间）。
    BUY_TIME_WINDOW = "buy_time_window"
    #: 唯一作用于 SELL 的规则：单笔卖出委托金额下限（元，按限价×数量）。
    MIN_SELL_AMOUNT = "min_sell_amount"


#: 规则展示名（`rule_catalog` 与拒单原因共用，避免两处各写一份中文）。
RULE_LABELS: dict[RuleType, str] = {
    RuleType.MAX_POSITION_PCT: "单票仓位上限",
    RuleType.NO_BUY_AFTER_LIMIT_UP: "涨停后禁买",
    RuleType.FORBID_BOARD_BUY: "板块禁买",
    RuleType.STOP_LOSS: "止损线",
    RuleType.MAX_ORDERS_PER_DAY: "日频上限",
    RuleType.REQUIRE_LIMIT_UP_WITHIN: "近N日收盘涨停必要条件",
    RuleType.MIN_ORDER_AMOUNT: "单笔买入金额下限",
    RuleType.BUY_TIME_WINDOW: "买入时间窗",
    RuleType.MIN_SELL_AMOUNT: "单笔卖出金额下限",
}

#: 规则 → 允许的参数键（未知键直接拒：传错名字静默忽略等于规则没生效）。
ALLOWED_PARAMS: dict[RuleType, frozenset[str]] = {
    RuleType.MAX_POSITION_PCT: frozenset({"max_pct"}),
    RuleType.NO_BUY_AFTER_LIMIT_UP: frozenset(),
    RuleType.FORBID_BOARD_BUY: frozenset({"boards"}),
    RuleType.STOP_LOSS: frozenset({"pct"}),
    RuleType.MAX_ORDERS_PER_DAY: frozenset({"max_orders"}),
    RuleType.REQUIRE_LIMIT_UP_WITHIN: frozenset({"days", "min_times", "account_ids"}),
    RuleType.MIN_ORDER_AMOUNT: frozenset({"min_amount"}),
    RuleType.BUY_TIME_WINDOW: frozenset({"start", "end"}),
    RuleType.MIN_SELL_AMOUNT: frozenset({"min_amount"}),
}

#: 规则 → 唯一作用的委托方向。除 `MIN_SELL_AMOUNT` 只拦 SELL 外，其余全部只拦 BUY。
#: 这是方向隔离的唯一事实来源：检查器不看别的方向，应用层也按它提前剪枝。
RULE_SIDES: dict[RuleType, Side] = {
    RuleType.MAX_POSITION_PCT: Side.BUY,
    RuleType.NO_BUY_AFTER_LIMIT_UP: Side.BUY,
    RuleType.FORBID_BOARD_BUY: Side.BUY,
    RuleType.STOP_LOSS: Side.BUY,
    RuleType.MAX_ORDERS_PER_DAY: Side.BUY,
    RuleType.REQUIRE_LIMIT_UP_WITHIN: Side.BUY,
    RuleType.MIN_ORDER_AMOUNT: Side.BUY,
    RuleType.BUY_TIME_WINDOW: Side.BUY,
    RuleType.MIN_SELL_AMOUNT: Side.SELL,
}


def rule_side(rule_type: RuleType) -> Side | None:
    """该规则类型作用于哪个委托方向；未知类型返回 None（不拦任何方向）。"""
    return RULE_SIDES.get(rule_type)

#: 近 N 日窗口的上下界（与 analysis 评估器 `MAX_WINDOW_DAYS` 同口径；不在这里 import 别域，
#: 由测试钉住两边一致）。
LIMIT_UP_WITHIN_MIN_DAYS = 1
LIMIT_UP_WITHIN_MAX_DAYS = 250
LIMIT_UP_WITHIN_DEFAULT_DAYS = 60
LIMIT_UP_WITHIN_MAX_TIMES = 20
LIMIT_UP_WITHIN_MAX_ACCOUNTS = 50


def _decimal(value: Any, *, field_name: str) -> Decimal:
    """JSON 数值 → Decimal；bool / 非有限数 / 字符串一律拒（不做隐式转换）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise InvalidArgument(
            f"{field_name} 必须是数字，收到 {value!r}（{type(value).__name__}）",
            code=CODE_INVALID_PARAMS,
        )
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise InvalidArgument(
            f"{field_name} 不是合法数字：{value!r}", code=CODE_INVALID_PARAMS
        ) from None
    if not number.is_finite():
        raise InvalidArgument(f"{field_name} 必须是有限数，收到 {value!r}", code=CODE_INVALID_PARAMS)
    return number


def _positive_number(value: Any, *, field_name: str, upper: Decimal) -> float:
    number = _decimal(value, field_name=field_name)
    if number <= 0 or number > upper:
        raise InvalidArgument(
            f"{field_name} 必须在 (0, {upper}] 之间，收到 {value!r}", code=CODE_INVALID_PARAMS
        )
    # JSONB 不存 Decimal；float 足够（参数是阈值，不做账务计算），检查时再转回 Decimal。
    return float(number)


def _money_threshold(value: Any, *, field_name: str) -> float:
    """金额阈值参数（元）：有限数字、>0 且 ≤ 1 亿、最多两位小数（分）。

    校验与落库都用分精度的数值；检查时 `Decimal(str(...))` 还原。金额阈值不要传字符串，
    也拒绝 `1.234` 这种比分更细的写法（否则阈值和按分取整的委托金额永远对不齐）。
    """
    if value is None:
        raise InvalidArgument(
            f"{field_name} 必填：大于 0 且不超过 {MONEY_THRESHOLD_MAX} 的金额（元，最多两位小数）",
            code=CODE_INVALID_PARAMS,
        )
    number = _decimal(value, field_name=field_name)
    if number <= 0 or number > MONEY_THRESHOLD_MAX:
        raise InvalidArgument(
            f"{field_name} 必须在 (0, {MONEY_THRESHOLD_MAX}] 之间（元），收到 {value!r}",
            code=CODE_INVALID_PARAMS,
        )
    quantized = number.quantize(_CENT)
    if number != quantized:
        raise InvalidArgument(
            f"{field_name} 最多两位小数（到分），收到 {value!r}",
            code=CODE_INVALID_PARAMS,
        )
    return float(quantized)


def _normalize_hhmm(value: Any, *, field_name: str) -> str:
    """HH:MM（北京时间，24 小时制）参数：严格两位小时/两位分钟，不合法直接拒。"""
    if not isinstance(value, str):
        raise InvalidArgument(
            f"{field_name} 必须是 HH:MM 字符串（如 \"09:30\"），收到 {value!r}",
            code=CODE_INVALID_PARAMS,
        )
    token = value.strip()
    if not _HHMM_PATTERN.fullmatch(token):
        raise InvalidArgument(
            f"{field_name} 必须是 HH:MM（北京时间，00:00–23:59；两位小时两位分钟），收到 {value!r}",
            code=CODE_INVALID_PARAMS,
        )
    return token


def _hhmm_minutes(token: str) -> int:
    return int(token[:2]) * 60 + int(token[3:])


def _normalize_boards(value: Any) -> list[str]:
    """板块参数归一成枚举值列表。接受 `["gem", "创业板"]` 两种写法，去重后按声明顺序。"""
    if isinstance(value, str) or not isinstance(value, Iterable) or isinstance(value, (bytes, dict)):
        raise InvalidArgument(
            "boards 必须是板块数组，例如 [\"gem\", \"star\"]（也接受中文：创业板/科创板）",
            code=CODE_INVALID_PARAMS,
        )
    chosen: set[Board] = set()
    for item in value:
        if not isinstance(item, str):
            raise InvalidArgument(
                f"boards 元素必须是字符串，收到 {item!r}", code=CODE_INVALID_PARAMS
            )
        token = item.strip()
        if not token:
            raise InvalidArgument("boards 不能包含空字符串", code=CODE_INVALID_PARAMS)
        board = next(
            (b for b in Board if token.lower() == b.value or token == MARKET_LABELS[b]), None
        )
        if board is None:
            allowed = "、".join(f"{b.value}({MARKET_LABELS[b]})" for b in Board)
            raise InvalidArgument(
                f"未知板块 {item!r}（可选：{allowed}）", code=CODE_INVALID_PARAMS
            )
        chosen.add(board)
    if not chosen:
        raise InvalidArgument("boards 不能是空数组（要禁买至少给一个板块）", code=CODE_INVALID_PARAMS)
    return [b.value for b in Board if b in chosen]


def _bounded_int(
    value: Any, *, field_name: str, lower: int, upper: int, default: int
) -> int:
    """缺省用 default；给了就必须是范围内的整数（bool/小数/字符串都拒）。"""
    if value is None:
        return default
    number = _decimal(value, field_name=field_name)
    if number != number.to_integral_value() or not (lower <= number <= upper):
        raise InvalidArgument(
            f"{field_name} 必须是 {lower}..{upper} 的整数，收到 {value!r}",
            code=CODE_INVALID_PARAMS,
        )
    return int(number)


def _normalize_account_ids(value: Any) -> list[str]:
    """必填账户范围：至少绑定一个当前账户，禁止空范围变成"全部账户"的全局规则。"""
    if value is None or isinstance(value, (str, bytes, dict)) or not isinstance(value, Iterable):
        raise InvalidArgument(
            "account_ids 必须是非空账户 id 数组（明确限定这条规则作用到哪些绑定账户）",
            code=CODE_INVALID_PARAMS,
        )
    raw_items = list(value)
    if not raw_items:
        raise InvalidArgument(
            "account_ids 不能是空数组（必须至少指定一个绑定账户）",
            code=CODE_INVALID_PARAMS,
        )
    chosen: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise InvalidArgument(
                f"account_ids 元素必须是字符串，收到 {item!r}", code=CODE_INVALID_PARAMS
            )
        try:
            normalized = str(UUID(item.strip()))
        except ValueError:
            raise InvalidArgument(
                f"account_ids 元素不是合法 UUID：{item!r}", code=CODE_INVALID_PARAMS
            ) from None
        if normalized not in chosen:
            chosen.append(normalized)
    if len(chosen) > LIMIT_UP_WITHIN_MAX_ACCOUNTS:
        raise InvalidArgument(
            f"account_ids 最多 {LIMIT_UP_WITHIN_MAX_ACCOUNTS} 个，收到 {len(chosen)} 个",
            code=CODE_INVALID_PARAMS,
        )
    return chosen


def parse_rule_params(rule_type: RuleType | str, params: Mapping[str, Any] | None) -> dict[str, Any]:
    """把 `rule_add` 的原始参数归一成可落库的 JSON。

    严格拒绝未知键：`max_pct` 写成 `max_position` 时如果静默忽略，agent 会以为规则生效了，
    这类「看起来有约束、实际没约束」比没有规则更危险。
    """
    try:
        kind = RuleType(str(rule_type))
    except ValueError:
        allowed = "、".join(t.value for t in RuleType)
        raise InvalidArgument(
            f"未知规则类型 {rule_type!r}（可选：{allowed}）", code=CODE_UNKNOWN_TYPE
        ) from None
    raw: Mapping[str, Any] = params or {}
    if not isinstance(raw, Mapping):
        raise InvalidArgument(
            f"params 必须是对象，收到 {type(raw).__name__}", code=CODE_INVALID_PARAMS
        )
    unknown = set(raw) - ALLOWED_PARAMS[kind]
    if unknown:
        accepted = "、".join(sorted(ALLOWED_PARAMS[kind])) or "（无参数）"
        raise InvalidArgument(
            f"{kind.value} 不接受参数 {sorted(unknown)}；该类型接受：{accepted}",
            code=CODE_INVALID_PARAMS,
        )

    if kind is RuleType.MAX_POSITION_PCT:
        return {"max_pct": _positive_number(raw.get("max_pct"), field_name="max_pct", upper=Decimal(100))}
    if kind is RuleType.NO_BUY_AFTER_LIMIT_UP:
        return {}
    if kind is RuleType.FORBID_BOARD_BUY:
        return {"boards": _normalize_boards(raw.get("boards"))}
    if kind is RuleType.STOP_LOSS:
        return {"pct": _positive_number(raw.get("pct"), field_name="pct", upper=Decimal(100))}
    if kind is RuleType.REQUIRE_LIMIT_UP_WITHIN:
        days = _bounded_int(
            raw.get("days"),
            field_name="days",
            lower=LIMIT_UP_WITHIN_MIN_DAYS,
            upper=LIMIT_UP_WITHIN_MAX_DAYS,
            default=LIMIT_UP_WITHIN_DEFAULT_DAYS,
        )
        min_times = _bounded_int(
            raw.get("min_times"),
            field_name="min_times",
            lower=1,
            upper=LIMIT_UP_WITHIN_MAX_TIMES,
            default=1,
        )
        if min_times > days:
            raise InvalidArgument(
                f"min_times 不能大于 days（days={days}, min_times={min_times}）；"
                "窗口内最多只能有 days 个交易日",
                code=CODE_INVALID_PARAMS,
            )
        return {
            "days": days,
            "min_times": min_times,
            "account_ids": _normalize_account_ids(raw.get("account_ids")),
        }
    if kind is RuleType.MIN_ORDER_AMOUNT:
        return {"min_amount": _money_threshold(raw.get("min_amount"), field_name="min_amount")}
    if kind is RuleType.MIN_SELL_AMOUNT:
        return {"min_amount": _money_threshold(raw.get("min_amount"), field_name="min_amount")}
    if kind is RuleType.BUY_TIME_WINDOW:
        start = _normalize_hhmm(raw.get("start"), field_name="start")
        end = _normalize_hhmm(raw.get("end"), field_name="end")
        if _hhmm_minutes(start) >= _hhmm_minutes(end):
            raise InvalidArgument(
                "buy_time_window 要求 start 早于 end（HH:MM，同一北京时间交易日内；"
                f"不支持跨午夜/等长窗口），收到 start={start!r}, end={end!r}",
                code=CODE_INVALID_PARAMS,
            )
        return {"start": start, "end": end}
    # MAX_ORDERS_PER_DAY
    max_orders = _decimal(raw.get("max_orders"), field_name="max_orders")
    if max_orders != max_orders.to_integral_value() or not (1 <= max_orders <= 1000):
        raise InvalidArgument(
            f"max_orders 必须是 1..1000 的整数，收到 {raw.get('max_orders')!r}",
            code=CODE_INVALID_PARAMS,
        )
    return {"max_orders": int(max_orders)}


@dataclass(frozen=True, slots=True)
class TradeRule:
    """一条 agent 交易规则（`trade_rule` 行的领域形态）。"""

    agent_id: UUID
    rule_type: RuleType
    params: dict[str, Any]
    enabled: bool = True
    source: str = "agent"
    note: str = ""
    created_at: datetime | None = None
    id: int | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent_id": str(self.agent_id),
            "rule_type": self.rule_type.value,
            "label": RULE_LABELS[self.rule_type],
            "params": dict(self.params),
            "enabled": self.enabled,
            "source": self.source,
            "note": self.note,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


@dataclass(frozen=True, slots=True)
class RuleContext:
    """检查所需的下单事实，全部由 `place_order` 在委托入队前算好。

    领域层只读这些值、不碰仓储，所以规则命中可以纯函数单测。
    """

    side: Side
    code: str
    price: Decimal  # 本单限价
    qty: int
    market_price: Decimal  # 当前行情价（止损/涨停判据用它，不用限价）
    limit_up: Decimal | None = None
    position_qty: int = 0
    position_cost: Decimal = ZERO
    position_value: Decimal = ZERO
    equity: Decimal = ZERO
    orders_today: int = 0
    #: 本单所属账户；`account_ids` 非空的规则靠它判断作用范围。
    account_id: UUID | None = None
    #: 买入前核实的历史涨停事实（由 analysis 评估器在应用层查好后传入，领域层只读值）：
    #: {status: hit|complete_no_hit|unknown, hit_dates, window_start, window_end,
    #:  gap, reason, as_of}。缺失或 None 一律按 unknown 处理（待核实不放行）。
    limit_up_within: Mapping[str, Any] | None = None
    #: 本次规则判定的时刻（应用层注入 `now` / `now_cn()`，带时区；`buy_time_window` 用，
    #: 领域层不直接取墙上时钟）。None 时窗口类规则保守拒买。
    now: datetime | None = None


@dataclass(frozen=True, slots=True)
class RuleViolation:
    """规则命中：`code` 给 agent 定位是哪条规则，`detail` 带上实测值与规则原文。"""

    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_detail(self) -> dict[str, Any]:
        return {"rule": self.code, **self.detail}


def _rule_head(rule: TradeRule) -> dict[str, Any]:
    return {
        "rule_id": rule.id,
        "rule_type": rule.rule_type.value,
        "label": RULE_LABELS[rule.rule_type],
        "params": dict(rule.params),
    }


def _fmt_pct(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'))}%"


def _check_max_position_pct(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    max_pct = Decimal(str(rule.params["max_pct"]))
    if ctx.equity <= ZERO:
        # 权益异常由 mandate / 权益快照闸门先拒，这里不重复判，也不做除零。
        return None
    new_value = ctx.position_value + ctx.price * ctx.qty
    pct = new_value / ctx.equity * 100
    if pct <= max_pct:
        return None
    return RuleViolation(
        code="rule.max_position_pct",
        message=(
            f"单票仓位超限：{ctx.code} 买入后占总权益 {_fmt_pct(pct)}，"
            f"超过你自己设的上限 {_fmt_pct(max_pct)}"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "new_position_value": str(new_value),
            "equity": str(ctx.equity),
            "new_pct": float(pct.quantize(Decimal("0.01"))),
            "max_pct": rule.params["max_pct"],
            "hint": "减量、分批，或先 rule_remove 这条规则（不建议为了下单删纪律）",
        },
    )


def _check_no_buy_after_limit_up(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    if ctx.limit_up is None:
        # 无涨跌停（新股首日等）不判：拿不到拦截线时不能假装它没涨停。
        return None
    if ctx.market_price < ctx.limit_up:
        return None
    return RuleViolation(
        code="rule.no_buy_after_limit_up",
        message=(
            f"涨停后禁买：{ctx.code} 现价 {ctx.market_price} 已到涨停价 {ctx.limit_up}，"
            "按你的规则不追板"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "market_price": str(ctx.market_price),
            "limit_up": str(ctx.limit_up),
            "hint": "等开板/回封质量确认，或次日再评估；今天不要追",
        },
    )


def _check_forbid_board_buy(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    board = board_of(ctx.code)
    forbidden = {str(item) for item in rule.params.get("boards", [])}
    if board.value not in forbidden:
        return None
    return RuleViolation(
        code="rule.forbid_board_buy",
        message=(
            f"板块禁买：{ctx.code} 属于{MARKET_LABELS[board]}，"
            f"你设了不买 {'、'.join(MARKET_LABELS[Board(b)] for b in sorted(forbidden))}"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "board": board.value,
            "board_label": MARKET_LABELS[board],
            "hint": "换同题材里你允许的板块，或明确改规则后再买",
        },
    )


def _check_stop_loss(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    pct = Decimal(str(rule.params["pct"]))
    if ctx.position_qty <= 0 or ctx.position_cost <= ZERO:
        return None
    line = ctx.position_cost * (1 - pct / 100)
    if ctx.market_price > line:
        return None
    return RuleViolation(
        code="rule.stop_loss",
        message=(
            f"止损线已破：{ctx.code} 现价 {ctx.market_price} 低于成本 {ctx.position_cost} "
            f"下 {_fmt_pct(pct)} 的止损线 {line.quantize(Decimal('0.01'))}，按你的规则不再加仓"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "market_price": str(ctx.market_price),
            "cost_price": str(ctx.position_cost),
            "stop_price": str(line.quantize(Decimal("0.01"))),
            "hint": "该止损就卖；不要补仓摊薄成本（卖出不受这条规则限制）",
        },
    )


def _check_max_orders_per_day(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    max_orders = int(rule.params["max_orders"])
    if ctx.orders_today < max_orders:
        return None
    return RuleViolation(
        code="rule.max_orders_per_day",
        message=(
            f"日频上限：今天已提交 {ctx.orders_today} 笔委托，达到你设的 {max_orders} 笔上限"
        ),
        detail={
            **_rule_head(rule),
            "orders_today": ctx.orders_today,
            "max_orders": max_orders,
            "hint": "手续费与情绪成本都随笔数上升；等明天，或明确改规则",
        },
    )


def _check_require_limit_up_within(
    rule: TradeRule, ctx: RuleContext
) -> RuleViolation | None:
    """近 N 个已结束交易日收盘涨停是买入的**必要条件**（不是禁买）。

    三态口径与选股字段共用同一个评估器：
    - `hit`：已有完备正证据（至少 min_times 次收盘封板），且命中证据不因别日未知被推翻 → 放行；
    - `complete_no_hit`：窗口内每个交易日都可判定且无足够收盘封板 → 不符合必要条件，拒买；
    - `unknown`：上市不足 / 缺数据 / 停牌外未知 / 评估器未装配 → 待核实，不默认放行，拒买。

    只作用于规则明确列出的 `account_ids`（必须非空且由应用层校验为该 agent 的绑定账户）；
    空范围（历史脏数据）不生效，绝不变成全局规则。已撤销/已禁用的规则由 `evaluate_rule`
    直接放行，旧记忆文件不能复活它。
    """
    scope = {str(item) for item in rule.params.get("account_ids") or ()}
    if not scope or ctx.account_id is None or str(ctx.account_id) not in scope:
        return None
    days = int(rule.params.get("days", LIMIT_UP_WITHIN_DEFAULT_DAYS))
    min_times = int(rule.params.get("min_times", 1))
    facts: Mapping[str, Any] = ctx.limit_up_within or {}
    status = str(facts.get("status") or "unknown")
    window_start = facts.get("window_start")
    window_end = facts.get("window_end")
    hit_dates = [str(day) for day in facts.get("hit_dates") or ()]
    if status == "hit" and len(hit_dates) >= min_times:
        return None
    if status == "complete_no_hit":
        return RuleViolation(
            code="rule.require_limit_up_within.not_met",
            message=(
                f"近{days}个已结束交易日收盘涨停必要条件未满足：{ctx.code} 在窗口 "
                f"{window_start}~{window_end} 内没有至少 {min_times} 次收盘封板（完整核实无命中），"
                "不符合你设定的买入必要条件，不买"
            ),
            detail={
                **_rule_head(rule),
                "code": ctx.code,
                "status": "complete_no_hit",
                "as_of": facts.get("as_of"),
                "window_start": window_start,
                "window_end": window_end,
                "hit_dates": hit_dates,
                "min_times": min_times,
                "unknown_days": 0,
                "suspended_days": facts.get("suspended_days"),
                "gap": None,
                "hint": "这只股票近 N 个已结束交易日没有达到要求的收盘涨停；换标的或由有权限的一方明确修改/撤销条件。卖出不受限制",
            },
        )
    if status == "hit":
        # 评估器回了 hit 却缺少足以证明 min_times 的日期列表：证据不完整，按待核实处理。
        reason = facts.get("reason") or "命中证据缺少日期明细，无法核实达到最少次数"
        gap = facts.get("gap") or "rule.hit_evidence_incomplete"
    else:
        reason = facts.get("reason") or facts.get("gap") or "未能核实窗口内每个交易日"
        gap = facts.get("gap") or reason
    return RuleViolation(
        code="rule.require_limit_up_within.unverified",
        message=(
            f"近{days}个已结束交易日收盘涨停必要条件待核实：{ctx.code} 资料不足（{reason}），"
            "无法确认窗口内有过至少 "
            f"{min_times} 次收盘封板；不代表没有涨停，核实前不放行"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "status": "unknown",
            "as_of": facts.get("as_of"),
            "window_start": window_start,
            "window_end": window_end,
            "hit_dates": hit_dates,
            "min_times": min_times,
            "gap": gap,
            "reason": facts.get("reason"),
            "unknown_days": facts.get("unknown_days"),
            "suspended_days": facts.get("suspended_days"),
            "insufficient_history": facts.get("insufficient_history"),
            "hint": "这是待核实而非认定没有涨停：补齐历史数据后再买，或由有权限的一方明确修改/撤销条件。卖出不受限制",
        },
    )


def _order_amount(ctx: RuleContext) -> Decimal:
    """本单申报金额 = 限价 × 数量，按分四舍五入（与 `place_order` 的 `amount` 同口径）。

    判定只读申报价量，不看现价、涨跌停或盘口是否可成交：与平台冻结/ mandate 的
    「本单金额」一致；平台无纯市价单，限价即申报价。
    """
    return (ctx.price * ctx.qty).quantize(_CENT, rounding=ROUND_HALF_UP)


def _check_min_order_amount(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    min_amount = Decimal(str(rule.params["min_amount"]))
    amount = _order_amount(ctx)
    if amount >= min_amount:
        return None
    return RuleViolation(
        code="rule.min_order_amount",
        message=(
            f"单笔买入金额低于下限：{ctx.code} 本单金额 {amount} 元"
            f"（限价 {ctx.price} × {ctx.qty} 股），低于你设的 {min_amount.quantize(_CENT)} 元"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "side": Side.BUY.value,
            "order_amount": str(amount),
            "min_amount": rule.params["min_amount"],
            "price": str(ctx.price),
            "qty": ctx.qty,
            "hint": "提高本单金额（加量或换价）后再买，或明确修改规则；卖出不受这条规则限制",
        },
    )


def _check_buy_time_window(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    start = str(rule.params["start"])
    end = str(rule.params["end"])
    if ctx.now is None:
        return RuleViolation(
            code="rule.buy_time_window",
            message=(
                f"买入时间窗无法判定：{ctx.code} 本单缺少判定时刻（now），"
                f"无法确认是否在 {start}–{end} 内，按待核实拒买"
            ),
            detail={
                **_rule_head(rule),
                "code": ctx.code,
                "side": Side.BUY.value,
                "now": None,
                "start": start,
                "end": end,
                "reason": "rule.check_time_unavailable",
                "hint": "平台未注入判定时刻时的保守拒单，不代表在窗口外；重试或反馈",
            },
        )
    local_now = to_cn(ctx.now)
    current_hhmm = f"{local_now.hour:02d}:{local_now.minute:02d}"
    # 分钟级闭区间 [start, end]：秒被截断，start 端与 end 端都包含（如 11:30:59 算 11:30）。
    if _hhmm_minutes(start) <= _hhmm_minutes(current_hhmm) <= _hhmm_minutes(end):
        return None
    return RuleViolation(
        code="rule.buy_time_window",
        message=(
            f"买入时间窗外：{ctx.code} 当前北京时间 {current_hhmm}，"
            f"你允许的买入窗口是 {start}–{end}（含两端，按分钟比较）"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "side": Side.BUY.value,
            "now": local_now.isoformat(),
            "current_hhmm": current_hhmm,
            "start": start,
            "end": end,
            "inclusive": True,
            "hint": "在窗口内再下单，或明确修改规则；卖出/撤单不受这条规则限制",
        },
    )


def _check_min_sell_amount(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    min_amount = Decimal(str(rule.params["min_amount"]))
    amount = _order_amount(ctx)
    if amount >= min_amount:
        return None
    return RuleViolation(
        code="rule.min_sell_amount",
        message=(
            f"单笔卖出金额低于下限：{ctx.code} 本单金额 {amount} 元"
            f"（限价 {ctx.price} × {ctx.qty} 股），低于你设的 {min_amount.quantize(_CENT)} 元"
        ),
        detail={
            **_rule_head(rule),
            "code": ctx.code,
            "side": Side.SELL.value,
            "order_amount": str(amount),
            "min_amount": rule.params["min_amount"],
            "price": str(ctx.price),
            "qty": ctx.qty,
            "hint": "提高本单卖出金额（加量或换价）后再卖，或明确修改规则；这条只约束卖出",
        },
    )


_CHECKERS = {
    RuleType.MAX_POSITION_PCT: _check_max_position_pct,
    RuleType.NO_BUY_AFTER_LIMIT_UP: _check_no_buy_after_limit_up,
    RuleType.FORBID_BOARD_BUY: _check_forbid_board_buy,
    RuleType.STOP_LOSS: _check_stop_loss,
    RuleType.MAX_ORDERS_PER_DAY: _check_max_orders_per_day,
    RuleType.REQUIRE_LIMIT_UP_WITHIN: _check_require_limit_up_within,
    RuleType.MIN_ORDER_AMOUNT: _check_min_order_amount,
    RuleType.BUY_TIME_WINDOW: _check_buy_time_window,
    RuleType.MIN_SELL_AMOUNT: _check_min_sell_amount,
}


def evaluate_rule(rule: TradeRule, ctx: RuleContext) -> RuleViolation | None:
    """单条规则判定：未启用 / 方向不归本规则 / 未知类型都返回 None（放行）。

    方向隔离由 `RULE_SIDES` 决定：原本 6 类与 `min_order_amount` / `buy_time_window`
    只对 BUY 生效；`min_sell_amount` 只对 SELL 生效。
    """
    if not rule.enabled:
        return None
    target = RULE_SIDES.get(rule.rule_type)
    if target is None or ctx.side is not target:
        return None
    checker = _CHECKERS.get(rule.rule_type)
    if checker is None:  # 库里出现尚未实现的类型：不拦，避免脏数据冻结交易
        return None
    return checker(rule, ctx)


def evaluate_rules(rules: Sequence[TradeRule], ctx: RuleContext) -> RuleViolation | None:
    """按 `id` 顺序跑规则，返回第一条命中。

    顺序固定是为了可复现：同时命中仓位与止损时，`detail` 里给出哪条取决于 id，
    不取决于仓储返回顺序。方向不匹配的规则在 `evaluate_rule` 内跳过。
    """
    if not rules:
        return None
    for rule in sorted(rules, key=lambda item: (item.id if item.id is not None else 0, item.rule_type)):
        violation = evaluate_rule(rule, ctx)
        if violation is not None:
            return violation
    return None


def rule_catalog() -> list[dict[str, Any]]:
    """`rule_list` 附带的能力说明：agent 不用猜参数长什么样。"""
    return [
        {
            "rule_type": RuleType.MAX_POSITION_PCT.value,
            "label": RULE_LABELS[RuleType.MAX_POSITION_PCT],
            "params": {"max_pct": "0-100 的数字，买入后该票市值占总权益的上限"},
            "example": {"max_pct": 20},
            "semantics": "按「现有持仓市值 + 本单价×数量」算；只拦买入，卖出放行",
        },
        {
            "rule_type": RuleType.NO_BUY_AFTER_LIMIT_UP.value,
            "label": RULE_LABELS[RuleType.NO_BUY_AFTER_LIMIT_UP],
            "params": {},
            "example": {},
            "semantics": "当前行情价 ≥ 当日涨停价时拒买；取不到涨停价时不判",
        },
        {
            "rule_type": RuleType.FORBID_BOARD_BUY.value,
            "label": RULE_LABELS[RuleType.FORBID_BOARD_BUY],
            "params": {"boards": "板块数组：main/gem/star/bse，也接受 主板/创业板/科创板/北交所"},
            "example": {"boards": ["gem", "star"]},
            "semantics": "按证券代码判板块，命中即拒买；ST 是戴帽状态不是板块",
        },
        {
            "rule_type": RuleType.STOP_LOSS.value,
            "label": RULE_LABELS[RuleType.STOP_LOSS],
            "params": {"pct": "0-100 的数字，跌破成本价的百分比"},
            "example": {"pct": 8},
            "semantics": "已持仓且现价 ≤ 成本×(1-pct%) 时拒加仓；卖出不受限制",
        },
        {
            "rule_type": RuleType.MAX_ORDERS_PER_DAY.value,
            "label": RULE_LABELS[RuleType.MAX_ORDERS_PER_DAY],
            "params": {"max_orders": "1-1000 的整数，每个交易日最多提交的委托笔数（跨账户）"},
            "example": {"max_orders": 5},
            "semantics": "当日已入队委托数 ≥ 上限时拒新委托；熔断/保护单触发的单不算在内",
        },
        {
            "rule_type": RuleType.REQUIRE_LIMIT_UP_WITHIN.value,
            "label": RULE_LABELS[RuleType.REQUIRE_LIMIT_UP_WITHIN],
            "params": {
                "days": "1-250 的整数，回看的已结束交易日数，默认 60（不含买入当日）",
                "min_times": "1-20 且不大于 days 的整数，窗口内至少几次收盘封板才满足必要条件，默认 1",
                "account_ids": "必填、非空的账户 id 数组；只作用这些已绑定账户，空范围拒绝保存",
            },
            "example": {"days": 60, "min_times": 1, "account_ids": ["<账户id>"]},
            "semantics": (
                "买入的必要条件（正向）：近 N 个已结束交易日至少 min_times 次收盘封板（zt_pool，"
                "与选股字段 limit_up_seal_60d 同一评估器）才放行；完整核实无命中 → 不符合条件拒买"
                "（rule.require_limit_up_within.not_met）；资料不足/上市不足/缺数据 → 待核实拒买"
                "（rule.require_limit_up_within.unverified），不代表没有涨停。"
                "盘中触板（zb_pool）不算收盘封板；只拦 BUY，卖出/减仓/撤单不受限"
            ),
        },
        {
            "rule_type": RuleType.MIN_ORDER_AMOUNT.value,
            "label": RULE_LABELS[RuleType.MIN_ORDER_AMOUNT],
            "params": {
                "min_amount": "大于 0 且不超过 100000000 的金额（元，最多两位小数）；单笔买入委托的金额下限",
            },
            "example": {"min_amount": 2000},
            "semantics": (
                "本单金额 = 申报限价 × 数量（四舍五入到分，与冻结口径一致）；金额 < min_amount 拒买"
                "（rule.min_order_amount），等于放行。只看申报价量，不看现价/涨跌停/是否可成交；"
                "只拦 BUY，卖出不受影响"
            ),
        },
        {
            "rule_type": RuleType.BUY_TIME_WINDOW.value,
            "label": RULE_LABELS[RuleType.BUY_TIME_WINDOW],
            "params": {
                "start": "必填，HH:MM（北京时间 00:00–23:59，两位小时两位分钟）",
                "end": "必填，HH:MM（北京时间 00:00–23:59）；必须晚于 start，不支持跨午夜",
            },
            "example": {"start": "09:30", "end": "11:30"},
            "semantics": (
                "按下单时刻的北京时间 HH:MM（秒截断）判定，闭区间 [start, end] 含两端；"
                "窗口外拒买（rule.buy_time_window）。只按墙钟判、不分集合竞价/连续竞价/午休阶段，"
                "但能否申报仍先由平台时段闸门决定（盘前/收盘后/非交易日 order.session_closed）；"
                "只拦 BUY，卖出/撤单不受影响"
            ),
        },
        {
            "rule_type": RuleType.MIN_SELL_AMOUNT.value,
            "label": RULE_LABELS[RuleType.MIN_SELL_AMOUNT],
            "params": {
                "min_amount": "大于 0 且不超过 100000000 的金额（元，最多两位小数）；单笔卖出委托的金额下限",
            },
            "example": {"min_amount": 1000},
            "semantics": (
                "唯一作用于 SELL 的规则：本单金额 = 申报限价 × 数量（四舍五入到分）；"
                "金额 < min_amount 拒卖（rule.min_sell_amount），等于放行；改卖单按改后剩余数量×新限价判。"
                "只拦 SELL，买入/撤单不受影响；其余 8 类规则仍只拦 BUY、不拦 SELL"
            ),
        },
    ]
