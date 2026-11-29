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

条件形状：`{"metric": ..., "op": ..., "value": ...}`，目标有三类：

- `stock`（6 位代码）：`price` / `change_pct` / `limit_up` / `limit_down`；
- `index`（`sh` / `sz` / `cyb` / `kc50` / `bj50` / `hs300`）：`price` / `change_pct`；
- `breadth`（`market`，全市场涨跌家数）：`advancing_count` / `declining_count` /
  `limit_up_count` / `limit_down_count` / `broken_board_count`。

`change_pct` 是比例（`0.05` 表示 5%），家数是**只**（Decimal 比较，不经过 float）。
`op` ∈ `>=` / `<=` / `>` / `<`；`value` 存字符串（jsonb 里保精度），比较前转
`Decimal`——浮点比较会丢精度，这里刻意不用 float。

指数与涨跌家数**没有客观涨跌停可退**，所以条件必填（application 层建 watch 时校验）；
否则这条 watch 会永远不触发，属于静默配置错误，宁可当场 400。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.agent.domain.models import WatchItem
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import normalize_code

#: 指数目标：规范键与中文名（与 marketdata `INDEX_LABELS` 同一口径，不另造别名）
INDEX_TARGETS: dict[str, str] = {
    "sh": "上证指数",
    "sz": "深证成指",
    "cyb": "创业板指",
    "kc50": "科创50",
    "bj50": "北证50",
    "hs300": "沪深300",
}
#: 全市场涨跌家数目标的规范码（写进 `watch_item.code`）
BREADTH_TARGET = "market"
#: `breadth` 是给人和 agent 的别名，落库统一成 `market`
BREADTH_TARGET_ALIASES: frozenset[str] = frozenset({BREADTH_TARGET, "breadth"})
#: 广度目标的中文名
BREADTH_LABEL = "全市场"

#: 个股条件可用指标
STOCK_METRICS: tuple[str, ...] = ("price", "change_pct", "limit_up", "limit_down")
#: 指数条件可用指标（指数没有涨跌停价）
INDEX_METRICS: tuple[str, ...] = ("price", "change_pct")
#: 涨跌家数条件可用指标（单位：只）
BREADTH_METRICS: tuple[str, ...] = (
    "advancing_count",
    "declining_count",
    "limit_up_count",
    "limit_down_count",
    "broken_board_count",
)
#: 全部指标（文档 / 错误提示用；具体目标只允许自己那一组）
CONDITION_METRICS: tuple[str, ...] = (
    "price",
    "change_pct",
    "limit_up",
    "limit_down",
    "advancing_count",
    "declining_count",
    "limit_up_count",
    "limit_down_count",
    "broken_board_count",
)
#: 条件可用的比较运算符
CONDITION_OPS: tuple[str, ...] = (">=", "<=", ">", "<")


class WatchTargetKind(StrEnum):
    """watch 盯的目标类型：个股 / 指数 / 全市场涨跌家数。"""

    STOCK = "stock"
    INDEX = "index"
    BREADTH = "breadth"


#: 每种目标允许的条件指标
TARGET_METRICS: dict[WatchTargetKind, tuple[str, ...]] = {
    WatchTargetKind.STOCK: STOCK_METRICS,
    WatchTargetKind.INDEX: INDEX_METRICS,
    WatchTargetKind.BREADTH: BREADTH_METRICS,
}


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
class WatchSubject:
    """一次评估快照：个股 / 指数 / 全市场涨跌家数。

    三类目标共用一份「指标 → 值」的读取口径，评估规则不必知道数据从哪来：
    - 个股：`price` / `change_pct` / `limit_up` / `limit_down`
    - 指数：`price` / `change_pct`
    - 广度：`advancing_count` 等家数

    `None` 一律表示**没有该指标**（缺数据不当 0），由条件判定视为未满足。
    """

    code: str
    name: str
    kind: WatchTargetKind
    as_of: datetime
    price: Decimal | None = None
    change_pct: Decimal | None = None
    counts: Mapping[str, Decimal | None] = field(default_factory=dict)

    def metric(self, name: str) -> Decimal | None:
        if name == "price":
            return self.price
        if name == "change_pct":
            return self.change_pct
        return self.counts.get(name)

    @classmethod
    def from_quote(cls, quote: WatchQuote) -> WatchSubject:
        """个股行情 → 统一快照（保持 `evaluate_watch` 的原有语义）。"""
        return cls(
            code=quote.code,
            name=quote.name,
            kind=WatchTargetKind.STOCK,
            as_of=quote.as_of,
            price=quote.price,
            change_pct=quote.change_pct,
            counts={
                "limit_up": quote.limit_up,
                "limit_down": quote.limit_down,
            },
        )


