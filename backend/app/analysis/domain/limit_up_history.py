"""近 N 个已结束交易日的「收盘涨停」事实判断（analysis 域，纯函数、零 IO）。

选股条件与买入前复核共用同一个判断，避免两处各写一套窗口/口径。
本模块只回答「窗口内有没有涨停事实」，**不判断股性、不授权交易、不生成禁令**。

口径（`docs/design/agent-proactive-memory.md` §7.2 / §7.3）：

- 窗口 = `as_of` 之前最近 N 个交易日，不含 `as_of` 当日；只读 T-1 及以前，
  `as_of` 当日及以后的任何事实都拒绝（未来数据）。
- `seal` 只认**收盘封板**（`zt_pool`）；`touch` 额外认**盘中触板但收盘未封**
  （`zb_pool`）。两者在结果里分开列，命名不混。
- 涨跌停幅度、ST/板块差异全部由数据源的日期级事实承载（`zt_pool`/`zb_pool`），
  本模块不重算涨跌停价，不写死 10% / 20% / 30%。
- 三态：`hit` / `complete_no_hit` / `unknown`。命中是正证据，不因别日未知被推翻；
  只有「窗口内全部交易日都有可判定记录且都不命中」才给 `complete_no_hit`。
- 可判定记录 = 有日线 bar / 收盘封板 / 触板 / 已知停牌。已知停牌既不算命中，
  也不算 `unknown`；缺数据记 `unknown`，不补 0。上市前的交易日不属于该票历史，
  不算命中也不算 `unknown`。
- 上市不足整个窗口：没有命中 → `unknown`（不能把「上市时间短」当成「没有涨停」）；
  已有命中 → `hit`，另标 `insufficient_history`（正证据本身已经完整）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.shared.kernel.errors import InvalidArgument

#: 只认收盘封板（zt_pool）
MODE_SEAL = "seal"
#: 收盘封板或盘中触板（zt_pool + zb_pool）
MODE_TOUCH = "touch"
MODES: tuple[str, ...] = (MODE_SEAL, MODE_TOUCH)

STATUS_HIT = "hit"
STATUS_COMPLETE_NO_HIT = "complete_no_hit"
STATUS_UNKNOWN = "unknown"
STATUSES: tuple[str, ...] = (STATUS_HIT, STATUS_COMPLETE_NO_HIT, STATUS_UNKNOWN)

DEFAULT_WINDOW_DAYS = 60
MIN_WINDOW_DAYS = 1
#: 上限对齐「最多看一年」，防止调用方传一个把全库扫穿的窗口。
MAX_WINDOW_DAYS = 250


def _invalid(message: str, **detail: Any) -> InvalidArgument:
    return InvalidArgument(
        message, code="invalid_argument.limit_up_history", detail=detail
    )


@dataclass(frozen=True, slots=True)
class DayFact:
    """某只票在某个交易日的一条事实。

    优先级：`sealed` > `touched` > `has_bar` > `suspended` > `missing`。
    互斥字段由 `__post_init__` 校验，不做静默覆盖。
    """

    trade_date: date
    has_bar: bool = False
    sealed: bool = False
    touched: bool = False
    suspended: bool = False
    missing: bool = False
    #: 缺失原因（只在 `missing=True` 时有意义），进 `gap` 给调用方看。
    gap: str | None = None

    def __post_init__(self) -> None:
        if self.sealed and self.touched:
            raise ValueError(
                f"{self.trade_date} 不能同时是收盘封板与触板未封：{self}"
            )
        if self.missing and (
            self.has_bar or self.sealed or self.touched or self.suspended
        ):
            raise ValueError(
                f"{self.trade_date} 标了 missing 就不能再带其它事实：{self}"
            )
        if self.suspended and (self.has_bar or self.sealed or self.touched):
            raise ValueError(
                f"{self.trade_date} 标了停牌就不能同时有成交/封板事实：{self}"
            )


@dataclass(frozen=True, slots=True)
class LimitUpHistoryResult:
    code: str
    status: str
    as_of: date
    window_start: date
    window_end: date
    window_days: int
    mode: str
    min_times: int
    hit_dates: tuple[date, ...]
    touch_dates: tuple[date, ...]
    suspended_days: tuple[date, ...]
    unknown_days: tuple[date, ...]
    listed_date: date | None
    insufficient_history: bool
    reason: str | None
    gap: str | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status": self.status,
            "as_of": self.as_of.isoformat(),
            "window": {
                "start": self.window_start.isoformat(),
                "end": self.window_end.isoformat(),
                "days": self.window_days,
            },
            "mode": self.mode,
            "min_times": self.min_times,
            "hit_dates": [day.isoformat() for day in self.hit_dates],
            "touch_dates": [day.isoformat() for day in self.touch_dates],
            "suspended_days": [day.isoformat() for day in self.suspended_days],
            "unknown_days": [day.isoformat() for day in self.unknown_days],
            "listed_date": (
                None if self.listed_date is None else self.listed_date.isoformat()
            ),
            "insufficient_history": self.insufficient_history,
            "reason": self.reason,
            "gap": self.gap,
        }


def _fmt_days(days: Sequence[date], limit: int = 3) -> str:
    shown = "、".join(day.isoformat() for day in days[:limit])
    return shown if len(days) <= limit else f"{shown} 等 {len(days)} 天"


def _validate(
    *,
    code: str,
    as_of: date,
    dates: Sequence[date],
    facts: Mapping[date, DayFact],
    mode: str,
    min_times: int,
) -> None:
    if not code or not code.strip():
        raise _invalid("code 不能为空")
    if mode not in MODES:
        raise _invalid(f"mode 必须是 {MODES}", mode=mode)
    if not MIN_WINDOW_DAYS <= len(dates) <= MAX_WINDOW_DAYS:
        raise _invalid(
            f"窗口天数必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}",
            days=len(dates),
        )
    if len(set(dates)) != len(dates):
        raise _invalid("窗口交易日不能重复", days=len(dates))
    if tuple(dates) != tuple(sorted(dates)):
        raise _invalid("窗口交易日必须升序")
    future = [day for day in dates if day >= as_of]
    if future:
        raise _invalid(
            "窗口只能包含 as_of 之前的已结束交易日；拒绝未来数据",
            as_of=as_of.isoformat(),
            future_days=[day.isoformat() for day in future[:5]],
        )
    if not 1 <= min_times <= len(dates):
        raise _invalid(
            "min_times 必须在 1..窗口天数", min_times=min_times, days=len(dates)
        )
    allowed = set(dates)
    for day, fact in facts.items():
        if day not in allowed:
            raise _invalid(
                "事实日期不在窗口内（可能是未来数据或被算错的窗口）",
                day=day.isoformat(),
            )
        if fact.trade_date != day:
            raise _invalid(
                "事实的 trade_date 与索引日期不一致",
                key=day.isoformat(),
                trade_date=fact.trade_date.isoformat(),
            )


def evaluate_limit_up_history(
    *,
    code: str,
    as_of: date,
    dates: Sequence[date],
    facts: Mapping[date, DayFact],
    listed_date: date | None,
    mode: str = MODE_SEAL,
    min_times: int = 1,
) -> LimitUpHistoryResult:
    """判断一只票在窗口内是否至少有 `min_times` 次涨停事实。

    `dates` 是从交易日历取出的、`as_of` 之前最近 N 个交易日（升序）。
    `facts` 可以只覆盖部分日期；缺的日期按 `unknown` 处理，不补 0。
    """
    _validate(
        code=code,
        as_of=as_of,
        dates=dates,
        facts=facts,
        mode=mode,
        min_times=min_times,
    )
    window_start, window_end = dates[0], dates[-1]
    window_label = f"{window_start.isoformat()}..{window_end.isoformat()}"

    hits: list[date] = []
    touches: list[date] = []
    suspended: list[date] = []
    unknown: list[date] = []
    for day in dates:
        # 上市前的日子不属于这只票的历史：不算命中，也不是缺数据。
        if listed_date is not None and day < listed_date:
            continue
        fact = facts.get(day)
        if fact is None or fact.missing:
            unknown.append(day)
            continue
        if fact.sealed:
            hits.append(day)
            continue
        if fact.touched:
            touches.append(day)
            if mode == MODE_TOUCH:
                hits.append(day)
            continue
        if fact.suspended:
            suspended.append(day)

    #: 上市日期未知，或窗口起点早于上市日 —— 负结论不完整。
    insufficient = listed_date is None or listed_date > window_start

    def _result(
        status: str, *, reason: str | None = None, gap: str | None = None
    ) -> LimitUpHistoryResult:
        return LimitUpHistoryResult(
            code=code,
            status=status,
            as_of=as_of,
            window_start=window_start,
            window_end=window_end,
            window_days=len(dates),
            mode=mode,
            min_times=min_times,
            hit_dates=tuple(hits),
            touch_dates=tuple(touches),
            suspended_days=tuple(suspended),
            unknown_days=tuple(unknown),
            listed_date=listed_date,
            insufficient_history=insufficient,
            reason=reason,
            gap=gap,
        )

    # 正证据优先：命中不需要等其它日期补齐，不因别日未知被推翻。
    if len(hits) >= min_times:
        evidence_name = "收盘封板" if mode == MODE_SEAL else "收盘封板或盘中触板"
        reason = (
            f"{window_label} 内{evidence_name} {len(hits)} 次"
            f"（要求 ≥{min_times}）"
        )
        if mode == MODE_SEAL and touches:
            reason += f"；另有 {len(touches)} 天仅触板未封，不计入 seal"
        if insufficient:
            reason += "；上市不足整个窗口，但命中证据已完整"
        return _result(STATUS_HIT, reason=reason)

    if insufficient:
        if listed_date is None:
            gap = "证券主数据没有上市日期，无法确认窗口是否覆盖完整上市期"
        else:
            gap = (
                f"上市不足 {len(dates)} 个交易日"
                f"（listed_date={listed_date.isoformat()}，窗口从 "
                f"{window_start.isoformat()} 起），只能确认上市后无命中"
            )
        return _result(STATUS_UNKNOWN, gap=gap)

    if unknown:
        reasons: list[str] = []
        missing_facts = [facts[day] for day in unknown if day in facts]
        no_fact_days = [day for day in unknown if day not in facts]
        fact_reasons = sorted(
            {fact.gap or "当日缺可判定数据" for fact in missing_facts}
        )
        if fact_reasons:
            reasons.append("；".join(fact_reasons))
        if no_fact_days:
            reasons.append(f"{_fmt_days(no_fact_days)} 无任何可判定记录")
        gap = (
            f"窗口内有 {len(unknown)} 个交易日资料不足，不能判定「没有涨停」："
            + "；".join(reasons)
        )
        return _result(STATUS_UNKNOWN, gap=gap)

    evidence_name = "收盘封板" if mode == MODE_SEAL else "收盘封板或盘中触板"
    reason = f"{window_label} 内没有{evidence_name}"
    if mode == MODE_SEAL and touches:
        reason += f"（{len(touches)} 天触板未封不算）"
    if suspended:
        reason += f"；{len(suspended)} 天已知停牌，按无命中处理"
    return _result(STATUS_COMPLETE_NO_HIT, reason=reason)
