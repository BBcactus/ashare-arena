"""watch 条件评估：纯领域规则，零框架依赖。

一条 `watch_item` = 「盯住这只票」+「命中条件」。判定优先级是硬规则：

1. `conditions` **非空** → 只判自定义阈值（多条之间 AND，全部满足才命中），
   trigger 恒为 `custom`；自定义条件**覆盖**客观涨跌停判定，不再额外报
   `limit_up` / `limit_down`（否则同一事实会唤两次）。
2. `conditions` **为空** → 退回客观涨跌停事实：
   - `price >= limit_up`   → `limit_up`
   - `price <= limit_down` → `limit_down`

其它不变量：

- `price <= 0` 或缺行情 → 不判定（缺数据不当 0）。
- `expires_at <= 评估时刻` → 不判定。`on_trigger="once"` 的 watch 首次命中后
  由 application 层把 `expires_at` 置为当前时间（命中即自过期），因此「只发一次」
  不需要额外状态列。

条件形状：`{"metric": ..., "op": ..., "value": ...}`

- `metric` ∈ `price` / `change_pct` / `limit_up` / `limit_down`（对应 `WatchQuote`
  字段；`change_pct` 是比例，`0.05` 表示 5%）。
- `op` ∈ `>=` / `<=` / `>` / `<`。
- `value` 存字符串（jsonb 里保精度），比较前转 `Decimal`——浮点比较会丢精度，
  这里刻意不用 float。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from app.agent.domain.models import WatchItem

#: 条件可用的行情指标（与 `WatchQuote` 字段同名同口径）
CONDITION_METRICS: tuple[str, ...] = ("price", "change_pct", "limit_up", "limit_down")
#: 条件可用的比较运算符
CONDITION_OPS: tuple[str, ...] = (">=", "<=", ">", "<")


class WatchTrigger(StrEnum):
    """命中来源：客观涨停 / 客观跌停 / 自定义条件。"""

    LIMIT_UP = "limit_up"
    LIMIT_DOWN = "limit_down"
    CUSTOM = "custom"


class InvalidWatchCondition(ValueError):
    """条件不合法（application 层转 400，不静默丢弃条件）。"""


@dataclass(frozen=True, slots=True)
class WatchQuote:
    """评估所需的行情切片（由 infrastructure 从 marketdata 行情端口转换）。"""

    code: str
    name: str
    price: Decimal
    change_pct: Decimal
    limit_up: Decimal | None
    limit_down: Decimal | None
    as_of: datetime


@dataclass(frozen=True, slots=True)
class WatchHit:
    """一次命中：把 watch 记录与当时的行情事实绑在一起（可审计）。"""

    watch_item_id: int
    agent_id: int
    code: str
    name: str
    trigger: WatchTrigger
    price: Decimal
    change_pct: Decimal
    as_of: datetime


def normalize_conditions(
    raw: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, str]]:
    """校验并归一化条件列表，非法抛 `InvalidWatchCondition`。

    归一化后 `value` 是 Decimal 的字符串形式（落 jsonb 不丢精度）。刻意**不**丢弃
    非法条件：悄悄忽略会让 watch 变成「永不触发」的静默 bug，宁可当场 400。
    """
    if not raw:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise InvalidWatchCondition("conditions 必须是数组，每条 {metric,op,value}")
    normalized: list[dict[str, str]] = []
    for index, condition in enumerate(raw, start=1):
        if not isinstance(condition, Mapping):
            raise InvalidWatchCondition(
                f"第 {index} 条条件必须是对象（{{metric,op,value}}）"
            )
        metric = str(condition.get("metric", "")).strip()
        op = str(condition.get("op", "")).strip()
        if metric not in CONDITION_METRICS:
            raise InvalidWatchCondition(
                f"第 {index} 条条件的 metric 只能是 {'/'.join(CONDITION_METRICS)}，"
                f"收到 {metric or '(空)'}"
            )
        if op not in CONDITION_OPS:
            raise InvalidWatchCondition(
                f"第 {index} 条条件的 op 只能是 {'/'.join(CONDITION_OPS)}，"
                f"收到 {op or '(空)'}"
            )
        normalized.append(
            {"metric": metric, "op": op, "value": _decimal_text(condition.get("value"), index)}
        )
    return normalized


def is_expired(item: WatchItem, at: datetime) -> bool:
    """`expires_at <= at` 即过期（`once` 命中后的自过期也走这条判定）。"""
    return item.expires_at is not None and item.expires_at <= at


def evaluate_watch(
    item: WatchItem, quote: WatchQuote | None, *, at: datetime | None = None
) -> WatchHit | None:
    """评估一条 watch：命中返回事实，未命中返回 None。

    `at` 是评估时刻（默认取行情的 `as_of`），用于判断 `expires_at` 是否已过。
    `price <= 0` 视为无有效行情（缺数据不当 0），不参与判定。
    """
    if quote is None or quote.code != item.code or quote.price <= 0:
        return None
    moment = at if at is not None else quote.as_of
    if is_expired(item, moment):
        return None
    trigger = _decide(item, quote)
    if trigger is None:
        return None
    return WatchHit(
        watch_item_id=item.id,
        agent_id=item.agent_id,
        code=item.code,
        name=quote.name or item.name,
        trigger=trigger,
        price=quote.price,
        change_pct=quote.change_pct,
        as_of=quote.as_of,
    )


def evaluate_watches(
    items: Sequence[WatchItem],
    quotes: Mapping[str, WatchQuote],
    *,
    at: datetime | None = None,
) -> list[WatchHit]:
    """按 watch 记录顺序评估，缺行情 / 已过期的标的静默跳过（缺行情由调用方记 gap）。"""
    hits: list[WatchHit] = []
    for item in items:
        hit = evaluate_watch(item, quotes.get(item.code), at=at)
        if hit is not None:
            hits.append(hit)
    return hits


def _decide(item: WatchItem, quote: WatchQuote) -> WatchTrigger | None:
    """按优先级决定 trigger：自定义条件优先，空条件才看客观涨跌停。"""
    if item.conditions:
        return WatchTrigger.CUSTOM if _conditions_met(item.conditions, quote) else None
    if quote.limit_up is not None and quote.price >= quote.limit_up:
        return WatchTrigger.LIMIT_UP
    if quote.limit_down is not None and quote.price <= quote.limit_down:
        return WatchTrigger.LIMIT_DOWN
    return None


def _conditions_met(conditions: Sequence[Mapping[str, Any]], quote: WatchQuote) -> bool:
    """AND 语义：全部满足才命中。

    任一条件取不到对应指标（如自定义条件用 `limit_down` 但没有跌停价）或条件值
    损坏 → 视为**未满足**：宁可漏报也不凭空报警。
    """
    for condition in conditions:
        if not isinstance(condition, Mapping):
            return False
        actual = _metric_value(quote, str(condition.get("metric", "")))
        target = _decimal(condition.get("value"))
        if actual is None or target is None:
            return False
        if not _compare(actual, str(condition.get("op", "")), target):
            return False
    return True


def _metric_value(quote: WatchQuote, metric: str) -> Decimal | None:
    if metric == "price":
        return quote.price
    if metric == "change_pct":
        return quote.change_pct
    if metric == "limit_up":
        return quote.limit_up
    if metric == "limit_down":
        return quote.limit_down
    return None


def _compare(left: Decimal, op: str, right: Decimal) -> bool:
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    return False


def _decimal_text(value: Any, index: int) -> str:
    amount = _decimal(value)
    if amount is None:
        raise InvalidWatchCondition(
            f"第 {index} 条条件的 value 必须是有限数字，收到 {value!r}"
        )
    return str(amount)


def _decimal(value: Any) -> Decimal | None:
    """把外部值转成有限 Decimal；非法返回 None（bool 不算数字）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None
