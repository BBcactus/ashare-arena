"""涨速（分钟级斜率）：个股用 1 分钟线、板块用盘中逐笔快照，**实时算、不落库**。

口径：
- 个股：`speed = P_t / P_{t-window} - 1`（ratio，0.0123 = +1.23%）。`P_t` 取最新一根
  1 分钟线的收盘（该分钟已走完，等价于当前价），`P_{t-window}` 取**结束时刻不晚于
  `t - window` 的最后一根**——午休、停牌造成缺口时实际窗口会变长，所以返回
  `window_seconds`（实际跨度）而不假装刚好等于请求值。
- 板块：板块没有分钟 K 线源，盘中唯一时序是 `sector_flow_tick`（每 2 分钟一拍，
  逐只个股快照）。板块涨跌幅是成分股涨跌幅的**算术平均**（与
  `sector_flow_local.aggregate_sector_flow` 同一口径），涨速 = 最近一拍均值 −
  `window` 之前那一拍均值（百分点差）。窗口同样回报实际采样跨度。

两条路径都只读、不写库、不发事件；拿不到数据返回 `gap`，不填 0。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.marketdata.application.sector_flow_local import (
    is_dynamic_board,
    live_capture_usable,
)
from app.marketdata.domain.models import MinuteBar
from app.marketdata.domain.ports import MinutePort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn, trade_date_of
from app.shared.kernel.trading_rules import normalize_code

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 窗口下限/上限（秒）：短于 30s 只会在两拍之间抖动，长于 10 分钟已经不算「涨速」。
MIN_WINDOW_SECONDS = 30
MAX_WINDOW_SECONDS = 600
#: 1 分钟线取多少根：窗口 + 2 根余量（最新一根 + 基准一根 + 容错）。
MAX_MINUTE_BARS = MAX_WINDOW_SECONDS // 60 + 2

_STOCK_EVIDENCE = "个股 1 分钟线本地算（上游分钟线，不落库）；speed 是比例口径（0.0123 = +1.23%）"
_SECTOR_EVIDENCE = (
    "本地 sector_flow_tick（盘中约每 2 分钟一拍）成分股涨跌幅算术平均，两拍求差；"
    "不落库、不抓上游；speed 为比例口径的百分点差（0.005 = +0.5pct）"
)
_SECTOR_MISSING = "本地 sector_flow_tick 没有该板块的盘中快照（采集未启动 / 非交易时段）"


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _ratio_text(value: Decimal) -> str:
    """6 位小数后去掉尾零（0.010000 → 0.01），避免 agent 误读精度。"""
    text = f"{_quantize(value):f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _check_window(window_seconds: int) -> int:
    if not MIN_WINDOW_SECONDS <= window_seconds <= MAX_WINDOW_SECONDS:
        raise InvalidArgument(
            f"window_seconds 必须在 {MIN_WINDOW_SECONDS}–{MAX_WINDOW_SECONDS} 之间，"
            f"收到 {window_seconds}"
        )
    return int(window_seconds)


def _latest_session_bars(bars: Sequence[MinuteBar]) -> list[MinuteBar]:
    """只留最后一根 bar 所属交易日的 bar：上游跨日返回时不能把昨天收盘当基准。"""
    ordered = sorted(bars, key=lambda bar: bar.bar_time)
    if not ordered:
        return []
    day = trade_date_of(ordered[-1].bar_time)
    return [bar for bar in ordered if trade_date_of(bar.bar_time) == day]


class GetStockSpeed:
    """个股涨速：`P_t / P_{t-window} - 1`，用 1 分钟线在本地算。"""

    def __init__(self, port: MinutePort) -> None:
        self._port = port

    async def execute(self, code: str, *, window_seconds: int = 60) -> ToolResult:
        c = normalize_code(code)
        window = _check_window(window_seconds)
        try:
            bars = await self._port.get_minute_bars(c, klt=1, count=MAX_MINUTE_BARS)
        except DataUnavailable as exc:
            return missing(f"speed.no_data:{c}", evidence=str(exc))
        bars = _latest_session_bars(bars)
        if len(bars) < 2:
            return missing(
                f"speed.no_data:{c}",
                evidence=f"上游只返回 {len(bars)} 根 1 分钟线，至少要有 2 根才能算斜率",
            )
        last = bars[-1]
        target = last.bar_time - timedelta(seconds=window)
        base = next((bar for bar in reversed(bars[:-1]) if bar.bar_time <= target), None)
        if base is None:
            return missing(
                f"speed.window_short:{c}",
                evidence=(
                    f"窗口 {window}s 内没有更早的 1 分钟线（最早 {bars[0].bar_time.isoformat()}，"
                    f"最新 {last.bar_time.isoformat()}）"
                ),
            )
        if base.close <= 0:
            return missing(f"speed.invalid_price:{c}", evidence=f"基准价 {base.close} 非正")
        elapsed = int((last.bar_time - base.bar_time).total_seconds())
        if elapsed <= 0:
            return missing(f"speed.window_short:{c}", evidence="基准线与最新线同一时刻")
        speed = _quantize(last.close / base.close - Decimal(1))
        per_minute = _quantize(speed * Decimal(60) / Decimal(elapsed))
        fact = {
            "code": c,
            "price": str(last.close),
            "base_price": str(base.close),
            "speed_pct": _ratio_text(speed),
            "speed_per_min_pct": _ratio_text(per_minute),
            "requested_window_seconds": window,
            "window_seconds": elapsed,
            "base_bar_time": base.bar_time.isoformat(),
            "bar_time": last.bar_time.isoformat(),
            "klt": 1,
        }
        today = trade_date_of(now_cn())
        stale = trade_date_of(last.bar_time) != today
        gap = f"speed.stale:最新分钟线不是今天（{last.bar_time.isoformat()}）" if stale else None
        return ToolResult(
            fact=fact, gap=gap, evidence=_STOCK_EVIDENCE, as_of=last.ingested_at or last.bar_time
        )


class GetSectorSpeed:
    """板块涨速：最近一拍 vs `window` 之前那一拍的成分股涨跌幅均值差。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, code: str, *, window_seconds: int = 120) -> ToolResult:
        board = (code or "").strip().upper()
        if not board:
            raise InvalidArgument("板块代码不能为空（BKxxxx）")
        window = _check_window(window_seconds)
        today = trade_date_of(now_cn())
        async with self._repo_scope() as repo:
            names, kinds = await repo.sector_names_kinds()  # type: ignore[attr-defined]
            name = names.get(board)
            if name is None:
                return missing(
                    f"sector.not_found:{board}",
                    evidence="板块名唯一来源是本地 sector_meta；只有名字时先用 sector_board_get(q=...) 换 BKxxxx",
                )
            if is_dynamic_board(name):
                return missing(
                    "sector_speed.dynamic_members",
                    evidence=f"{name}（{board}）成分每日重算，本地 sector_member 与当日名单对不上",
                )
            latest = await repo.latest_sector_flow_capture(  # type: ignore[attr-defined]
                trade_date=today
            )
            if latest is None:
                return missing(
                    "sector_speed.empty", evidence=f"{_SECTOR_MISSING}（trade_date={today}）"
                )
            if not live_capture_usable(captured_at=latest, now=now_cn()):
                return missing(
                    "sector_speed.stale",
                    evidence=f"最近一拍 {latest.isoformat()} 已过期，盘中快照停止更新",
                )
            base_at = await repo.sector_flow_capture_at_or_before(  # type: ignore[attr-defined]
                trade_date=today, at_or_before=latest - timedelta(seconds=window)
            )
            if base_at is None:
                return missing(
                    f"sector_speed.window_short:{board}",
                    evidence=f"最近一拍 {latest.isoformat()} 之前没有更早的 {'≥'} {window}s 快照",
                )
            now_level = await repo.sector_tick_level(  # type: ignore[attr-defined]
                board_code=board, captured_at=latest
            )
            base_level = await repo.sector_tick_level(  # type: ignore[attr-defined]
                board_code=board, captured_at=base_at
            )
        now_pct = now_level.get("change_pct")
        base_pct = base_level.get("change_pct")
        if now_pct is None or base_pct is None or not now_level.get("member_count"):
            return missing(
                f"sector_speed.no_data:{board}",
                evidence=f"该板块在 {latest.isoformat()} 没有带涨跌幅的成分股快照",
            )
        elapsed = int((latest - base_at).total_seconds())
        if elapsed <= 0:
            return missing(f"sector_speed.window_short:{board}", evidence="两拍时点相同")
        speed = _quantize(Decimal(str(now_pct)) - Decimal(str(base_pct)))
        per_minute = _quantize(speed * Decimal(60) / Decimal(elapsed))
        fact = {
            "code": board,
            "name": name,
            "kind": kinds.get(board),
            "change_pct": _ratio_text(Decimal(str(now_pct))),
            "base_change_pct": _ratio_text(Decimal(str(base_pct))),
            "speed_pct": _ratio_text(speed),
            "speed_per_min_pct": _ratio_text(per_minute),
            "requested_window_seconds": window,
            "window_seconds": elapsed,
            "base_captured_at": base_at.isoformat(),
            "captured_at": latest.isoformat(),
            "member_count": now_level["member_count"],
        }
        return ok(fact, evidence=_SECTOR_EVIDENCE, as_of=latest)


__all__ = ["GetSectorSpeed", "GetStockSpeed"]
