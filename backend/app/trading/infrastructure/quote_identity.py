"""行情身份护栏：交易侧取价必须证明「拿到的是这只股票、这个价」。

事故背景（2026-12-04 09:26，600459 贵研铂业）：竞价时段触发/撮合拿到的「600459
行情」实际是 600601 方正科技的价格与盘口。委托价 9.00 = 600601 昨收 10.00 × 0.9，
成交价 9.99 = 600601 竞价买一；两笔价格都落在 600601 的涨跌停区间内，所以下单校验
（`price_band.check_price`）和撮合两道关都判「合法」。**用错行情算出来的涨跌停必然
自洽，只校验板内永远拦不住。**

本模块补两层外部事实校验（都不依赖行情自己算出来的数）：

1. **身份断言**：返回行情的 `code` 必须等于请求的 `code`。批量取价还要求返回的
   代码都在请求集合内（防串号、防多余）。
2. **收盘锚点**：`quote.prev_close` 必须与库内 `kline_daily` 该 code 最近一个已收盘
   交易日的 `close` 对得上（相对偏离 ≤ `max_prev_close_deviation`，默认 20%）。
   这是唯一能戳穿「自洽错价」的外部锚点——事故里 10.00 vs 15.55 偏离 35%。

兜底口径（宁可不取价，不放过错价）：
- **拿不到锚点**（新上市首日、长期停牌后复牌、库内缺日线、锚点查询失败）→ 拒绝本次
  行情，抛 `DataUnavailable(code="quote.anchor_missing")`。
  代价是这一轮不触发，下一轮/补齐日线后还能恢复；错价的代价是一笔无法撤销的坏单。
- **除权除息日**：交易所会把昨收调整到除权价，极端大比例送转可能让真实昨收与上一根
  未复权日线收盘偏离超过 20%，本护栏会误拒。方向是安全的（漏撮），需要时把
  `quote_identity_max_prev_close_deviation` 调大，或临时关 `quote_identity_enabled`。
- 开关与阈值由 `Settings.quote_identity_*` 提供；生产装配见
  `app/trading/infrastructure/container.py`。

口径复用项目现有的日志（`logger.warning`）+ 抛出带稳定 `code` 的 `DataUnavailable`，
撮合轮次会把它写进 `MatchSummary.skipped`（`{code}:{reason}`），不另造指标设施。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import NoReturn, Protocol

from sqlalchemy import and_, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.models import Quote
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

DEFAULT_MAX_PREV_CLOSE_DEVIATION = Decimal("0.20")

#: 跨域只读投影：trading 不 import marketdata 的 ORM，只认表名 + 字段。
_KLINE_DAILY = table(
    "kline_daily",
    column("code"),
    column("trade_date"),
    column("close"),
)

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class CloseAnchorPort(Protocol):
    """库内收盘价锚点（只读）。拿不到返回空映射，不返回 0。"""

    async def last_closes(
        self, codes: Iterable[str], *, before: date
    ) -> Mapping[str, Decimal]: ...


class SqlCloseAnchor:
    """PostgreSQL `kline_daily` 收盘价锚点：取 `before` 之前最近一根日线的 close。

    锚点查询走 `(code, trade_date)` 主键索引，单次批量最多几十个代码，不需要额外缓存；
    缓存反而会把「刚补齐日线但还没过期」的窗口变成误拒。
    """

    def __init__(self, session_scope: SessionScope) -> None:
        self._session_scope = session_scope

    async def last_closes(
        self, codes: Iterable[str], *, before: date
    ) -> Mapping[str, Decimal]:
        normalized = {normalize_code(code) for code in codes}
        if not normalized:
            return {}
        latest = (
            select(
                _KLINE_DAILY.c.code.label("code"),
                func.max(_KLINE_DAILY.c.trade_date).label("trade_date"),
            )
            .where(
                _KLINE_DAILY.c.code.in_(normalized),
                _KLINE_DAILY.c.trade_date < before,
            )
            .group_by(_KLINE_DAILY.c.code)
            .subquery()
        )
        stmt = select(latest.c.code, _KLINE_DAILY.c.close).join(
            _KLINE_DAILY,
            and_(
                _KLINE_DAILY.c.code == latest.c.code,
                _KLINE_DAILY.c.trade_date == latest.c.trade_date,
            ),
        )
        async with self._session_scope() as session:
            rows = (await session.execute(stmt)).all()
        return {
            str(code): Decimal(str(close))
            for code, close in rows
            if close is not None and Decimal(str(close)) > 0
        }


@dataclass(frozen=True, slots=True)
class QuoteIdentityPolicy:
    """护栏开关与阈值；`enabled=False` 时退回事故前的裸取价（仅应急）。"""

    enabled: bool = True
    max_prev_close_deviation: Decimal = DEFAULT_MAX_PREV_CLOSE_DEVIATION


class QuoteIdentityGuard:
    """单只 / 批量行情的身份与昨收锚点校验。

    无状态（除策略与锚点端口），可直接单测；校验失败只抛 `DataUnavailable`，
    调用方（`MarketDataMarketAdapter`）不需要也不应该降级使用坏行情。
    """

    def __init__(
        self, *, policy: QuoteIdentityPolicy, anchor: CloseAnchorPort
    ) -> None:
        self._policy = policy
        self._anchor = anchor

    async def verify(self, requested: str, quote: Quote) -> None:
        """单只行情：身份或锚点任一不通过就抛 `DataUnavailable`。"""
        if not self._policy.enabled:
            return
        self._assert_identity(requested, quote)
        before = trade_date_of(quote.as_of)
        anchors = await self._load_anchors([requested], before)
        problem = self._anchor_problem(quote, anchors)
        if problem is not None:
            self._reject(
                problem,
                quote.code,
                f"prev_close={quote.prev_close} 库内收盘={anchors.get(normalize_code(quote.code))}",
            )

    async def filter_batch(
        self, requested: Sequence[str], quotes: Mapping[str, Quote]
    ) -> dict[str, Quote]:
        """批量行情：剔除身份不符、多余代码、锚点对不上的条目（逐条记 warning）。"""
        if not self._policy.enabled:
            return dict(quotes)
        wanted = {normalize_code(code) for code in requested}
        survivors: dict[str, Quote] = {}
        for key, quote in quotes.items():
            returned = normalize_code(quote.code)
            if normalize_code(key) != returned:
                self._log_reject(
                    "quote.identity_mismatch",
                    quote.code,
                    f"批量结果的键 {key} 与行情代码 {returned} 不一致",
                )
                continue
            if returned not in wanted:
                self._log_reject(
                    "quote.identity_extra",
                    returned,
                    f"返回的代码不在请求集合 {sorted(wanted)} 内",
                )
                continue
            survivors[key] = quote
        if not survivors:
            return {}

        before_by_code = {
            key: trade_date_of(quote.as_of) for key, quote in survivors.items()
        }
        anchors: dict[date, Mapping[str, Decimal]] = {}
        for before in set(before_by_code.values()):
            codes = [key for key, d in before_by_code.items() if d == before]
            anchors[before] = await self._load_anchors(codes, before)

        kept: dict[str, Quote] = {}
        for key, quote in survivors.items():
            by_code = anchors[before_by_code[key]]
            problem = self._anchor_problem(quote, by_code)
            if problem is not None:
                self._log_reject(
                    problem,
                    quote.code,
                    f"prev_close={quote.prev_close} 库内收盘={by_code.get(normalize_code(quote.code))}",
                )
                continue
            kept[key] = quote
        return kept

    def verify_book(self, requested: str, returned: str) -> None:
        """五档身份：盘口代码必须等于请求代码（成交价直接取自档位价）。"""
        if not self._policy.enabled:
            return
        expected = normalize_code(requested)
        actual = normalize_code(returned)
        if actual != expected:
            self._reject(
                "book.identity_mismatch",
                returned,
                f"请求 {expected}，返回 {actual}",
            )

    def _assert_identity(self, requested: str, quote: Quote) -> None:
        expected = normalize_code(requested)
        returned = normalize_code(quote.code)
        if returned != expected:
            self._reject(
                "quote.identity_mismatch",
                quote.code,
                f"请求 {expected}，返回 {returned}（{quote.name}）",
            )

    def _anchor_problem(
        self, quote: Quote, anchors: Mapping[str, Decimal]
    ) -> str | None:
        if quote.prev_close <= 0:
            return "quote.no_prev_close"
        anchor = anchors.get(normalize_code(quote.code))
        if anchor is None:
            return "quote.anchor_missing"
        deviation = abs(quote.prev_close - anchor) / anchor
        if deviation > self._policy.max_prev_close_deviation:
            return "quote.anchor_deviation"
        return None

    async def _load_anchors(
        self, codes: Sequence[str], before: date
    ) -> Mapping[str, Decimal]:
        try:
            return await self._anchor.last_closes(codes, before=before)
        except Exception as exc:  # noqa: BLE001 - 锚点查不到按「拿不到锚点」处理
            # 锚点库故障时不能放行：这正是护栏要挡的「无法证明行情身份」场景。
            # 记 warning 后交给调用方按缺失锚点拒绝，单只失败不拖垮整轮撮合。
            logger.warning("行情锚点查询失败，按缺失锚点拒绝: %s: %s", type(exc).__name__, exc)
            return {}

    def _log_reject(self, reason: str, code: str, detail: str) -> None:
        logger.warning("行情身份校验拒绝 code=%s reason=%s %s", code, reason, detail)

    def _reject(self, reason: str, code: str, detail: str) -> NoReturn:
        self._log_reject(reason, code, detail)
        raise DataUnavailable(
            f"{code} 行情未通过身份校验（{reason}）：{detail}", code=reason
        )
