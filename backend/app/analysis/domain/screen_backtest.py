"""选股回测（只读横截面历史回放 + T+N 前向收益）的纯领域逻辑。

口径固定在本文件，文档 `docs/screen-backtest.md` 与代码一一对应：

- **信号时点**：T 日收盘后（行内只含 ≤T 的日线，15:30 定格口径，无未来函数）；
- **收益区间**：T+1 开盘价入场、T+N 收盘价出场；T+N 是交易日历上 T 之后的
  第 N 个交易日（不是自然日；N ∈ [2,20]，N=1 等于买入当日卖出，违反 A 股 T+1 不可卖），
  停牌/缺数据按状态显式计数，绝不当 0；
- **价格基准**：两端都有复权价（`adj_open` / `adj_close`）才用复权，否则两端
  统一用不复权原价（`open` / `close`），不许混用；
- **市场情绪**：用当日涨停池/炸板池可查计数确定性分桶，池数据未覆盖该日时
  记 `unknown`，不猜也不拿 `emotion_daily.sentiment`（口径与池计数实测不符）。

本模块零框架依赖：只有标准库 + 选股字段目录/DSL 与交易规则内核。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from statistics import fmean, median
from typing import Any, Final, NoReturn, Protocol

from app.analysis.domain.indicators import MATERIALIZED_SPECS, MATERIALIZED_TYPES
from app.analysis.domain.screen_dsl import (
    Condition,
    Node,
    ParsedQuery,
)
from app.analysis.domain.screen_dsl import parse as parse_dsl
from app.analysis.domain.screen_fields import FIELD_BY_NAME
from app.shared.kernel.errors import DomainError, InvalidArgument
from app.shared.kernel.trading_rules import limit_prices, normalize_code

# ---------------------------------------------------------------------------
# 请求边界（与 docs/screen-backtest.md §2 一致）
# ---------------------------------------------------------------------------

DEFAULT_FORWARD_DAYS: Final[tuple[int, ...]] = (3, 5)
#: T+1 开盘入场、T+N 收盘出场：N=1 是买入当日卖出，A 股 T+1 不可卖，所以最小 2。
MIN_FORWARD_DAYS: Final = 2
MAX_FORWARD_DAYS: Final = 20
MAX_FORWARD_PERIODS: Final = 5
MAX_BACKTEST_CODES: Final = 500
DEFAULT_BACKTEST_LIMIT: Final = 20
MAX_BACKTEST_LIMIT: Final = 120
MAX_BACKTEST_OFFSET_SPAN: Final = 6000
DEFAULT_SAMPLE_LIMIT: Final = 10
MAX_SAMPLE_LIMIT: Final = 50
MAX_CALENDAR_SPAN_DAYS: Final = 366
MAX_SIGNAL_DAYS: Final = 120
MAX_MATCHED_SAMPLES: Final = 20000
#: 整份回测的墙钟上限；实测 48 个信号日约 25–40s，120 日上限需要留足余量（超时 → 503）。
DEFAULT_TIMEOUT_SECONDS: Final = 180.0
#: 每次批量装载的信号日块大小（应用层按块取数、算完即丢，避免全区间驻留内存）。
SIGNAL_CHUNK_DAYS: Final = 20

_ALLOWED_KEYS: Final = frozenset(
    {
        "start_date",
        "end_date",
        "where",
        "forward_days",
        "include",
        "order_by",
        "codes",
        "limit",
        "offset",
        "sample_limit",
        "sector_kind",
        "sector_name",
    }
)
#: 回测支持的字段来源：物理列 / 物化指标 / 截面排名 / 龙虎榜窗口聚合 / 板块聚合 / 历史涨停事实。
#: 全部按信号日批量装载，不使用信号日之后的未来数据；lhb_* 与 limit_up_seal_60d 为
#: 已结束交易日口径，与单日选股一致。
SUPPORTED_SOURCE_KINDS: Final[tuple[str, ...]] = (
    "column",
    "materialized",
    "cross_section",
    "lhb_agg",
    "sector_agg",
    "limit_up_history",
)
SUPPORTED_FIELD_NAMES: Final[tuple[str, ...]] = tuple(
    sorted(
        spec.name for spec in FIELD_BY_NAME.values() if spec.source_kind in SUPPORTED_SOURCE_KINDS
    )
)
UNSUPPORTED_FIELD_NAMES: Final[tuple[str, ...]] = tuple(
    sorted(
        spec.name
        for spec in FIELD_BY_NAME.values()
        if spec.source_kind not in SUPPORTED_SOURCE_KINDS
    )
)
_MAX_MESSAGE = 300


class ScreenBacktestTimeout(DomainError):
    """回测在保护超时内没有算完；不返回半截结果。"""

    code = "screen.backtest.timeout"
    http_status = 503


class ForwardPriceSource(Protocol):
    """前向收益价格源：只看单只股票某交易日的日线/前一交易日收盘。"""

    def bar(self, code: str, trade_date: date) -> ForwardBar | None:
        """精确取该交易日的日线；停牌/无数据返回 None。"""

    def previous_close(self, code: str, before: date) -> float | None:
        """严格早于 `before` 的最近一根日线收盘（不复权）。"""

    def listed_date(self, code: str) -> date | None:
        """证券上市日；未知返回 None（按一直有涨跌幅处理）。"""


@dataclass(frozen=True, slots=True)
class ForwardBar:
    trade_date: date
    open: float | None
    close: float | None
    adj_open: float | None
    adj_close: float | None


@dataclass(frozen=True, slots=True)
class ForwardOutcome:
    status: str
    ret: float | None = None
    basis: str | None = None
    entry_date: date | None = None
    exit_date: date | None = None


STATUS_OK: Final = "ok"
STATUS_PENDING: Final = "pending"
STATUS_ENTRY_NO_BAR: Final = "entry_no_bar"
STATUS_ENTRY_LIMIT_UP: Final = "entry_limit_up"
STATUS_EXIT_NO_BAR: Final = "exit_no_bar"
STATUS_EXIT_LIMIT_DOWN: Final = "exit_limit_down"
STATUS_PRICE_MISSING: Final = "price_missing"
#: 无法成交/无法定价的排除原因（显式计数，不算 0 收益）。
EXCLUDED_REASONS: Final[tuple[str, ...]] = (
    STATUS_ENTRY_NO_BAR,
    STATUS_ENTRY_LIMIT_UP,
    STATUS_EXIT_NO_BAR,
    STATUS_EXIT_LIMIT_DOWN,
    STATUS_PRICE_MISSING,
)

# ---------------------------------------------------------------------------
# 市场情绪分桶（确定性、可复算、可测试）
# ---------------------------------------------------------------------------

SENTIMENT_BUCKETS: Final[tuple[str, ...]] = ("冰点", "退潮", "震荡", "修复", "高潮", "unknown")
SENTIMENT_RULE: Final = (
    "每日市场情绪按涨停池/炸板池计数分桶：zt_count<40 → 冰点；zt_count>=90 → 高潮；"
    "40<=zt_count<90 时 zb_rate=zb_count/(zt_count+zb_count)：zb_rate>=0.40 → 退潮，"
    "zb_rate<0.30 → 修复，其余 → 震荡；池数据未覆盖该交易日 → unknown（不猜）"
)
SENTIMENT_SOURCE: Final = (
    "zt_pool / zb_pool 当日 distinct code 计数；dt_pool 仅作透明指标不参与分桶"
)


@dataclass(frozen=True, slots=True)
class PoolCounts:
    """信号日 T 的池计数（全市场，非股票池内）。"""

    zt_count: int
    zb_count: int
    dt_count: int | None
    covered: bool = True


def classify_sentiment(counts: PoolCounts | None) -> tuple[str, dict[str, Any]]:
    """返回 (情绪桶, 透明度指标)。覆盖不足或没有池计数 → unknown + 全 null 指标。"""
    if counts is None or not counts.covered:
        return "unknown", {"zt_count": None, "zb_count": None, "dt_count": None, "zb_rate": None}
    zt = counts.zt_count
    zb = counts.zb_count
    total = zt + zb
    metrics: dict[str, Any] = {
        "zt_count": zt,
        "zb_count": zb,
        "dt_count": counts.dt_count,
        "zb_rate": round(zb / total, 4) if total > 0 else None,
    }
    if zt < 40:
        return "冰点", metrics
    if zt >= 90:
        return "高潮", metrics
    # 40 <= zt < 90：zb_rate >= 0.40 → 退潮；zb_rate < 0.30 → 修复；否则震荡。
    # 用整数比较避免浮点边界误差：zb/(zt+zb) >= 2/5 ⇔ 5*zb >= 2*(zt+zb)。
    if 5 * zb >= 2 * total:
        return "退潮", metrics
    if 10 * zb < 3 * total:
        return "修复", metrics
    return "震荡", metrics


# ---------------------------------------------------------------------------
# 请求解析与校验
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BacktestRequest:
    start_date: date
    end_date: date
    where: Node
    conditions: tuple[Condition, ...]
    order_by: tuple[tuple[str, str], ...]
    include: tuple[str, ...]
    forward_days: tuple[int, ...]
    codes: tuple[str, ...] | None
    limit: int
    offset: int
    sample_limit: int
    sector_kind: str = "concept"
    sector_name: str | None = None

    @property
    def used_fields(self) -> set[str]:
        """条件（含 expr 右值）引用到的字段。"""
        return self.query.used_fields

    @property
    def query_fields(self) -> set[str]:
        """整个回测会读取的全部字段：条件 / include / order_by。"""
        return (
            self.query.used_fields
            | set(self.include)
            | {name for name, _direction in self.order_by}
        )

    @property
    def query(self) -> ParsedQuery:
        """复用 DSL 的 ParsedQuery 视图（where/conditions 同一份对象）。"""
        return ParsedQuery(
            trade_date=None,
            where=self.where,
            order_by=self.order_by,
            group_by=(),
            limit=self.limit,
            offset=self.offset,
            include=self.include,
            conditions=self.conditions,
            sector_kind=self.sector_kind,
            sector_name=self.sector_name,
        )

    @property
    def box_days_caps(self) -> dict[str, float]:
        """条件里写了 amp_cap 的字段 → 自定义振幅上限；回测按信号日现算。"""
        return {
            condition.field: condition.amp_cap
            for condition in self.conditions
            if condition.amp_cap is not None
        }


def parse_backtest_request(payload: Any) -> BacktestRequest:
    """解析回测请求；非法输入抛 `InvalidArgument`（code=`screen.backtest.*`）。"""
    if not isinstance(payload, dict):
        _fail(
            "screen.backtest.invalid_request",
            "回测请求必须是对象",
            expected=sorted(_ALLOWED_KEYS),
        )
    body: dict[str, Any] = payload
    unknown = set(body) - _ALLOWED_KEYS
    if unknown:
        _fail(
            "screen.backtest.unknown_key",
            f"回测请求里有未知键：{', '.join(sorted(unknown))}",
            expected=sorted(_ALLOWED_KEYS),
        )
    start_date = _parse_range_date(body.get("start_date"), "start_date")
    end_date = _parse_range_date(body.get("end_date"), "end_date")
    if start_date > end_date:
        _fail(
            "screen.backtest.date_range_invalid",
            f"start_date {start_date} 不能晚于 end_date {end_date}",
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
        )
    span_days = (end_date - start_date).days
    if span_days > MAX_CALENDAR_SPAN_DAYS:
        _fail(
            "screen.backtest.range_too_wide",
            f"自然日跨度 {span_days} 天超过上限 {MAX_CALENDAR_SPAN_DAYS}；"
            f"请缩短日期区间（最长约 {MAX_CALENDAR_SPAN_DAYS} 个自然日）",
            requested_calendar_days=span_days,
            max_calendar_days=MAX_CALENDAR_SPAN_DAYS,
        )

    dsl_payload: dict[str, Any] = {
        "where": body.get("where"),
        "include": body.get("include"),
        "order_by": body.get("order_by"),
    }
    for key in ("sector_kind", "sector_name"):
        if key in body:
            dsl_payload[key] = body.get(key)
    parsed = parse_dsl(dsl_payload)

    query_fields = parsed.used_fields | set(parsed.include) | {name for name, _ in parsed.order_by}
    unsupported = sorted(
        name
        for name in query_fields
        if (spec := FIELD_BY_NAME.get(name)) is None
        or spec.source_kind not in SUPPORTED_SOURCE_KINDS
    )
    if unsupported:
        _fail(
            "screen.backtest.field_unsupported",
            "回测不支持这些字段（仅支持物理列 + 物化指标 + 截面排名 + 龙虎榜聚合 + "
            "板块聚合 + 近60日涨停，共 "
            f"{len(SUPPORTED_FIELD_NAMES)} 个）：" + ", ".join(unsupported),
            fields=unsupported,
            supported_source_kinds=list(SUPPORTED_SOURCE_KINDS),
            unsupported_field_count=len(UNSUPPORTED_FIELD_NAMES),
        )

    forward_days = _parse_forward_days(body.get("forward_days"))
    codes = _parse_codes(body.get("codes"))
    limit = _parse_bound_int(
        body.get("limit"),
        default=DEFAULT_BACKTEST_LIMIT,
        low=1,
        high=MAX_BACKTEST_LIMIT,
        code="screen.backtest.limit_out_of_range",
        name="limit",
    )
    offset = _parse_bound_int(
        body.get("offset"),
        default=0,
        low=0,
        high=MAX_BACKTEST_OFFSET_SPAN,
        code="screen.backtest.offset_out_of_range",
        name="offset",
    )
    if offset + limit > MAX_BACKTEST_OFFSET_SPAN:
        _fail(
            "screen.backtest.offset_out_of_range",
            f"limit + offset 不能超过 {MAX_BACKTEST_OFFSET_SPAN}，请分页读取",
            limit=limit,
            offset=offset,
            max_span=MAX_BACKTEST_OFFSET_SPAN,
        )
    sample_limit = _parse_bound_int(
        body.get("sample_limit"),
        default=DEFAULT_SAMPLE_LIMIT,
        low=0,
        high=MAX_SAMPLE_LIMIT,
        code="screen.backtest.sample_limit_out_of_range",
        name="sample_limit",
    )
    return BacktestRequest(
        start_date=start_date,
        end_date=end_date,
        where=parsed.where,
        conditions=parsed.conditions,
        order_by=parsed.order_by,
        include=parsed.include,
        forward_days=forward_days,
        codes=codes,
        limit=limit,
        offset=offset,
        sample_limit=sample_limit,
        sector_kind=parsed.sector_kind,
        sector_name=parsed.sector_name,
    )


def needed_source_kinds(fields: set[str]) -> frozenset[str]:
    """给定字段集合需要的字段来源类型（供装载器按需加载 lhb/sector 等）。"""
    return frozenset(
        spec.source_kind
        for name in fields
        if (spec := FIELD_BY_NAME.get(name)) is not None
    )


def needed_tables(fields: set[str]) -> frozenset[str]:
    """给定字段集合需要装载的源表（按需装载，不查用不到的重表）。"""
    tables: set[str] = set()
    for name in fields:
        spec = FIELD_BY_NAME.get(name)
        if spec is None:
            continue
        if spec.source_kind == "cross_section" and spec.source_tables:
            tables.update(spec.source_tables)
        elif spec.source_table:
            tables.add(spec.source_table)
    return frozenset(tables)


_MATERIALIZED_IDS: Final[frozenset[str]] = frozenset(spec.id for spec in MATERIALIZED_SPECS)
_CROSS_INDICATOR_BASES: Final[dict[str, str]] = {
    name: name[len("pct_rank_") :] if name.startswith("pct_rank_") else name[len("rank_") :]
    for name in FIELD_BY_NAME
    if name.startswith(("rank_", "pct_rank_"))
}


def needs_indicators(fields: set[str]) -> bool:
    """是否依赖 `fact_indicator_daily`（物化指标，或基于物化指标 box_amp_20/vol_mult_20 的截面排名）。"""
    for name in fields:
        spec = FIELD_BY_NAME.get(name)
        if spec is None:
            continue
        if spec.indicator_type in MATERIALIZED_TYPES:
            return True
        if spec.source_kind == "cross_section" and "fact_indicator_daily" in spec.source_tables:
            return True
    return False


def needs_cross_ranks(fields: set[str]) -> bool:
    """是否用到截面排名（rank_*/pct_rank_*）——不用时回测跳过全市场排名计算。"""
    for name in fields:
        spec = FIELD_BY_NAME.get(name)
        if spec is not None and spec.source_kind == "cross_section":
            return True
    return False


def indicator_columns(fields: set[str]) -> frozenset[str]:
    """需要从 `fact_indicator_daily` 读取的最小指标列（只取用到的，不整表 select *）。"""
    columns: set[str] = set()
    for name in fields:
        spec = FIELD_BY_NAME.get(name)
        if spec is None:
            continue
        if spec.indicator_type in MATERIALIZED_TYPES:
            if name in _MATERIALIZED_IDS:
                columns.add(name)
            continue
        if spec.source_kind == "cross_section" and "fact_indicator_daily" in spec.source_tables:
            base = _CROSS_INDICATOR_BASES.get(name)
            if base in _MATERIALIZED_IDS:
                columns.add(base)
    return frozenset(columns)


def _parse_range_date(raw: Any, key: str) -> date:
    if raw is None:
        _fail(
            "screen.backtest.date_range_invalid",
            f"缺少必填参数 {key}（YYYY-MM-DD）",
            field=key,
        )
    if isinstance(raw, bool):
        _fail("screen.backtest.date_range_invalid", f"{key} 不是合法日期", field=key)
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            pass
    _fail(
        "screen.backtest.date_range_invalid",
        f"{key} 必须是 YYYY-MM-DD 日期字符串",
        field=key,
        actual=type(raw).__name__,
    )


def _parse_forward_days(raw: Any) -> tuple[int, ...]:
    if raw is None:
        return DEFAULT_FORWARD_DAYS
    if not isinstance(raw, (list, tuple)):
        _fail(
            "screen.backtest.invalid_forward_days",
            "forward_days 必须是 1..5 个 2..20 的整数数组（默认 [3,5]）",
            expected="array[int]",
        )
    if not raw or len(raw) > MAX_FORWARD_PERIODS:
        _fail(
            "screen.backtest.invalid_forward_days",
            f"forward_days 需要 1..{MAX_FORWARD_PERIODS} 个周期",
            max_periods=MAX_FORWARD_PERIODS,
            actual=len(raw),
        )
    days: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            _fail(
                "screen.backtest.invalid_forward_days",
                "forward_days 的每个元素必须是整数",
                actual=type(item).__name__,
            )
        if not MIN_FORWARD_DAYS <= item <= MAX_FORWARD_DAYS:
            _fail(
                "screen.backtest.invalid_forward_days",
                f"forward_days 每项必须在 {MIN_FORWARD_DAYS}..{MAX_FORWARD_DAYS}"
                "（N=1 是买入当日卖出，违反 T+1 不可卖）",
                actual=item,
                min_forward_days=MIN_FORWARD_DAYS,
                max_forward_days=MAX_FORWARD_DAYS,
            )
        days.add(item)
    return tuple(sorted(days))


def _parse_codes(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        _fail(
            "screen.backtest.invalid_codes",
            "codes 必须是 1..500 个证券代码的数组（如 600000 / sh600000）",
            max_codes=MAX_BACKTEST_CODES,
        )
    if len(raw) > MAX_BACKTEST_CODES:
        _fail(
            "screen.backtest.invalid_codes",
            f"codes 最多 {MAX_BACKTEST_CODES} 个",
            max_codes=MAX_BACKTEST_CODES,
            actual=len(raw),
        )
    normalized: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            _fail(
                "screen.backtest.invalid_codes",
                "codes 的元素必须是非空字符串",
                actual=type(item).__name__,
            )
        try:
            normalized.add(normalize_code(item))
        except InvalidArgument as exc:
            _fail(
                "screen.backtest.invalid_codes",
                f"非法证券代码 {item!r}：{exc.message}",
                actual=item,
            )
        except Exception as exc:  # noqa: BLE001 - normalize_code 对任意脏串都转 422
            _fail(
                "screen.backtest.invalid_codes",
                f"非法证券代码 {item!r}",
                actual=item,
                error=str(exc)[:_MAX_MESSAGE],
            )
    if not normalized:
        return None
    return tuple(sorted(normalized))


def _parse_bound_int(
    raw: Any,
    *,
    default: int,
    low: int,
    high: int,
    code: str,
    name: str,
) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        _fail(
            code,
            f"{name} 必须是 {low}..{high} 的整数",
            field=name,
            expected=[low, high],
        )
    return raw


def _fail(code: str, message: str, **detail: Any) -> NoReturn:
    raise InvalidArgument(message, code=code, detail=detail)


# ---------------------------------------------------------------------------
# 前向收益
# ---------------------------------------------------------------------------


def forward_outcome(
    source: ForwardPriceSource,
    *,
    code: str,
    name: str | None,
    signal_date: date,
    calendar: tuple[date, ...],
    period: int,
) -> ForwardOutcome:
    """计算单只股票在 `signal_date` 之后 T+`period` 的前向收益。

    交易日按 `calendar`（升序交易日元组）对齐：入场日 = 信号日之后第 1 个交易日，
    出场日 = 信号日之后第 `period` 个交易日。日历不够长 → `pending`（不是 0）。
    """
    index = bisect_left(calendar, signal_date)
    if index >= len(calendar) or calendar[index] != signal_date:
        return ForwardOutcome(STATUS_PENDING)
    entry_idx = index + 1
    exit_idx = index + period
    if entry_idx >= len(calendar):
        return ForwardOutcome(STATUS_PENDING)
    entry_date = calendar[entry_idx]
    if exit_idx >= len(calendar):
        return ForwardOutcome(STATUS_PENDING, entry_date=entry_date)
    exit_date = calendar[exit_idx]

    entry = source.bar(code, entry_date)
    if entry is None:
        return ForwardOutcome(STATUS_ENTRY_NO_BAR, entry_date=entry_date, exit_date=exit_date)
    if entry.open is None or entry.open <= 0:
        return ForwardOutcome(STATUS_PRICE_MISSING, entry_date=entry_date, exit_date=exit_date)
    entry_prev = source.previous_close(code, entry_date)
    if entry_prev is None or entry_prev <= 0:
        return ForwardOutcome(STATUS_PRICE_MISSING, entry_date=entry_date, exit_date=exit_date)
    entry_limits = _limits(
        source, code=code, name=name, prev_close=entry_prev, target=entry_date, calendar=calendar
    )
    if entry_limits.up is not None and Decimal(str(entry.open)) >= entry_limits.up:
        return ForwardOutcome(STATUS_ENTRY_LIMIT_UP, entry_date=entry_date, exit_date=exit_date)

    exit_bar = source.bar(code, exit_date)
    if exit_bar is None:
        return ForwardOutcome(STATUS_EXIT_NO_BAR, entry_date=entry_date, exit_date=exit_date)
    if exit_bar.close is None or exit_bar.close <= 0:
        return ForwardOutcome(STATUS_PRICE_MISSING, entry_date=entry_date, exit_date=exit_date)
    exit_prev = source.previous_close(code, exit_date)
    if exit_prev is None or exit_prev <= 0:
        return ForwardOutcome(STATUS_PRICE_MISSING, entry_date=entry_date, exit_date=exit_date)
    exit_limits = _limits(
        source, code=code, name=name, prev_close=exit_prev, target=exit_date, calendar=calendar
    )
    if exit_limits.down is not None and Decimal(str(exit_bar.close)) <= exit_limits.down:
        return ForwardOutcome(STATUS_EXIT_LIMIT_DOWN, entry_date=entry_date, exit_date=exit_date)

    if (
        entry.adj_open is not None
        and entry.adj_open > 0
        and exit_bar.adj_close is not None
        and exit_bar.adj_close > 0
    ):
        basis = "adj"
        entry_price = entry.adj_open
        exit_price = exit_bar.adj_close
    else:
        basis = "raw"
        entry_price = entry.open
        exit_price = exit_bar.close
    ret = exit_price / entry_price - 1.0
    return ForwardOutcome(
        STATUS_OK,
        ret=ret,
        basis=basis,
        entry_date=entry_date,
        exit_date=exit_date,
    )


def _limits(
    source: ForwardPriceSource,
    *,
    code: str,
    name: str | None,
    prev_close: float,
    target: date,
    calendar: tuple[date, ...],
) -> Any:
    listed = source.listed_date(code)
    listing_trade_index: int | None = None
    if listed is not None:
        count = bisect_right(calendar, target) - bisect_left(calendar, listed)
        listing_trade_index = count if count > 0 else None
    return limit_prices(
        Decimal(str(prev_close)),
        code,
        name,
        listing_trade_index=listing_trade_index,
        listed_date=listed,
    )


def summarize_returns(returns: list[float]) -> dict[str, Any]:
    """有效样本收益的核心指标；空样本时全为 None（不写 0）。"""
    n = len(returns)
    if n == 0:
        return {"valid": 0, "win_rate": None, "avg_return": None, "median_return": None}
    wins = sum(1 for ret in returns if ret > 0)
    return {
        "valid": n,
        "win_rate": wins / n,
        "avg_return": fmean(returns),
        "median_return": median(returns),
    }


__all__ = [
    "DEFAULT_FORWARD_DAYS",
    "EXCLUDED_REASONS",
    "MAX_CALENDAR_SPAN_DAYS",
    "MAX_FORWARD_DAYS",
    "MAX_FORWARD_PERIODS",
    "MAX_MATCHED_SAMPLES",
    "MAX_SIGNAL_DAYS",
    "MIN_FORWARD_DAYS",
    "SENTIMENT_BUCKETS",
    "SENTIMENT_RULE",
    "SENTIMENT_SOURCE",
    "SUPPORTED_FIELD_NAMES",
    "UNSUPPORTED_FIELD_NAMES",
    "BacktestRequest",
    "ForwardBar",
    "ForwardOutcome",
    "ForwardPriceSource",
    "PoolCounts",
    "ScreenBacktestTimeout",
    "classify_sentiment",
    "forward_outcome",
    "indicator_columns",
    "needed_tables",
    "needs_cross_ranks",
    "needs_indicators",
    "parse_backtest_request",
    "summarize_returns",
]