@dataclass(frozen=True, slots=True)
class WatchHit:
    """一次命中：把 watch 记录与当时的行情事实绑在一起（可审计）。"""

    watch_item_id: int
    agent_id: UUID
    code: str
    name: str
    trigger: WatchTrigger
    price: Decimal | None
    change_pct: Decimal | None
    as_of: datetime
    kind: WatchTargetKind = WatchTargetKind.STOCK
    #: 命中时用到的指标快照（广度目标要把家数带进事件，agent 才不用再查一次）
    metrics: Mapping[str, Decimal | None] = field(default_factory=dict)


def normalize_watch_target(code: str) -> tuple[WatchTargetKind, str]:
    """把 watch 的 `code` 归一化成 `(目标类型, 规范码)`。

    指数目标用六个短键（`sh` 等），广度目标是 `market`；其余按个股 6 位码处理
    （接受 `sh600000` / `600000.SH` 等写法，与 `normalize_code` 同口径）。
    非法代码抛 `InvalidWatchCondition`，由 application 层转 400。
    """
    text = str(code).strip()
    lowered = text.lower()
    if lowered in INDEX_TARGETS:
        return WatchTargetKind.INDEX, lowered
    if lowered in BREADTH_TARGET_ALIASES:
        return WatchTargetKind.BREADTH, BREADTH_TARGET
    try:
        return WatchTargetKind.STOCK, normalize_code(text)
    except InvalidArgument as exc:
        raise InvalidWatchCondition(str(exc)) from exc


def watch_target_kind(code: str) -> WatchTargetKind:
    """只判类型、不校验：给已落库的行 / 列表展示用（识别不了就当个股）。"""
    lowered = str(code).strip().lower()
    if lowered in INDEX_TARGETS:
        return WatchTargetKind.INDEX
    if lowered in BREADTH_TARGET_ALIASES:
        return WatchTargetKind.BREADTH
    return WatchTargetKind.STOCK


def watch_target_name(code: str, fallback: str = "") -> str:
    """目标的中文名：指数查 `INDEX_TARGETS`，广度用「全市场」，个股用调用方给的名字。"""
    lowered = str(code).strip().lower()
    if lowered in INDEX_TARGETS:
        return INDEX_TARGETS[lowered]
    if lowered in BREADTH_TARGET_ALIASES:
        return BREADTH_LABEL
    return fallback


