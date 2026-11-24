"""盘面情绪：把三池 + 前一日情绪拼成一张「今天什么天气」的结论。

数字全部在 domain/sentiment.py 里算，这里只负责取数与降级：
- 三池走 `LockedFirstSnapshot`：盘后读库，盘中打实时源；
- 前一日情绪与昨日涨停清单读 `emotion_daily` / `zt_pool`，读不到就降级（指标留空，不臆造 0）。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.marketdata.domain.ports import QuotePort
from app.marketdata.domain.sentiment import (
    EmotionBoard,
    build_ladder,
    build_metrics,
    build_weather,
    judge_sentiment,
)
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

EmotionLookup = Callable[[date], Awaitable[dict | None]]
ZtCodesLookup = Callable[[date], Awaitable[list[str]]]


class GetEmotion:
    """`GET /market/emotion` 的用例；盘中每次现算，收盘后另有定时任务落库。"""

    def __init__(
        self,
        *,
        zt_pool,
        zb_pool,
        dt_pool,
        quotes: QuotePort | None = None,
        load_emotion: EmotionLookup | None = None,
        load_zt_codes: ZtCodesLookup | None = None,
        calendar=None,
    ) -> None:
        self._zt_pool = zt_pool
        self._zb_pool = zb_pool
        self._dt_pool = dt_pool
        self._quotes = quotes
        self._load_emotion = load_emotion
        self._load_zt_codes = load_zt_codes
        self._calendar = calendar

    async def execute(self, *, trade_date: date | None = None, now=None) -> ToolResult:
        moment = now or now_cn()
        self.last_board: EmotionBoard | None = None
        notes: list[str] = []
        zt_result = await self._zt_pool.execute(trade_date)
        zt = zt_result.fact
        if not zt or not zt.get("stocks"):
            # `ToolResult.missing` 的第一个位置参数就叫 `gap`（见
            # `shared/kernel/result.py`），再传 `gap=` 会 `TypeError: got multiple
            # values`。`gap` 契约是 `str | None` 且前端原样展示给用户
            # （`emotion-summary.tsx` 渲染「情绪数据暂不可用：{gap}」），所以这里给
            # 中文说明而不是错误码，也绝不能传 list。
            return ToolResult.missing("本地库与上游都没有涨停数据", as_of=moment)
        day = date.fromisoformat(str(zt["trade_date"])) if zt.get("trade_date") else moment.date()
        zb = (await self._zb_pool.execute(day)).fact or {}
        dt = (await self._dt_pool.execute(day)).fact or {}
        zb_stocks = zb.get("stocks") or []
        dt_stocks = dt.get("stocks") or []
        zt_stocks = zt["stocks"]
        if not zb_stocks:
            notes.append("炸板池为空：可能真的没炸板，也可能上游缺数据")
        if not dt_stocks:
            notes.append("跌停池为空：同上")

        ladder = build_ladder(zt_stocks)
        max_board = max((level.days for level in ladder), default=1)
        ladder_2plus = sum(level.count for level in ladder if level.days >= 2)
        seal_ratios = [
            _dec(stock.get("seal_ratio")) if isinstance(stock, dict) else getattr(stock, "seal_ratio", None)
            for stock in zt_stocks
        ]
        seal_ratios = [value for value in seal_ratios if value is not None]

        prev_day = await self._previous_day(day, notes)
        prev = await self._load_emotion(prev_day) if self._load_emotion else None
        prev_zt_count = int(prev["zt_count"]) if prev and prev.get("zt_count") is not None else None
        previous_codes = await self._load_zt_codes(prev_day) if self._load_zt_codes else []
        today_codes = {_code(stock) for stock in zt_stocks}
        promotions = len(today_codes.intersection(previous_codes)) if previous_codes else None
        premium, prev_red_rate = await self._premium(prev_day, notes)

        metrics = build_metrics(
            zt_count=len(zt_stocks),
            zb_count=len(zb_stocks),
            dt_count=len(dt_stocks),
            max_board=max_board,
            prev_zt_count=prev_zt_count,
            seal_ratios=seal_ratios,
            promotions=promotions,
            ladder_2plus=ladder_2plus,
            premium=premium,
        )
        sentiment = judge_sentiment(metrics)
        weather = build_weather(
            zt_stocks=zt_stocks,
            zb_stocks=zb_stocks,
            prev_red_rate=prev_red_rate,
        )
        zb_rate = None
        if zt_stocks:
            zb_rate = (Decimal(len(zb_stocks)) / Decimal(len(zt_stocks))).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        board = EmotionBoard(
            trade_date=day,
            zt_count=len(zt_stocks),
            zb_count=len(zb_stocks),
            dt_count=len(dt_stocks),
            max_board=max_board,
            ladder=ladder,
            zb_rate=zb_rate,
            promote_rate=Decimal(metrics["promote_rate"]) if metrics.get("promote_rate") else None,
            premium_avg=premium,
            sentiment=sentiment,
            metrics=metrics,
            weather=weather,
            warnings=tuple(notes),
        )
        self.last_board = board
        return ToolResult.ok_result(
            board.to_payload(),
            as_of=moment,
            evidence="三池全量 + 前一日 emotion_daily（读不到则环比留空）",
            notes=notes,
        )

    async def _previous_day(self, day: date, notes: list[str]) -> date:
        """上一个交易日：适配器是 async 的（`get_calendar()`），取出 TradingCalendar 再回退一天。"""
        if self._calendar is None:
            return day
        try:
            calendar = self._calendar
            if hasattr(calendar, "get_calendar"):
                calendar = await calendar.get_calendar()
            return calendar.prev_trading_day(day)
        except Exception:  # pragma: no cover - 日历缺口不该拖垮情绪接口
            logger.exception("解析上一个交易日失败")
            notes.append("上一个交易日未知，环比指标留空")
            return day

    async def _premium(
        self, prev_day: date, notes: list[str]
    ) -> tuple[Decimal | None, Decimal | None]:
        """昨日涨停股今天的平均涨幅与红盘率：打板赚钱效应的两个代理。"""
        if self._quotes is None or self._load_zt_codes is None:
            return None, None
        try:
            codes = [code for code in await self._load_zt_codes(prev_day) if code][:300]
        except Exception:  # pragma: no cover - 仓储异常不该拖垮情绪接口
            logger.exception("读取昨日涨停清单失败")
            return None, None
        if not codes:
            return None, None
        try:
            quotes = await self._quotes.get_quotes(codes)
        except Exception:
            logger.exception("批量取昨日涨停股行情失败")
            notes.append("昨日涨停股行情缺失，打板溢价未计算")
            return None, None
        if isinstance(quotes, dict):
            quotes = list(quotes.values())
        changes = [
            getattr(quote, "change_pct", None)
            for quote in quotes
            if getattr(quote, "change_pct", None) is not None
        ]
        if not changes:
            notes.append("昨日涨停股行情缺失，打板溢价未计算")
            return None, None
        average = (sum(changes) / Decimal(len(changes))).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        reds = sum(1 for value in changes if value > 0)
        red_rate = (Decimal(reds) / Decimal(len(changes))).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        return average, red_rate


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _code(stock) -> str:
    return stock.get("code", "") if isinstance(stock, dict) else getattr(stock, "code", "")
