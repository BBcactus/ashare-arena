"""watch 条件评估：纯领域规则，零框架依赖。

一条 `watch_item` = 「盯住这只票」+「命中条件」。判定优先级是硬规则：

1. `conditions` **非空** → 只判自定义条件；自定义条件**覆盖**客观涨跌停判定，
   不再额外报 `limit_up` / `limit_down`（否则同一事实会唤两次）。
2. `conditions` **为空** → 退回客观涨跌停事实（仅个股）：
   - `price >= limit_up`   → `limit_up`
   - `price <= limit_down` → `limit_down`

条件有两种形状，可混用：

- **阈值条件** `{"metric": ..., "op": ..., "value": ...}`：多条之间 AND；
- **事件条件** `{"event": ...}`（仅个股）：表示「该事件当前成立」，多条之间 OR；
  混用时阈值须全部满足且至少命中一个事件。命中时 trigger 取 `conditions`
  顺序里第一个命中的事件（`WatchTrigger` 与事件同名），payload 的 `events` 列出
  全部命中的事件。纯阈值条件 trigger 仍为 `custom`；纯事件条件不满足则不命中。
  要分别收到不同事件的唤醒，请分别建 watch（同一 watch 一次评估只投一条事件，
  按 trigger 每日去重）。

事件语义（都由可追溯的盘面事实派生，不编造盘中字段）：

- `first_seal`：涨停池内且当日炸板次数 `break_count == 0`（封板未炸）；
- `re_seal`：涨停池内且 `break_count >= 1`（炸板后回封）；
- `broken_board`：炸板池内（且不在涨停池内）——单票炸板；
- `seal_ratio_drop`：当日 `seal_snapshot`（10:00/11:00/13:30/14:30/15:00 五拍）
  最近两拍封单比相对下降 ≥ 50%（前拍 > 0；最近一拍或前拍缺值不判）。

事件状态是「当日当下成立」的 sticky 事实（如涨停池里未炸板整天都是 `first_seal`），
由评估器按 `trade_date + trigger` 每日去重只报一次；跨日自然重置（当天池子/当天
封单快照/当日去重键）。

其它不变量：

- `price <= 0` 或缺行情 → 不判定（缺数据不当 0）。
- `expires_at <= 评估时刻` → 不判定。`on_trigger="once"` 的 watch 首次命中后
  由 application 层把 `expires_at` 置为当前时间（命中即自过期），因此「只发一次」
  不需要额外状态列。

阈值条件指标，目标有三类：

- `stock`（6 位代码）：`price` / `change_pct` / `limit_up` / `limit_down` /
  `volume_ratio`（量比，multiple：`2.0` 表示 2 倍）；
  以及 M3 行情流指标（需 agent 持有覆盖它的订阅租约，由 3s ring 计算）：
  `ret_30s` / `ret_60s` / `window_return`（比例）、`volume_delta`（手/股增量）、
  `volume_surge_ratio`（近 60s 量 / 前 60s 量，倍数）、`book_imbalance`（-1..1）、
  `spread_bps`（基点）；
- `index`（`sh` / `sz` / `cyb` / `kc50` / `bj50` / `hs300`）：`price` / `change_pct`；
- `breadth`（`market`，全市场涨跌家数）：`advancing_count` / `declining_count` /
  `limit_up_count` / `limit_down_count` / `broken_board_count`。

`change_pct` 是比例（`0.05` 表示 5%），家数是**只**，量比是倍数（Decimal 比较，
不经过 float）。`op` ∈ `>=` / `<=` / `>` / `<`；`value` 存字符串（jsonb 里保精度），
比较前转 `Decimal`——浮点比较会丢精度，这里刻意不用 float。

指数与涨跌家数**没有客观涨跌停可退**，也没有事件源，所以条件必填（application
层建 watch 时校验）；否则这条 watch 会永远不触发，属于静默配置错误，宁可当场 400。
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.agent.domain.models import WatchItem
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn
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

#: M3 行情流指标（与 marketdata `STREAM_WATCH_METRICS` 同口径；见 quote_stream_signals）
STREAM_METRICS: tuple[str, ...] = (
    "ret_30s",
    "ret_60s",
    "window_return",
    "volume_delta",
    "volume_surge_ratio",
    "book_imbalance",
    "spread_bps",
)
#: 个股阈值条件可用指标（`volume_ratio` 是量比 multiple，2.0 = 2 倍）
STOCK_METRICS: tuple[str, ...] = (
    "price",
    "change_pct",
    "limit_up",
    "limit_down",
    "volume_ratio",
    *STREAM_METRICS,
)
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
#: 板块条件可用指标：main_net（主力净流入，元）/ main_pct（主力净占比，比例）/
#: change_pct（板块成分股平均涨跌幅，比例）/ speed_pct（相邻两拍均涨幅差，比例）
SECTOR_METRICS: tuple[str, ...] = ("main_net", "main_pct", "change_pct", "speed_pct")
#: 全部指标（文档 / 错误提示用；具体目标只允许自己那一组）
CONDITION_METRICS: tuple[str, ...] = (
    "price",
    "change_pct",
    "limit_up",
    "limit_down",
    "volume_ratio",
    *STREAM_METRICS,
    "advancing_count",
    "declining_count",
    "limit_up_count",
    "limit_down_count",
    "broken_board_count",
    *SECTOR_METRICS,
)
#: 条件可用的比较运算符
CONDITION_OPS: tuple[str, ...] = (">=", "<=", ">", "<")


class WatchTargetKind(StrEnum):
    """watch 盯的目标类型：个股 / 指数 / 全市场涨跌家数 / 板块。"""

    STOCK = "stock"
    INDEX = "index"
    BREADTH = "breadth"
    SECTOR = "sector"


#: 每种目标允许的条件指标
TARGET_METRICS: dict[WatchTargetKind, tuple[str, ...]] = {
    WatchTargetKind.STOCK: STOCK_METRICS,
    WatchTargetKind.INDEX: INDEX_METRICS,
    WatchTargetKind.BREADTH: BREADTH_METRICS,
    WatchTargetKind.SECTOR: SECTOR_METRICS,
}


class WatchEvent(StrEnum):
    """事件型条件（状态由盘面事实派生，见模块 docstring）。"""

    FIRST_SEAL = "first_seal"
    RE_SEAL = "re_seal"
    BROKEN_BOARD = "broken_board"
    SEAL_RATIO_DROP = "seal_ratio_drop"
    RECLAIM_MA5 = "reclaim_ma5"
    LADDER_BREAK = "ladder_break"
    FUND_TURN_POSITIVE = "fund_turn_positive"


#: 全部事件（文档 / 错误提示用）
WATCH_EVENTS: tuple[str, ...] = tuple(event.value for event in WatchEvent)
#: 个股事件（板块事件另列）
STOCK_EVENTS: tuple[str, ...] = (
    "first_seal",
    "re_seal",
    "broken_board",
    "seal_ratio_drop",
    "reclaim_ma5",
    "ladder_break",
)
#: 板块事件
SECTOR_EVENTS: tuple[str, ...] = ("fund_turn_positive",)
#: 由涨停池 / 炸板池成员派生的事件（LADDER_BREAK 也需取当日池子状态）
POOL_EVENTS: frozenset[WatchEvent] = frozenset(
    {
        WatchEvent.FIRST_SEAL,
        WatchEvent.RE_SEAL,
        WatchEvent.BROKEN_BOARD,
        WatchEvent.LADDER_BREAK,
    }
)
#: 由封单快照相邻两拍派生的事件
SEAL_EVENTS: frozenset[WatchEvent] = frozenset({WatchEvent.SEAL_RATIO_DROP})
#: 需要日线 MA5 / 昨日连板数等本地事实的事件
STOCK_FACT_EVENTS: frozenset[WatchEvent] = frozenset(
    {WatchEvent.RECLAIM_MA5, WatchEvent.LADDER_BREAK}
)
#: 龙头断板事件的观察时点（09:45 前不判，避免开盘涨停池未稳定时误报）
LADDER_BREAK_AFTER = time(9, 45)
#: 封单比「骤降」阈值：最近一拍相对前拍下降 ≥ 50%
SEAL_RATIO_DROP_THRESHOLD = Decimal("0.5")


class WatchTrigger(StrEnum):
    """命中来源：客观涨停 / 客观跌停 / 自定义阈值 / 事件。"""

    LIMIT_UP = "limit_up"
    LIMIT_DOWN = "limit_down"
    CUSTOM = "custom"
    FIRST_SEAL = "first_seal"
    RE_SEAL = "re_seal"
    BROKEN_BOARD = "broken_board"
    SEAL_RATIO_DROP = "seal_ratio_drop"
    RECLAIM_MA5 = "reclaim_ma5"
    LADDER_BREAK = "ladder_break"
    FUND_TURN_POSITIVE = "fund_turn_positive"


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
    #: 当前成立的事件（只有个股有；缺数据/没取到就是空集，不猜）
    events: frozenset[WatchEvent] = field(default_factory=frozenset)

    def metric(self, name: str) -> Decimal | None:
        if name == "price":
            return self.price
        if name == "change_pct":
            return self.change_pct
        return self.counts.get(name)

    @classmethod
    def from_quote(
        cls,
        quote: WatchQuote,
        *,
        volume_ratio: Decimal | None = None,
        events: frozenset[WatchEvent] = frozenset(),
        stream: Mapping[str, Decimal | None] | None = None,
    ) -> WatchSubject:
        """个股行情 + 可选的量比 / 事件 / 行情流指标 → 统一快照。"""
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
                "volume_ratio": volume_ratio,
                **(dict(stream) if stream else {}),
            },
            events=frozenset(events),
        )


@dataclass(frozen=True, slots=True)
class WatchStreamSnapshot:
    """行情流快照（3s ring 评估结果；由 `agent/infrastructure/watch_stream.py` 组装）。

    `status`：`ok`（新鲜可用）/ `stale`（超过新鲜度阈值）/ `no_data`（ring 无该票）/
    `disabled`（流信号关闭）/ `unavailable`（流未启用或服务端无订阅表）/
    `no_subscription`（本 agent 无覆盖该条目的活跃租约）。
    只有 `ok` 的流指标并入 WatchSubject；其余不补 0、不伪造信号。
    """

    code: str
    subscribed: bool
    status: str
    source: str | None = None
    as_of: datetime | None = None
    age_seconds: float | None = None
    price: Decimal | None = None
    change_pct: Decimal | None = None
    metrics: Mapping[str, Decimal | None] = field(default_factory=dict)
    gaps: tuple[str, ...] = ()
    signals: tuple[Mapping[str, Any], ...] = ()

    @property
    def usable(self) -> bool:
        return self.status == "ok"

    def payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "subscribed": self.subscribed,
            "as_of": None if self.as_of is None else self.as_of.isoformat(),
            "age_seconds": self.age_seconds,
            "metrics": {
                name: (None if value is None else str(value))
                for name, value in self.metrics.items()
            },
            "signals": [dict(signal) for signal in self.signals],
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True, slots=True)
class WatchSectorSnapshot:
    """板块盘中聚合快照（由 `sector_flow_tick` 逐只快照经成员关系聚合）。"""

    code: str
    name: str
    as_of: datetime
    main_net: Decimal | None = None
    main_net_prev: Decimal | None = None
    change_pct: Decimal | None = None
    main_pct: Decimal | None = None
    speed_pct: Decimal | None = None


@dataclass(frozen=True, slots=True)
class WatchPoolState:
    """个股当日在涨停池 / 炸板池里的状态（由 marketdata 池快照派生）。"""

    code: str
    name: str = ""
    in_limit_up_pool: bool = False
    in_broken_pool: bool = False
    #: 当日炸板次数；缺数据（None）时首封/回封不判（缺数据不当 0）
    break_count: int | None = None


@dataclass(frozen=True, slots=True)
class WatchPoolBatch:
    """一轮池子取数结果：成员状态 + 哪张池子本轮不可用（涨停池缺失时首封/回封不判，
    炸板池缺失时炸板不判；另一张池子仍照常判定，不因一张失败丢掉全部事件）。"""

    states: Mapping[str, WatchPoolState] = field(default_factory=dict)
    zt_unavailable: bool = False
    zb_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class WatchSealPoint:
    """封单快照的一拍：时点、采集时刻、封单比（封单额/流通市值）。"""

    slot: str
    ts: datetime | None
    seal_ratio: Decimal | None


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
    #: 本次命中的全部事件（纯阈值条件为空集）
    events: frozenset[WatchEvent] = field(default_factory=frozenset)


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
    if re.fullmatch(r"BK\d{4}", text, flags=re.IGNORECASE):
        return WatchTargetKind.SECTOR, text.upper()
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
    if re.fullmatch(r"bk\d{4}", lowered):
        return WatchTargetKind.SECTOR
    return WatchTargetKind.STOCK


def watch_target_name(code: str, fallback: str = "") -> str:
    """目标的中文名：指数查 `INDEX_TARGETS`，广度用「全市场」，个股用调用方给的名字。"""
    lowered = str(code).strip().lower()
    if lowered in INDEX_TARGETS:
        return INDEX_TARGETS[lowered]
    if lowered in BREADTH_TARGET_ALIASES:
        return BREADTH_LABEL
    if re.fullmatch(r"bk\d{4}", lowered):
        return fallback or lowered.upper()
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
        raise InvalidWatchCondition(
            "conditions 必须是数组，每条 {metric,op,value} 或事件 {event}"
        )
    allowed = TARGET_METRICS[target_kind]
    normalized: list[dict[str, str]] = []
    for index, condition in enumerate(raw, start=1):
        if not isinstance(condition, Mapping):
            raise InvalidWatchCondition(
                f"第 {index} 条条件必须是对象（{{metric,op,value}} 或事件 {{event}}）"
            )
        if "event" in condition:
            normalized.append(_normalize_event_condition(condition, index, target_kind))
            continue
        if not any(key in condition for key in ("metric", "op", "value")):
            raise InvalidWatchCondition(
                f"第 {index} 条条件必须是 {{metric,op,value}} 或事件 {{event}}"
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


def _normalize_event_condition(
    condition: Mapping[str, Any], index: int, kind: WatchTargetKind
) -> dict[str, str]:
    if kind is WatchTargetKind.STOCK:
        allowed = STOCK_EVENTS
    elif kind is WatchTargetKind.SECTOR:
        allowed = SECTOR_EVENTS
    else:
        raise InvalidWatchCondition("事件条件只支持个股（指数/涨跌家数没有事件源）")
    if set(condition.keys()) != {"event"}:
        raise InvalidWatchCondition(f"第 {index} 条事件条件只能包含 event 字段")
    event = str(condition.get("event", "")).strip()
    if event not in allowed:
        raise InvalidWatchCondition(
            f"第 {index} 条条件的事件只能是 {'/'.join(allowed)}，"
            f"收到 {event or '(空)'}"
        )
    return {"event": event}


def condition_metrics(item: WatchItem) -> frozenset[str]:
    """该 watch 的阈值条件用到的指标名（评估器据此只取需要的量比等数据）。"""
    names: set[str] = set()
    for condition in item.conditions or ():
        if isinstance(condition, Mapping) and "metric" in condition:
            names.add(str(condition.get("metric", "")).strip())
    return frozenset(names)


def stream_condition_metrics(item: WatchItem) -> tuple[str, ...]:
    """该 watch 用到的行情流指标（保条件顺序；空 = 不依赖流，不受订阅/流状态影响）。"""
    seen: list[str] = []
    for condition in item.conditions or ():
        if not isinstance(condition, Mapping) or "metric" not in condition:
            continue
        metric = str(condition.get("metric", "")).strip()
        if metric in STREAM_METRICS and metric not in seen:
            seen.append(metric)
    return tuple(seen)


def apply_stream_snapshot(
    subject: WatchSubject | None,
    snapshot: WatchStreamSnapshot | None,
    *,
    code: str,
    name: str,
    at: datetime,
    events: frozenset[WatchEvent] = frozenset(),
) -> WatchSubject | None:
    """把 `ok` 的行情流快照并入个股快照；陈旧/缺数据/未订阅不改动（不补 0）。

    没有行情报价（`subject is None`）但有可用流快照（含价格）时，用流快照的
    `price/change_pct` 构造个股快照——ring 本身就是行情来源。
    """
    if snapshot is None or not snapshot.usable:
        return subject
    stream_values = {
        key: value for key, value in snapshot.metrics.items() if value is not None
    }
    if subject is not None:
        if subject.code != code:
            return subject
        return replace(
            subject,
            counts={**dict(subject.counts), **stream_values},
        )
    if snapshot.price is None or snapshot.price <= 0:
        return subject
    return WatchSubject(
        code=code,
        name=name,
        kind=WatchTargetKind.STOCK,
        as_of=snapshot.as_of or at,
        price=snapshot.price,
        change_pct=snapshot.change_pct,
        counts={
            "limit_up": None,
            "limit_down": None,
            "volume_ratio": None,
            **stream_values,
        },
        events=frozenset(events),
    )


def condition_events(item: WatchItem) -> frozenset[WatchEvent]:
    """该 watch 配置的事件条件（评估器据此只取需要的池子 / 封单数据）。"""
    events: set[WatchEvent] = set()
    for condition in item.conditions or ():
        if isinstance(condition, Mapping) and "event" in condition:
            event = _event(str(condition.get("event", "")).strip())
            if event is not None:
                events.add(event)
    return frozenset(events)


def pool_events(state: WatchPoolState | None) -> frozenset[WatchEvent]:
    """池子状态 → 成立的事件：涨停池内按炸板次数分首封/回封；炸板池内算单票炸板。"""
    if state is None:
        return frozenset()
    if state.in_limit_up_pool:
        if state.break_count is None:
            return frozenset()
        if state.break_count >= 1:
            return frozenset({WatchEvent.RE_SEAL})
        return frozenset({WatchEvent.FIRST_SEAL})
    if state.in_broken_pool:
        return frozenset({WatchEvent.BROKEN_BOARD})
    return frozenset()


def seal_ratio_drop(
    points: Sequence[WatchSealPoint],
    *,
    at: datetime | None = None,
    threshold: Decimal = SEAL_RATIO_DROP_THRESHOLD,
) -> bool:
    """封单比骤降：按 `ts` 取 `at` 之前最近两拍，最近一拍 ≤ 前拍 ×(1−threshold)。

    `at` 过滤未来拍（评估时刻注入时不偷看之后才采到的快照）；按 `ts` 排序（同一
    交易日跨日重置靠调用方按 `trade_date` 取数）。不足两拍、缺 `ts`、任一拍封单比
    为 `None` 或前拍 ≤ 0 → False（缺数据不当 0，不报假信号）。
    """
    usable = [
        point
        for point in points
        if point.ts is not None and (at is None or point.ts <= at)
    ]
    if len(usable) < 2:
        return False
    usable.sort(key=lambda point: (point.ts, point.slot))
    previous, latest = usable[-2], usable[-1]
    if previous.seal_ratio is None or latest.seal_ratio is None or previous.seal_ratio <= 0:
        return False
    return latest.seal_ratio <= previous.seal_ratio * (Decimal(1) - threshold)


def reclaim_ma5(closes: Sequence[Decimal | None], price: Decimal | None) -> bool:
    """站回 MA5：昨日收盘低于昨日 MA5，当前价站上今日（含现价估算）MA5。

    `closes` 为截至昨日的最近 5 个收盘价（旧→新）；缺任一根、价格无效或不足 5 根
    一律 False（缺数据不猜）。今日 MA5 = (前 4 根收盘 + 现价) / 5。
    """
    if price is None or price <= 0 or len(closes) < 5:
        return False
    recent = list(closes[-5:])
    if any(close is None or close <= 0 for close in recent):
        return False
    prev_ma5 = sum(recent) / Decimal(5)  # type: ignore[arg-type]
    prev_close = recent[-1]
    today_ma5 = (sum(recent[-4:]) + price) / Decimal(5)  # type: ignore[arg-type]
    return prev_close < prev_ma5 and price > today_ma5


def ladder_break(
    prev_limit_days: int | None,
    in_limit_up_pool: bool | None,
    *,
    at: datetime,
) -> bool:
    """连板龙头断板：昨日连板高度 ≥2，今日 09:45 后仍不在涨停池。

    `in_limit_up_pool` 为 None 表示今日池子不可用（不判，缺数据不报假信号）。
    """
    if prev_limit_days is None or prev_limit_days < 2 or in_limit_up_pool is None:
        return False
    if to_cn(at).time() < LADDER_BREAK_AFTER:
        return False
    return not in_limit_up_pool


def fund_turn_positive(
    main_net: Decimal | None, main_net_prev: Decimal | None
) -> bool:
    """板块主力净流入由非正转正：上一拍 ≤0 且最新一拍 >0（需两拍都有值）。"""
    if main_net is None or main_net_prev is None:
        return False
    return main_net_prev <= 0 < main_net


def is_expired(item: WatchItem, at: datetime) -> bool:
    """`expires_at <= at` 即过期（`once` 命中后的自过期也走这条判定）。"""
    return item.expires_at is not None and item.expires_at <= at


def evaluate_watch(
    item: WatchItem,
    quote: WatchQuote | None,
    *,
    at: datetime | None = None,
    volume_ratio: Decimal | None = None,
    events: frozenset[WatchEvent] = frozenset(),
) -> WatchHit | None:
    """评估一条**个股** watch：命中返回事实，未命中返回 None。

    `at` 是评估时刻（默认取行情的 `as_of`），用于判断 `expires_at` 是否已过。
    `price <= 0` 视为无有效行情（缺数据不当 0），不参与判定。
    `volume_ratio` / `events` 由评估器按条件按需补齐；缺省即「没有该事实」。
    """
    if quote is None or quote.code != item.code or quote.price <= 0:
        return None
    return evaluate_subject(
        item,
        WatchSubject.from_quote(quote, volume_ratio=volume_ratio, events=events),
        at=at,
    )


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
    decided = _decide(item, subject)
    if decided is None:
        return None
    trigger, events = decided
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
        events=events,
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
    if subject.kind in (WatchTargetKind.BREADTH, WatchTargetKind.SECTOR):
        return any(value is not None for value in subject.counts.values()) or (
            subject.kind is WatchTargetKind.SECTOR and subject.change_pct is not None
        )
    return subject.price is not None and subject.price > 0


def _decide(
    item: WatchItem, subject: WatchSubject
) -> tuple[WatchTrigger, frozenset[WatchEvent]] | None:
    """按优先级决定 trigger 与命中事件：自定义条件优先，空条件才看客观涨跌停（仅个股）。

    自定义条件里阈值之间 AND；事件条件之间 OR；混用时阈值须全部满足且至少一个
    事件成立。trigger 取 conditions 顺序中第一个命中的事件；纯阈值条件为 custom。
    """
    if item.conditions:
        threshold_ok = True
        has_event = False
        matched: list[WatchEvent] = []
        for condition in item.conditions:
            if not isinstance(condition, Mapping):
                return None
            if "event" in condition:
                has_event = True
                event = _event(str(condition.get("event", "")).strip())
                if event is not None and event in subject.events:
                    matched.append(event)
                continue
            if not _condition_met(condition, subject):
                threshold_ok = False
        if not threshold_ok:
            return None
        if has_event:
            if not matched:
                return None
            return WatchTrigger(matched[0].value), frozenset(matched)
        return WatchTrigger.CUSTOM, frozenset()
    if subject.kind is not WatchTargetKind.STOCK or subject.price is None:
        return None
    limit_up = subject.metric("limit_up")
    limit_down = subject.metric("limit_down")
    if limit_up is not None and subject.price >= limit_up:
        return WatchTrigger.LIMIT_UP, frozenset()
    if limit_down is not None and subject.price <= limit_down:
        return WatchTrigger.LIMIT_DOWN, frozenset()
    return None


def _condition_met(condition: Mapping[str, Any], subject: WatchSubject) -> bool:
    """单条阈值条件：取不到指标或条件值损坏 → 未满足（宁可漏报不凭空报警）。"""
    actual = subject.metric(str(condition.get("metric", "")))
    target = _decimal(condition.get("value"))
    if actual is None or target is None:
        return False
    return _compare(actual, str(condition.get("op", "")), target)


def _event(name: str) -> WatchEvent | None:
    try:
        return WatchEvent(name)
    except ValueError:
        return None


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