def normalize_conditions(
    raw: Sequence[Mapping[str, Any]] | None,
    *,
    kind: WatchTargetKind | str = WatchTargetKind.STOCK,
) -> list[dict[str, str]]:
    """校验并归一化条件列表，非法抛 `InvalidWatchCondition`。

    归一化后 `value` 是 Decimal 的字符串形式（落 jsonb 不丢精度）。刻意**不**丢弃
    非法条件：悄悄忽略会让 watch 变成「永不触发」的静默 bug，宁可当场 400。
    """
    target_kind = WatchTargetKind(kind)
    if not raw:
        if target_kind is not WatchTargetKind.STOCK:
            raise InvalidWatchCondition(
                "指数/涨跌家数目标必须给 conditions（没有客观涨跌停可判，空条件永不触发）"
            )
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise InvalidWatchCondition("conditions 必须是数组，每条 {metric,op,value}")
    allowed = TARGET_METRICS[target_kind]
    normalized: list[dict[str, str]] = []
    for index, condition in enumerate(raw, start=1):
        if not isinstance(condition, Mapping):
            raise InvalidWatchCondition(
                f"第 {index} 条条件必须是对象（{{metric,op,value}}）"
            )
        metric = str(condition.get("metric", "")).strip()
        op = str(condition.get("op", "")).strip()
        if metric not in allowed:
            raise InvalidWatchCondition(
                f"第 {index} 条条件的 metric 只能是 {'/'.join(allowed)}，"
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
    """评估一条**个股** watch：命中返回事实，未命中返回 None。

    `at` 是评估时刻（默认取行情的 `as_of`），用于判断 `expires_at` 是否已过。
    `price <= 0` 视为无有效行情（缺数据不当 0），不参与判定。
    """
    if quote is None or quote.code != item.code or quote.price <= 0:
        return None
    return evaluate_subject(item, WatchSubject.from_quote(quote), at=at)


def evaluate_subject(
    item: WatchItem, subject: WatchSubject | None, *, at: datetime | None = None
) -> WatchHit | None:
    """评估一条 watch（个股 / 指数 / 广度共用）：命中返回事实，未命中返回 None。

    有效性：个股与指数要求 `price > 0`；广度要求至少有一个家数指标（全缺不判）。
    指数与广度没有客观涨跌停，空条件直接判不命中——建 watch 时已强制要求条件。
    """
    if subject is None or subject.code != item.code or not _subject_usable(subject):
        return None
    moment = at if at is not None else subject.as_of
    if is_expired(item, moment):
        return None
    trigger = _decide(item, subject)
    if trigger is None:
        return None
    return WatchHit(
        watch_item_id=item.id,
        agent_id=item.agent_id,
        code=item.code,
        name=subject.name or item.name,
        trigger=trigger,
        price=subject.price,
        change_pct=subject.change_pct,
        as_of=subject.as_of,
        kind=subject.kind,
        metrics=_hit_metrics(subject),
    )


def evaluate_watches(
    items: Sequence[WatchItem],
    quotes: Mapping[str, WatchQuote],
    *,
    at: datetime | None = None,
) -> list[WatchHit]:
    """按 watch 记录顺序评估个股，缺行情 / 已过期的标的静默跳过（缺行情由调用方记 gap）。"""
    hits: list[WatchHit] = []
    for item in items:
        hit = evaluate_watch(item, quotes.get(item.code), at=at)
        if hit is not None:
            hits.append(hit)
    return hits


def evaluate_subjects(
    items: Sequence[WatchItem],
    subjects: Mapping[str, WatchSubject],
    *,
    at: datetime | None = None,
) -> list[WatchHit]:
    """评估指数 / 广度 watch（按规范码取快照），缺快照的由调用方记 gap。"""
    hits: list[WatchHit] = []
    for item in items:
        hit = evaluate_subject(item, subjects.get(item.code), at=at)
        if hit is not None:
            hits.append(hit)
    return hits


def _subject_usable(subject: WatchSubject) -> bool:
    if subject.kind is WatchTargetKind.BREADTH:
        return any(value is not None for value in subject.counts.values())
    return subject.price is not None and subject.price > 0


def _decide(item: WatchItem, subject: WatchSubject) -> WatchTrigger | None:
    """按优先级决定 trigger：自定义条件优先，空条件才看客观涨跌停（仅个股）。"""
    if item.conditions:
        return WatchTrigger.CUSTOM if _conditions_met(item.conditions, subject) else None
    if subject.kind is not WatchTargetKind.STOCK or subject.price is None:
        return None
    limit_up = subject.metric("limit_up")
    limit_down = subject.metric("limit_down")
    if limit_up is not None and subject.price >= limit_up:
        return WatchTrigger.LIMIT_UP
    if limit_down is not None and subject.price <= limit_down:
        return WatchTrigger.LIMIT_DOWN
    return None


def _conditions_met(
    conditions: Sequence[Mapping[str, Any]], subject: WatchSubject
) -> bool:
    """AND 语义：全部满足才命中。

    任一条件取不到对应指标（如自定义条件用 `limit_down` 但没有跌停价）或条件值
    损坏 → 视为**未满足**：宁可漏报也不凭空报警。
    """
    for condition in conditions:
        if not isinstance(condition, Mapping):
            return False
        actual = subject.metric(str(condition.get("metric", "")))
        target = _decimal(condition.get("value"))
        if actual is None or target is None:
            return False
        if not _compare(actual, str(condition.get("op", "")), target):
            return False
    return True


def _hit_metrics(subject: WatchSubject) -> dict[str, Decimal]:
    """把该目标用到的指标值收进命中事实（事件 payload 自解释）。"""
    return {
        metric: value
        for metric in TARGET_METRICS[subject.kind]
        if (value := subject.metric(metric)) is not None
    }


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
