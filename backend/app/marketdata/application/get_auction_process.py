"""个股集合竞价过程帧（09:15–09:25）查询：一票一序列，summary 现算不落库。

与 `GetAuction` 的分工：
- `auction_get` 读 `auction_daily`，一天一行，是 **09:25 定盘快照**（开盘价口径）；
- 本用例读 `auction_frame`，按 `captured_at` 逐帧，是**过程**（谁在 09:16 撤单、
  09:20 前后价格怎么跳），只供复盘与 agent 判断，不被撮合/风控读取。

口径（docs/design/auction-process-capture.md §3.2 / §4.6）：
- 帧时间 `t` 一律北京时间 `HH:MM:SS`；库里 `captured_at` 是 timestamptz，
  asyncpg 读回 UTC-aware，必须 `to_cn()` 再格式化。
- `expected_frames` = 查询时段长度 ÷ 采集间隔，与实际帧数比较；少帧写 `gap`「缺 X 帧」，
  不把缺口当正常。采集间隔取**运行时**值（`interval_provider`，后台「数据接口」页的
  `collection.auction_process.interval_seconds`），不是启动时读死的 `settings` 值——
  item 497 之后开关与间隔都在后台调，读侧按 env 的 20s 算会和管理员改过的间隔对不上。
- `unmatched_volume` / `unmatched_side` 源端拿不到时保持 NULL 并在 `gap` 说明，
  **不估算**；`bid1` / `ask1` 缺价也保持 NULL。
- `summary` 全部由本次返回的帧现算：first/last/high/low、09:20 前后跳变、
  峰值成交量、是否触及涨停价（涨停价按 `prev_close + code + name` 用交易规则算）。
- limit 截断时在 `gap` 明说，且 summary 只基于截断后的帧——不让调用方把
  「前 N 帧的极值」当成整个窗口的极值。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from app.marketdata.application.sync import latest_trading_day
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, missing
from app.shared.kernel.time import combine_cn, now_cn, to_cn, trade_date_of
from app.shared.kernel.trading_rules import limit_prices, normalize_code

RepoScope = Callable[[], AbstractAsyncContextManager[object]]
IntervalProvider = Callable[[], float]

DEFAULT_START_TIME = time(9, 15)
DEFAULT_END_TIME = time(9, 25)
DEFAULT_LIMIT = 200
MAX_LIMIT = 600
#: 09:20 可撤单期结束的边界，summary 的 jump_at_0920 以它前后最近一帧比较。
JUMP_BOUNDARY = time(9, 20)
#: delta_pct 保留 6 位小数（ratio），避免 Decimal 除法拖出 28 位尾数。
DELTA_QUANT = Decimal("0.000001")

EVIDENCE = (
    "本地 auction_frame（新浪/腾讯竞价过程帧，09:15–09:25 按配置间隔采集；"
    "trade_date={day}）；summary 由本次返回的帧现算；09:25 定盘价见 auction_get"
)


class GetAuctionProcess:
    """单票某交易日的竞价过程帧 + 现算摘要。"""

    def __init__(
        self,
        repo_scope: RepoScope,
        *,
        interval_seconds: float = 20.0,
        interval_provider: IntervalProvider | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError(f"auction_process_interval_seconds 必须为正数：{interval_seconds}")
        self._repo_scope = repo_scope
        # `interval_seconds` 是注册默认值（`settings.auction_process_interval_seconds`）；
        # `interval_provider` 是运行时真值，由 main 注入后台采集开关的同一份配置，
        # 每次 execute 取一次快照 → 管理员改完间隔下一次查询就按新值算覆盖率。
        self._interval = float(interval_seconds)
        self._interval_provider = interval_provider

    def _current_interval(self) -> float:
        """当前采集间隔（秒）；provider 缺省/取不到/非正数时退回注册默认值。

        配置表被手写脏值不该让读接口 500：这里只影响「应有几帧」的对照基准，
        退回注册默认仍比报错有用。
        """
        if self._interval_provider is None:
            return self._interval
        try:
            value = float(self._interval_provider())
        except (TypeError, ValueError):
            return self._interval
        return value if value > 0 else self._interval

    async def execute(
        self,
        code: str,
        *,
        trade_date: date | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = DEFAULT_LIMIT,
        now: datetime | None = None,
    ) -> ToolResult:
        normalized = normalize_code(code)
        day = trade_date or latest_trading_day(trade_date_of(now or now_cn()))
        start = _parse_time(start_time, "start_time", DEFAULT_START_TIME)
        end = _parse_time(end_time, "end_time", DEFAULT_END_TIME)
        if end <= start:
            raise InvalidArgument(f"end_time({end:%H:%M:%S}) 必须晚于 start_time({start:%H:%M:%S})")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidArgument(f"limit 必须在 1–{MAX_LIMIT} 之间：{limit}")

        start_at = combine_cn(day, start)
        end_at = combine_cn(day, end)
        # 多取一帧只用于判断「是不是被 limit 截断」，返回给调用方的仍是 limit 帧内。
        async with self._repo_scope() as repo:
            rows = await repo.search_frames(  # type: ignore[attr-defined]
                trade_date=day,
                code=normalized,
                start_at=start_at,
                end_at=end_at,
                limit=limit + 1,
            )
            name = await repo.stock_name(normalized)  # type: ignore[attr-defined]

        evidence = EVIDENCE.format(day=day.isoformat())
        if not rows:
            gap = f"auction_process.empty:{normalized}；{day.isoformat()} "
            gap += f"{start:%H:%M}–{end:%H:%M} 没有竞价过程帧"
            if trade_date is not None and not is_trading_day(day):
                gap += "（该日不是交易日）"
            else:
                gap += "（未采集/已过保留期/源端未返回，不是 0）"
            return missing(gap, evidence=evidence, as_of=now_cn())

        truncated = len(rows) > limit
        frames = rows[:limit]
        interval = self._current_interval()
        expected = _expected_frames(start, end, interval)
        as_of = frames[-1]["captured_at"]

        fact = {
            "code": normalized,
            "name": name,
            "trade_date": day.isoformat(),
            "frame_count": len(frames),
            "expected_frames": expected,
            "frames": [_frame_payload(row) for row in frames],
            "summary": _summarize(frames, normalized, name),
        }

        gaps: list[str] = []
        if truncated:
            gaps.append(
                f"已按 limit={limit} 截断（窗口内还有帧未返回），summary 只基于前 {limit} 帧"
            )
        else:
            miss = expected - len(frames)
            if miss > 0:
                gaps.append(
                    f"缺 {miss} 帧（{start:%H:%M}–{end:%H:%M} 按 {interval:g}s 间隔"
                    f"应有 {expected} 帧，实际 {len(frames)}）"
                )
        blank = sum(1 for row in frames if row.get("unmatched_volume") is None)
        if blank:
            side_blank = sum(1 for row in frames if row.get("unmatched_side") is None)
            note = f"未匹配量源端不可得（{blank}/{len(frames)} 帧）"
            if side_blank:
                note += "，未匹配方向同样缺失"
            gaps.append(note)
        if name is None:
            gaps.append("securities 无该票名称")

        # 有缺口也返回 fact（数据能看，只是不完整），gap 说明缺什么——不是 missing。
        return ToolResult(
            fact=fact, gap="；".join(gaps) if gaps else None, evidence=evidence, as_of=as_of
        )


def _parse_time(value: str | None, field: str, default: time) -> time:
    """接受 `HH:MM` / `HH:MM:SS`；格式不对直接拒，别把脏参数静默当默认值。"""
    if value is None:
        return default
    try:
        return time.fromisoformat(value.strip())
    except ValueError as exc:
        raise InvalidArgument(f"{field} 格式应为 HH:MM 或 HH:MM:SS：{value!r}") from exc


def _expected_frames(start: time, end: time, interval_seconds: float) -> int:
    """时段长度 ÷ 采集间隔，向下取整（09:15–09:25 / 20s = 30 帧），至少 1。"""
    seconds = (
        end.hour * 3600
        + end.minute * 60
        + end.second
        - (start.hour * 3600 + start.minute * 60 + start.second)
    )
    return max(1, math.floor(seconds / interval_seconds))


def _level(price: Decimal | None, volume: int | None) -> list[Decimal | int | None] | None:
    """五档一档：`[价, 量]`；两端都缺才是没有一个价位，不补 0。"""
    if price is None and volume is None:
        return None
    return [price, volume]


def _frame_payload(row: dict) -> dict:
    captured = row.get("captured_at")
    t = to_cn(captured).strftime("%H:%M:%S") if captured is not None else None
    return {
        "t": t,
        "match_price": row.get("match_price"),
        "match_volume": row.get("match_volume"),
        "match_amount": row.get("match_amount"),
        "unmatched_volume": row.get("unmatched_volume"),
        "unmatched_side": row.get("unmatched_side"),
        "bid1": _level(row.get("bid1_price"), row.get("bid1_volume")),
        "ask1": _level(row.get("ask1_price"), row.get("ask1_volume")),
        "prev_close": row.get("prev_close"),
        "change_pct": row.get("change_pct"),
    }


def _summarize(rows: list[dict], code: str, name: str | None) -> dict:
    prices = [row["match_price"] for row in rows if row.get("match_price") is not None]
    volumes = [row["match_volume"] for row in rows if row.get("match_volume") is not None]
    prev_close = next(
        (row["prev_close"] for row in rows if row.get("prev_close") is not None), None
    )

    boundary = combine_cn(_row_day(rows), JUMP_BOUNDARY)
    before = None
    after = None
    for row in rows:
        captured = row.get("captured_at")
        if captured is None or row.get("match_price") is None:
            continue
        if to_cn(captured) < boundary:
            before = row["match_price"]
        elif after is None:
            after = row["match_price"]
    delta_pct = None
    if before is not None and after is not None and before != 0:
        delta_pct = ((after - before) / before).quantize(DELTA_QUANT)

    return {
        "first_price": prices[0] if prices else None,
        "last_price": prices[-1] if prices else None,
        "high": max(prices) if prices else None,
        "low": min(prices) if prices else None,
        "jump_at_0920": {"before": before, "after": after, "delta_pct": delta_pct},
        "peak_volume": max(volumes) if volumes else None,
        "touched_limit_up": _touched_limit_up(prices, prev_close, code, name),
    }


def _row_day(rows: list[dict]) -> date:
    """09:20 边界必须落在查询那一天；trade_date 列一定在（PK 之一）。"""
    day = rows[0].get("trade_date")
    if isinstance(day, datetime):
        day = day.date()
    if not isinstance(day, date):
        raise InvalidArgument("auction_frame 行缺 trade_date，无法定位 09:20 边界")
    return day


def _touched_limit_up(
    prices: list[Decimal], prev_close: Decimal | None, code: str, name: str | None
) -> bool | None:
    """是否曾触及涨停价；昨收/涨跌幅规则拿不到时返回 None，不猜 False。"""
    if not prices or prev_close is None:
        return None
    try:
        up = limit_prices(prev_close, code, name).up
    except (InvalidOperation, ValueError):
        return None
    if up is None:
        return None
    return any(price >= up for price in prices)
