"""个股分时读用例：当日走实时（klt=1），历史走库（klt=5），库空回退实时补取。

口径：
- 分时横轴是**固定槽位**（9:30–11:30 + 13:01–15:00 共 241 个 1 分钟点），没有 bar 的
  分钟留空；前端按 `bar_time` 落槽，不能把点挤在一起（否则午休会被画成直线）。
- 库里存的是 klt=5，`fact.klt` 如实返回，不谎称 1 分钟。
- 昨收取 `kline_daily` 里**严格早于当日**的最后一根收盘价（分时基准线），
  取不到给 `None`，不编 0。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date
from decimal import Decimal

from app.marketdata.domain.ports import KlinePort, MinutePort, TradingCalendarPort
from app.shared.infra.calendar import NoTradingDayError
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import CN_TZ, now_cn, now_utc, trade_date_of
from app.shared.kernel.trading_rules import normalize_code

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

# 分时横轴固定 241 个 1 分钟点（9:30–11:30 + 13:01–15:00）
TODAY_BAR_COUNT = 241
# 回补历史日：东财 klt=1 单次上限 1000 根，约覆盖最近 4 个交易日
FALLBACK_BAR_COUNT = 1000
# 取昨收时多要几根日线，避免当日/停牌导致取不到前一根
PREV_CLOSE_BAR_COUNT = 5


class GetMinuteBars:
    def __init__(
        self,
        port: MinutePort,
        kline_port: KlinePort,
        repo_scope: RepoScope,
        calendar: TradingCalendarPort,
    ) -> None:
        self._port = port
        self._kline_port = kline_port
        self._repo_scope = repo_scope
        self._calendar = calendar

    async def execute(self, code: str, *, trade_date: date | None = None) -> ToolResult:
        c = _normalize(code)
        today = trade_date_of(now_cn())
        target = trade_date or today
        if target > today:
            raise InvalidArgument(f"trade_date 不能晚于今天（{today.isoformat()}）")

        prev_close = await self._prev_close(c, target)
        if target == today:
            # 当日：实时优先（盘中才有值；盘后上游给的是最近一个交易日的分时）
            bars, evidence = await self._from_port(c, target, count=TODAY_BAR_COUNT)
            return self._result(c, target, bars, prev_close, evidence, source="eastmoney")

        async with self._repo_scope() as repo:
            rows = await repo.list_minute_bars(c, target)  # type: ignore[attr-defined]
        if rows:
            ordered = sorted(rows, key=lambda row: row["bar_time"])
            return self._result(
                c,
                target,
                [_db_bar(row) for row in ordered],
                prev_close,
                f"kline_minute（klt={ordered[0]['klt']}，本地库）",
                source="kline_minute",
            )

        # 历史日库里没有：回一次实时补取（东财只回最近几个交易日的 1 分钟线）
        bars, evidence = await self._from_port(c, target, count=FALLBACK_BAR_COUNT)
        if bars:
            return self._result(
                c, target, bars, prev_close, f"实时补取：{evidence}", source="eastmoney"
            )
        return missing(
            f"{c} 在 {target.isoformat()} 无分时数据"
            f"（{await self._trading_day_hint(target)}）",
            evidence=evidence or "kline_minute 与东财 minute kline 都没有该日数据",
            as_of=now_utc(),
        )

    async def _from_port(
        self, code: str, target: date, *, count: int
    ) -> tuple[list[dict], str]:
        """实时取 1 分钟线，只留 `target` 当天的 bar。"""
        try:
            raw = await self._port.get_minute_bars(code, klt=1, count=count)
        except DataUnavailable as exc:
            return [], f"东财 minute kline 取数失败：{exc}"
        kept = [
            bar.to_payload()
            for bar in sorted(raw, key=lambda bar: bar.bar_time)
            if trade_date_of(bar.bar_time.astimezone(CN_TZ)) == target
        ]
        return kept, "东财 push2his kline/get klt=1（1 分钟）"

    def _result(
        self,
        code: str,
        target: date,
        bars: list[dict],
        prev_close: Decimal | None,
        evidence: str,
        *,
        source: str,
    ) -> ToolResult:
        if not bars:
            return missing(
                f"{code} 在 {target.isoformat()} 没有分钟线（停牌 / 未开盘 / 上游限流）",
                evidence=evidence,
                as_of=now_utc(),
            )
        return ok(
            {
                "code": code,
                "trade_date": target.isoformat(),
                "klt": bars[0].get("klt", 1),
                "bars": bars,
                "prev_close": None if prev_close is None else str(prev_close),
                "source": source,
            },
            evidence=evidence,
            as_of=now_utc(),
        )

    async def _prev_close(self, code: str, target: date) -> Decimal | None:
        """昨收：`kline_daily` 里严格早于 `target` 的最后一根收盘价。取不到给 None。"""
        try:
            bars = await self._kline_port.get_kline_daily(
                code, count=PREV_CLOSE_BAR_COUNT, adjust="qfq"
            )
        except (DataUnavailable, InvalidArgument):
            return None
        earlier = [bar for bar in bars if bar.trade_date < target]
        if not earlier:
            return None
        return max(earlier, key=lambda bar: bar.trade_date).close

    async def _trading_day_hint(self, target: date) -> str:
        """gap 里的原因说明：非交易日 vs 交易日但库里没采。"""
        try:
            calendar = await self._calendar.get_calendar()
            if not calendar.is_trading_day(target):
                return "该日不是交易日"
        except NoTradingDayError:
            return "交易日历为空，无法判断是否交易日"
        except DataUnavailable:
            return "交易日历不可用，无法判断是否交易日"
        return "交易日但库内无 5 分钟线（采集只覆盖池子并集 + 自选持仓）"


def _db_bar(row: dict) -> dict:
    """库行 → 与实时 bar 同构的 payload（Decimal 由 ToolResult 统一转字符串）。"""
    return {
        "bar_time": row["bar_time"],
        "open": row["open"],
        "high": row["high"],
        "low": row["low"],
        "close": row["close"],
        "volume": row["volume"],
        "amount": row["amount"],
        "klt": row["klt"],
        "source": row["source"],
    }


def _normalize(code: str) -> str:
    if not (code or "").strip():
        raise InvalidArgument("证券代码不能为空")
    return normalize_code(code)
