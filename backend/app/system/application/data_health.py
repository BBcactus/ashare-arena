"""数据健康看板用例：把 23 张表的统计 + 5 条孤儿检查拼成一份报告。

只读。数据侧全部交给 `DataHealthStorePort`，交易日历交给 `CalendarPort`，
本层只做判定与文案；判定函数在 `system/domain/data_health.py`，可单独测。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Protocol

from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import now_cn
from app.system.domain.data_health import (
    DAY_DROP_RATIO,
    INVESTOR_CATEGORY_LOOKBACK_LHB_DAYS,
    MEDIAN_BASELINE_TABLES,
    ORPHAN_CHECKS,
    ORPHAN_DETAIL_LIMIT,
    REFERENCE_BASELINE_TABLES,
    SCHEDULE_CHECKS,
    TABLE_SPECS,
    DataHealthReport,
    DayDropGap,
    InvestorCategorySeatRecord,
    OrphanAccountRef,
    ScheduleCheck,
    SectorFlowReconSnapshot,
    SourceGap,
    TableFreshness,
    TableSpec,
    TableStat,
    TaskRunSnapshot,
    build_anomalies,
    classify_status,
    day_drop_anomalies,
    evaluate_day_drop,
    evaluate_schedule,
    investor_category_seat_anomalies,
    median_baseline,
    recent_trading_days,
    schedule_anomalies,
    sector_flow_recon_anomalies,
    should_check_day_drop,
    source_gap_anomalies,
    trading_lag,
    waits_for_publish,
)


class DataHealthStorePort(Protocol):
    async def table_stats(self) -> Sequence[TableStat]: ...

    async def count_rows(self, table_name: str, key_column: str) -> int: ...

    async def count_on(self, spec: TableSpec, day: date) -> int: ...

    async def recent_counts(
        self, table_name: str, date_column: str, days: Sequence[date]
    ) -> Mapping[date, int]: ...

    async def orphan_count(self, check: str) -> int: ...

    async def principal_total(self) -> int: ...

    async def orphan_accounts(self, limit: int) -> Sequence[OrphanAccountRef]: ...

    async def task_runs_on(
        self, day: date, task_names: Sequence[str]
    ) -> Sequence[TaskRunSnapshot]: ...

    async def sector_flow_recon(
        self, days: int
    ) -> Sequence[SectorFlowReconSnapshot]: ...

    async def open_source_gaps(
        self, *, since: date, until: date
    ) -> Sequence[SourceGap]: ...

    async def investor_category_seat_records(
        self, lookback: int, *, until: date
    ) -> Sequence[InvestorCategorySeatRecord]: ...


class CalendarPort(Protocol):
    async def get_calendar(self) -> TradingCalendar: ...


#: 数行数的列（只用于 `COUNT(*)`，列名本身无所谓，但必须是表里真实存在的）。
_COUNT_KEYS: Mapping[str, str] = {
    "securities": "code",
    "index_meta": "code",
    "principal": "id",
}

#: 板块资金影子对拍在健康看板上回看的交易日数（与留档天数一致）。
RECON_HEALTH_DAYS = 5

#: 采集缺口回看的交易日数：缺口跨日仍要可见（尤其不可补的 margin）。
SOURCE_GAP_LOOKBACK_TRADING_DAYS = 5


@dataclass(frozen=True, slots=True)
class _Completeness:
    latest_rows: int
    baseline: int


class GetDataHealth:
    def __init__(
        self,
        store: DataHealthStorePort,
        calendar: CalendarPort,
        clock=now_cn,
        *,
        schedule_at: Callable[[str, time], time] | None = None,
        schedule_enabled: Callable[[str], bool] | None = None,
        kline_drop_ratio: float = DAY_DROP_RATIO,
    ) -> None:
        self._store = store
        self._calendar = calendar
        self._clock = clock
        # 时点检查的生效时点/开关：后台可改 `collection.<task>.at` 或 `enabled=false`，
        # 硬编码 16:25 会在配置变更后误报 missing。调用方注入真实配置源；不注入则用默认表。
        self._schedule_at = schedule_at
        self._schedule_enabled = schedule_enabled
        # 当日日线入库条数相对前一交易日的告警阈值（默认 0.9，后台可调）。
        self._kline_drop_ratio = kline_drop_ratio

    async def execute(self) -> DataHealthReport:
        as_of = self._clock()
        try:
            trading_calendar = await self._calendar.get_calendar()
            expected = trading_calendar.latest_on_or_before(as_of.date())
        except Exception as exc:  # 日历拿不到就明说，不猜交易日
            raise DataUnavailable("交易日历不可用，无法判断数据新鲜度") from exc

        stats = {stat.table: stat for stat in await self._store.table_stats()}
        freshness: list[TableFreshness] = []
        latest_rows: dict[str, int] = {}
        baselines: dict[str, int] = {}
        dirty_rows: dict[str, int] = {}

        for spec in TABLE_SPECS:
            stat = stats.get(spec.table) or TableStat(table=spec.table, rows=0, latest=None)
            check_dirty = spec.date_column == "trade_date"
            latest_is_trading_day = (
                trading_calendar.is_trading_day(stat.latest)
                if stat.latest is not None
                else False
            )
            lag_days = (
                trading_lag(stat.latest, expected, trading_calendar.days)
                if stat.latest is not None
                else None
            )

            completeness = await self._completeness(
                spec,
                stat,
                trading_calendar=trading_calendar,
                latest_is_trading_day=latest_is_trading_day,
            )
            if completeness is not None:
                latest_rows[spec.table] = completeness.latest_rows
                baselines[spec.table] = completeness.baseline

            if (
                check_dirty
                and stat.latest is not None
                and not latest_is_trading_day
            ):
                dirty_rows[spec.table] = await self._store.count_on(spec, stat.latest)

            status = classify_status(
                rows=stat.rows,
                latest=stat.latest,
                # 发布节奏本身造成的滞后不算缺口（如两融 T+1、外盘按美股交易日）：
                # 展示的 lag_days 保持真实值，只有状态判定用扣掉合理滞后后的值。
                lag_days=(
                    None
                    if lag_days is None
                    else max(0, lag_days - spec.allowed_lag_days)
                ),
                is_trading_day=latest_is_trading_day,
                check_dirty=check_dirty,
                latest_rows=latest_rows.get(spec.table),
                baseline=baselines.get(spec.table),
                # 龙虎榜这类「当天要等到某个时点才有」的表：没到点不算异常，
                # 过了点或到了次日仍缺，`waiting` 不成立，自然落回 stale。
                waiting_publish=waits_for_publish(
                    spec, latest=stat.latest, expected=expected, now=as_of
                ),
            )
            freshness.append(
                TableFreshness(
                    table=spec.table,
                    date_column=spec.date_column,
                    rows=stat.rows,
                    latest=stat.latest,
                    expected=expected,
                    lag_days=lag_days,
                    status=status,
                    publish_after=spec.publish_after,
                )
            )

        orphans = {
            check: await self._store.orphan_count(check) for check in ORPHAN_CHECKS
        }
        orphan_accounts = await self._store.orphan_accounts(ORPHAN_DETAIL_LIMIT)
        principal_total = await self._store.principal_total()

        anomalies = build_anomalies(
            freshness,
            latest_rows=latest_rows,
            baselines=baselines,
            dirty_rows=dirty_rows,
            orphans=orphans,
            principal_total=principal_total,
            orphan_accounts=orphan_accounts,
        )
        schedule = await self._schedule_checks(as_of, trading_calendar)
        # 板块资金影子对拍：有偏差就进同一条 anomalies 流（读 `sector_flow_recon` 留档，不写）
        recon = await self._store.sector_flow_recon(RECON_HEALTH_DAYS)
        # 未解决的采集缺口（P3 `market_data_gap`）：全源失败/单源无等价源在这里显式可见。
        # 回看最近 N 个交易日，而不是只看 `expected` 当天：margin 16:25 那次跑过 16:30、
        # 或进程不在直到次日才补跑时，当天的缺口次日及以后仍要可见（不可补数据尤其如此）。
        since = self._source_gap_since(expected, trading_calendar)
        gaps = await self._store.open_source_gaps(since=since, until=expected)
        # 当日日线入库条数 vs 前一交易日：整天缺行（12-03 事故）在表上只是 stale(warn)，
        # 这里单独判 fail 才能进 16:30 的通知。
        day_drops = await self._day_drop_gaps(expected, trading_calendar, as_of)
        # LHB 投资者分类行 code 巡检：窗口内每条「严重异常」榜记录的席位里必须仍能看到
        # 已知分类 code；上游换码时剔除判据会静默失效，这里显式可见（空窗口安静不报）。
        # `until=expected` 是窗口上界：未来日期的脏行不得把窗口锚走（评审 P2）。
        category_seats = await self._store.investor_category_seat_records(
            INVESTOR_CATEGORY_LOOKBACK_LHB_DAYS, until=expected
        )
        # 时点任务的问题也进同一条 anomalies 流（看板/告警只认这一处），fail 排前面。
        anomalies = tuple(
            sorted(
                (
                    *anomalies,
                    *schedule_anomalies(schedule),
                    *sector_flow_recon_anomalies(recon),
                    *source_gap_anomalies(gaps),
                    *day_drop_anomalies(day_drops),
                    *investor_category_seat_anomalies(category_seats),
                ),
                key=lambda item: 0 if item.severity == "fail" else 1,
            )
        )
        return DataHealthReport(
            as_of=as_of,
            latest_trade_date=expected,
            tables=tuple(freshness),
            orphans=orphans,
            anomalies=anomalies,
            schedule=schedule,
            source_gaps=tuple(gaps),
            day_drops=day_drops,
        )

    async def _day_drop_gaps(
        self,
        expected: date,
        trading_calendar: TradingCalendar,
        as_of: datetime,
    ) -> tuple[DayDropGap, ...]:
        """当日日线入库条数相对前一交易日腰斩 → 一条缺口。

        只在收盘采集时点之后（或已经是次日）才判：白天 `kline-daily`（15:10）还没跑，
        拿 0 行比前一日只会误报。前一交易日也没有数据时没有可比基线，安静跳过。
        """
        if not should_check_day_drop(expected=expected, now=as_of):
            return ()
        previous = recent_trading_days(trading_calendar.days, expected, 1)
        if not previous:
            return ()
        spec = TableSpec(table="kline_daily", date_column="trade_date")
        gap = evaluate_day_drop(
            "kline_daily",
            trade_date=expected,
            previous_trade_date=previous[0],
            rows=await self._store.count_on(spec, expected),
            previous_rows=await self._store.count_on(spec, previous[0]),
            threshold=self._kline_drop_ratio,
        )
        return () if gap is None else (gap,)

    async def _schedule_checks(
        self, as_of: datetime, trading_calendar: TradingCalendar
    ) -> tuple[ScheduleCheck, ...]:
        """09:20 基准 / 09:25 竞价：交易日到点还没有 ok 记录就报 fail。

        交易日判定用离线休市表（`today` 参数），不依赖当日日线——今天这根收盘后才有。
        """
        day = as_of.date()
        trading_today = trading_calendar.is_trading_day(day, today=day)
        checks: list[ScheduleCheck] = []
        for spec in SCHEDULE_CHECKS:
            effective = spec
            if self._schedule_at is not None:
                effective = replace(
                    spec, due_at=self._schedule_at(spec.task_name, spec.due_at)
                )
            enabled = (
                True
                if self._schedule_enabled is None
                else self._schedule_enabled(spec.task_name)
            )
            if not trading_today:
                checks.append(
                    evaluate_schedule(effective, now=as_of, is_trading_day=False, runs=())
                )
                continue
            runs = await self._store.task_runs_on(day, [spec.task_name])
            rows = (
                await self._store.count_on(
                    TableSpec(table=spec.table, date_column="trade_date"), day
                )
                if spec.table is not None
                else None
            )
            checks.append(
                evaluate_schedule(
                    effective,
                    now=as_of,
                    is_trading_day=True,
                    runs=runs,
                    rows=rows,
                    enabled=enabled,
                )
            )
        return tuple(checks)

    async def _completeness(
        self,
        spec: TableSpec,
        stat: TableStat,
        *,
        trading_calendar: TradingCalendar,
        latest_is_trading_day: bool,
    ) -> _Completeness | None:
        """只查有明确预期的表，且最新一天必须是交易日（否则比的是脏数据）。"""
        if spec.table not in REFERENCE_BASELINE_TABLES and spec.table not in MEDIAN_BASELINE_TABLES:
            return None
        if stat.rows <= 0 or stat.latest is None or not latest_is_trading_day:
            return None

        reference = REFERENCE_BASELINE_TABLES.get(spec.table)
        if reference is not None:
            baseline = await self._store.count_rows(
                reference, _COUNT_KEYS.get(reference, "id")
            )
        else:
            days = recent_trading_days(trading_calendar.days, stat.latest)
            counts = await self._store.recent_counts(
                spec.table, spec.date_column, days
            )
            baseline = median_baseline(counts) or 0

        latest_rows = await self._store.count_on(spec, stat.latest)
        return _Completeness(latest_rows=latest_rows, baseline=baseline)

    @staticmethod
    def _source_gap_since(expected: date, trading_calendar: TradingCalendar) -> date:
        """缺口回看的起点：`expected` 往前第 N 个交易日（含当天）。

        日历取不到时退化成自然日兜底（14 天 ≈ 10 个交易日），宁可多看几天也不漏。
        """
        try:
            return trading_calendar.shift(
                expected, -(SOURCE_GAP_LOOKBACK_TRADING_DAYS - 1)
            )
        except Exception:  # noqa: BLE001 - 回看范围算不出来就放宽，不影响主流程
            return expected - timedelta(days=14)


__all__ = ["CalendarPort", "DataHealthStorePort", "GetDataHealth"]
