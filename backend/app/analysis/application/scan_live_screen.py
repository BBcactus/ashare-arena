"""盘中全市场箱体突破扫描（analysis application，S2）。

一拍做四件事：

1. **时段闸门**：连续竞价 + 09:35 之后 + 交易日；不满足直接 `ran=False` 返回，
   不打上游、不写表；
2. **箱体**：`LiveScreenHistoryPort.load()` 现算最近 20 根已完成日线
   （`T-20..T-1`，`HAVING count(*) = 20`，与 `SqlLiveScreenStore` 同口径）；
3. **快照**：注入 `GetLiveScreenQuotes`（marketdata 用例，clist 全市场分页），
   analysis 自己不碰 HTTP；
4. **求值 + 落表 + 发事件**：`live_patterns` 判定 C1–C7 → `screen_live_hit`
   幂等 upsert → 只对 `event_published_at IS NULL` 的行发 `market.box_breakout`，
   发成功回写。失败时整笔回滚，下一拍按 NULL 行补发（dedupe 保证不重复）。

口径与决策见 `docs/design/live-market-screen.md` §3–§7。

依赖的 port 都由 main 装配注入，单元测试传假实现即可：

- `LiveScreenHistoryPort` / `LiveHitStore`：`SqlLiveScreenStore`（S1）；
- `LiveScreenQuotePort`：`GetLiveScreenQuotes`（签名一致）；
- `TradingCalendarPort`：`marketdata.calendar`；
- `EventPublisherPort`：`PublishEvent`（与 store 同 session）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Protocol

from app.analysis.domain.live_patterns import (
    BOX_BREAKOUT_20,
    LiveMatch,
    LivePatternSpec,
    LiveScreenRow,
    LiveThresholds,
    get_live_pattern,
)
from app.analysis.domain.live_screen import (
    LiveScreenHistory,
    LiveScreenHit,
)
from app.shared.events.domain.models import NewEvent
from app.shared.infra.calendar import NoTradingDayError
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import (
    CN_TZ,
    is_continuous_trading,
    now_cn,
    trade_date_of,
)

if TYPE_CHECKING:  # 只用于类型标注，运行时不 import 对端领域
    from app.marketdata.domain.models import LiveScreenQuoteBatch
    from app.marketdata.domain.ports import TradingCalendarPort

#: `screen_live_hit.pattern` 与事件 payload.pattern 的取值。
PATTERN = BOX_BREAKOUT_20
#: 平台广播事件：命中只发一次（dedupe `screen:{pattern}:{day}:{code}`）。
EVENT_TYPE = "market.box_breakout"

#: 箱体窗口（与 indicators.box_*_20 / SqlLiveScreenStore.BOX_BARS 一致）。
BOX_BARS = 20

#: 早于这个时点不跑：开盘 5 分钟量比样本太少、集合竞价残量会让量比虚高。
DEFAULT_START = time(9, 35)

#: 事件 payload / 落库字段的 Decimal 精度（与迁移里的 numeric(7,4) 对齐）。
_RATIO_QUANT = Decimal("0.0001")


class LiveScreenHistoryPort(Protocol):
    """箱体读路径（`SqlLiveScreenStore` 实现）。"""

    async def latest_trade_date(self) -> date | None: ...

    async def load(self, prev_trade_dates: Sequence[date]) -> LiveScreenHistory: ...


class LiveHitStore(Protocol):
    """命中落库 + 补发依据（`SqlLiveScreenStore` 实现）。"""

    async def upsert(self, row: LiveScreenHit) -> None: ...

    async def list_unpublished(
        self, trade_date: date, pattern: str
    ) -> list[LiveScreenHit]: ...

    async def mark_published(
        self,
        trade_date: date,
        pattern: str,
        codes: Sequence[str],
        *,
        published_at: datetime | None = None,
    ) -> int: ...


class LiveScreenQuotePort(Protocol):
    """与 `GetLiveScreenQuotes.execute` 同签名；装配时注入 marketdata 用例。"""

    async def execute(self, codes: Sequence[str]) -> LiveScreenQuoteBatch: ...


class EventPublisherPort(Protocol):
    """只用到 `PublishEvent.execute`；测试可传假发布器。"""

    async def execute(
        self,
        event: NewEvent,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class ScanCoverage:
    """这一拍的覆盖率（缺数据不当 0，全部落进 task_run）。"""

    requested: int = 0
    quotes: int = 0
    failed_batches: int = 0
    price_missing: int = 0
    volume_ratio_missing: int = 0
    history_short: int = 0

    @property
    def ratio(self) -> float | None:
        if self.requested <= 0:
            return None
        return round(self.quotes / self.requested, 4)

    def to_payload(self) -> dict[str, object]:
        return {
            "requested": self.requested,
            "quotes": self.quotes,
            "ratio": self.ratio,
            "failed_batches": self.failed_batches,
            "price_missing": self.price_missing,
            "volume_ratio_missing": self.volume_ratio_missing,
            "history_short": self.history_short,
        }


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """一拍的结果；`to_dict()` 原样进 `task_run.payload`（任务页可见）。"""

    ran: bool
    skipped: str | None = None
    hits: int = 0
    coverage: ScanCoverage = field(default_factory=ScanCoverage)
    as_of: datetime | None = None
    gaps: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "hits": self.hits,
            "coverage": self.coverage.to_payload(),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "gaps": dict(self.gaps),
        }


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _as_cn(moment: datetime) -> datetime:
    """假时钟 / 测试传 naive 时间时按北京时间解释，避免和上游 as_of 比较报错。"""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=CN_TZ)


class ScanLiveScreen:
    """一拍全市场扫描；调用方（调度 job）负责 session 生命周期与 commit。"""

    def __init__(
        self,
        history: LiveScreenHistoryPort,
        quotes: LiveScreenQuotePort,
        store: LiveHitStore,
        events: EventPublisherPort,
        calendar: TradingCalendarPort,
        *,
        pattern: LivePatternSpec | None = None,
        thresholds: LiveThresholds | None = None,
        start: time = DEFAULT_START,
        interval_seconds: float = 180.0,
    ) -> None:
        spec = pattern or get_live_pattern(PATTERN)
        if spec is None:  # 注册表被改坏时尽早炸，不要静默扫出 0 命中
            raise InvalidArgument(f"未注册的盘中形态 {PATTERN}")
        if interval_seconds <= 0:
            raise InvalidArgument("interval_seconds 必须为正")
        self._history = history
        self._quotes = quotes
        self._store = store
        self._events = events
        self._calendar = calendar
        self._pattern = spec
        self._thresholds = thresholds or LiveThresholds()
        self._start = start
        self._interval_seconds = interval_seconds

    async def execute(self, *, now: datetime | None = None) -> ScanOutcome:
        moment = _as_cn(now or now_cn())
        gate = await self._gate(moment)
        if gate is not None:
            return gate

        day = trade_date_of(moment)
        calendar = await self._calendar.get_calendar()
        try:
            prev = calendar.prev_trading_day(day)
            window = calendar.trading_days_between(
                calendar.shift(prev, -(BOX_BARS - 1)), prev
            )
        except (NoTradingDayError, DataUnavailable):  # 日历为空/覆盖不到 20 天：整拍跳过
            return ScanOutcome(ran=False, skipped="calendar_short")
        if len(window) != BOX_BARS:
            return ScanOutcome(ran=False, skipped="calendar_short")

        latest = await self._history.latest_trade_date()
        if latest is None:
            return ScanOutcome(ran=False, skipped="no_history")
        if latest != prev:
            return ScanOutcome(
                ran=False,
                skipped="prev_bar_stale",
                gaps={"screen_live.prev_bar_stale": latest.isoformat()},
            )

        history = await self._history.load(window)
        if not history.rows:
            return ScanOutcome(ran=False, skipped="no_history")

        try:
            batch = await self._quotes.execute(tuple(history.by_code()))
        except DataUnavailable as exc:
            return ScanOutcome(
                ran=False,
                skipped="data_unavailable",
                gaps={"screen_live.quote_batch_failed": str(exc)},
            )

        stale_after = moment - timedelta(seconds=2 * self._interval_seconds)
        stale = [
            as_of
            for as_of in batch.as_of_stats
            if _as_cn(as_of) < stale_after
        ]
        if batch.as_of_stats and len(stale) * 2 > len(batch.as_of_stats):
            return ScanOutcome(ran=False, skipped="stale_snapshot")

        hits, price_missing, ratio_missing = self._evaluate(batch, history, moment)
        for hit in hits:
            await self._store.upsert(hit)

        await self._publish(day, moment)

        coverage = ScanCoverage(
            requested=len(history),
            quotes=len(batch.rows),
            failed_batches=batch.failed_batches,
            price_missing=price_missing,
            volume_ratio_missing=ratio_missing,
            history_short=history.short_bars,
        )
        gaps: dict[str, object] = {}
        if coverage.failed_batches:
            gaps["screen_live.quote_batch_failed"] = coverage.failed_batches
        if coverage.history_short:
            gaps["screen_live.history_short"] = coverage.history_short
        if coverage.price_missing:
            gaps["screen_live.price_missing"] = coverage.price_missing
        if coverage.volume_ratio_missing:
            gaps["screen_live.volume_ratio_missing"] = coverage.volume_ratio_missing
        if coverage.ratio is not None and coverage.ratio < 0.5:
            gaps["screen_live.coverage_low"] = True

        return ScanOutcome(
            ran=True,
            hits=len(hits),
            coverage=coverage,
            as_of=max(batch.as_of_stats, default=moment),
            gaps=gaps,
        )

    async def _gate(self, moment: datetime) -> ScanOutcome | None:
        """非交易时段 / 非交易日 / 09:35 前：不打上游，直接返回。」"""
        if not is_continuous_trading(moment):
            return ScanOutcome(ran=False, skipped="outside_continuous_session")
        if moment.time() < self._start:
            return ScanOutcome(ran=False, skipped="before_start")
        try:
            calendar = await self._calendar.get_calendar()
            is_trading = calendar.is_trading_day(moment.date(), today=moment.date())
        except (NoTradingDayError, DataUnavailable):
            return ScanOutcome(ran=False, skipped="calendar_unavailable")
        if not is_trading:
            return ScanOutcome(ran=False, skipped="not_trading_day")
        return None

    def _evaluate(
        self,
        batch: LiveScreenQuoteBatch,
        history: LiveScreenHistory,
        moment: datetime,
    ) -> tuple[list[LiveScreenHit], int, int]:
        box_by_code = history.by_code()
        ingested_at = now_cn()
        hits: list[LiveScreenHit] = []
        price_missing = 0
        ratio_missing = 0
        for quote in batch.rows:
            bar = box_by_code.get(quote.code)
            if bar is None:  # 不在 20 天窗口里的票（新股/停牌）本来就不该出现
                continue
            if quote.price is None or quote.price <= 0:
                price_missing += 1
                continue
            price: Decimal = quote.price
            if quote.volume_ratio is None:
                ratio_missing += 1
            row = LiveScreenRow(
                code=quote.code,
                name=quote.name or bar.name,
                is_st=bar.is_st,
                box_high=bar.box_high,
                box_low=bar.box_low,
                box_amp=bar.box_amp,
                price=price,
                change_pct=quote.change_pct,
                volume_ratio=quote.volume_ratio,
                volume=quote.volume,
                amount=quote.amount,
                as_of=quote.as_of,
            )
            match: LiveMatch | None = self._pattern.evaluate(row, self._thresholds)
            if match is None:
                continue
            if price <= bar.box_high:  # 防御：注册表换实现也不能违背 C1
                continue
            hits.append(self._build_hit(row, price, moment, ingested_at))
        return hits, price_missing, ratio_missing

    def _build_hit(
        self, row: LiveScreenRow, price: Decimal, moment: datetime, ingested_at: datetime
    ) -> LiveScreenHit:
        as_of = row.as_of or moment
        break_pct = (price / row.box_high - 1).quantize(
            _RATIO_QUANT, rounding=ROUND_HALF_UP
        )
        return LiveScreenHit(
            trade_date=trade_date_of(moment),
            pattern=self._pattern.name,
            code=row.code,
            name=row.name,
            price=price,
            box_high=row.box_high,
            first_seen_at=moment,
            last_seen_at=moment,
            as_of=as_of,
            ingested_at=ingested_at,
            change_pct=row.change_pct,
            volume_ratio=row.volume_ratio,
            volume=row.volume,
            amount=row.amount,
            box_low=row.box_low,
            box_amp=row.box_amp,
            break_pct=break_pct,
            is_st=row.is_st,
        )

    async def _publish(self, day: date, moment: datetime) -> list[str]:
        """补发所有未发布命中；成功后回写 `event_published_at`。

        异常不在这里吞：调度器会把整笔记 error/回滚，下一拍按 NULL 行重来。
        """
        pending = await self._store.list_unpublished(day, self._pattern.name)
        published: list[str] = []
        for hit in pending:
            event = NewEvent(
                type=EVENT_TYPE,
                subject_type="stock",
                subject_id=hit.code,
                payload=self._payload(hit),
                dedupe_key=f"screen:{hit.pattern}:{day.isoformat()}:{hit.code}",
                origin="scheduler",
                as_of=hit.as_of,
            )
            receipt = await self._events.execute(event, commit=False)
            if getattr(receipt, "created", True):
                published.append(hit.code)
        if published:
            await self._store.mark_published(
                day, self._pattern.name, published, published_at=moment
            )
        return published

    @staticmethod
    def _payload(hit: LiveScreenHit) -> dict[str, object]:
        return {
            "pattern": hit.pattern,
            "code": hit.code,
            "name": hit.name,
            "price": _decimal_text(hit.price),
            "change_pct": _decimal_text(hit.change_pct),
            "volume_ratio": _decimal_text(hit.volume_ratio),
            "amount": _decimal_text(hit.amount),
            "box_high": _decimal_text(hit.box_high),
            "box_amp": _decimal_text(hit.box_amp),
            "break_pct": _decimal_text(hit.break_pct),
            "trade_date": hit.trade_date.isoformat(),
            "as_of": hit.as_of.isoformat(),
        }
