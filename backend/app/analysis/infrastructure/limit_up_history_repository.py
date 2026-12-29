"""近 N 个交易日涨停事实的只读适配器（analysis 域 infrastructure）。

只读 `kline_daily` / `zt_pool` / `zb_pool` / `securities` / `market_data_gap`，
一次批量装齐所有代码 × 所有窗口交易日，判断在 domain/application 层跑。
跨域只读用 `table()` 最小列投影，不 import marketdata 的 ORM 模型。

停牌口径：项目目前没有独立停牌表，`is_suspended` 的既有口径是
「`securities.status='active'` 且当日 `kline_daily` 无 bar」
（`analysis/domain/screen_fields.py`）。这里只在**当日全市场日线与涨停池都有数据**
时，才把「该股当日无任何记录」判为已知停牌；市场级采集失败/涨停池没采到记
`missing`（unknown），不混成停牌。「当日完整无命中」还必须有一份可信的全量采集凭据：`task_run` 里当日
`pools` 任务成功、且 `written.zt` 记录了一次完整写入（未落在 `gaps` 的 zt 失败
列表里，完成时刻在当日 15:05 之后）。仅凭 `zt_pool` 里另一只票有记录不能证明
全市场名单完整——部分采集失败时 `SyncPools` 仍返回 ok 且不写 `pools` 缺口行。
没有凭据或写入数与库内行数对不上时一律 unknown（保守待核实），不拿 0 当结论。
正面命中证据（`zt_pool` 有该股当日行）始终是 hit 的充分证据，不受其它日
unknown 影响。
已知局限：个股级采集失败且没有 `market_data_gap` 行时仍会被当作停牌
（设计稿 §14 待核实项）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sqlalchemy import Date, column, func, or_, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import TableClause

from app.analysis.application.limit_up_history_query import LimitUpHistoryFacts
from app.analysis.domain.limit_up_history import DayFact
from app.shared.infra.columns import TEXT, TZ
from app.shared.infra.db import session_scope
from app.shared.kernel.time import ZT_POOL_READY, combine_cn, to_cn

# -- 跨域只读投影（analysis → marketdata）：列名与对端表一致，不 import 对端 ORM -------
_KLINE_DAILY = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
)
_ZT_POOL = table(
    "zt_pool",
    column("code", TEXT),
    column("trade_date", Date),
    column("source", TEXT),
)
# 2026-12-28 owner（m00943）批准的「历史涨停池回填」来源白名单：G8 的 60 日窗口
# 需要覆盖 09-28~11-27，而原生 task_run 凭据最早从 2026-11-30 才开始。
# 只有整日所有 zt_pool 行都来自这些经自证（逐行对照 kline 涨停价并由
# backfill_pools 重新核对连续板数）的整日回填来源时，才把它当作完整写入凭据；
# 混入 legacy 空 source / 部分失败都不会通过（source 集合必须全部在该白名单内）。
TRUSTED_POOL_BACKFILL_SOURCES = frozenset({"ths"})
_ZB_POOL = table(
    "zb_pool",
    column("code", TEXT),
    column("trade_date", Date),
)
_SECURITIES = table(
    "securities",
    column("code", TEXT),
    column("listed_date", Date),
    column("status", TEXT),
)
_MARKET_DATA_GAP = table(
    "market_data_gap",
    column("trade_date", Date),
    column("data_point", TEXT),
    column("code", TEXT),
    column("resolved_at", TZ),
)
#: 跨域只读投影：`task_run` 归 system 域，只取 `pools` 结果的写入凭据。
_TASK_RUN = table(
    "task_run",
    column("task_name", TEXT),
    column("status", TEXT),
    column("started_at", TZ),
    column("finished_at", TZ),
    column("result", JSONB),
)


class SqlLimitUpHistoryMarket:
    """从真库批量装配窗口事实。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(
        self, codes: Sequence[str], dates: Sequence[date]
    ) -> LimitUpHistoryFacts:
        code_list = list(dict.fromkeys(codes))
        date_list = list(dict.fromkeys(dates))
        if not code_list or not date_list:
            return LimitUpHistoryFacts(facts={}, listed_dates={})

        bars = await self._pairs(_KLINE_DAILY, code_list, date_list)
        seals = await self._pairs(_ZT_POOL, code_list, date_list)
        touches = await self._pairs(_ZB_POOL, code_list, date_list)

        bar_counts = await self._counts_by_day(_KLINE_DAILY, date_list)
        zt_counts = await self._counts_by_day(_ZT_POOL, date_list)

        security_rows = (
            await self._session.execute(
                select(
                    _SECURITIES.c.code,
                    _SECURITIES.c.listed_date,
                    _SECURITIES.c.status,
                ).where(_SECURITIES.c.code.in_(code_list))
            )
        ).all()
        listed_dates: dict[str, date | None] = {
            str(code): listed_date
            for code, listed_date, _status in security_rows
        }
        active_codes = {
            str(code)
            for code, _listed_date, status in security_rows
            if status == "active"
        }

        pool_gap_days: set[date] = set()
        kline_gap_days: set[date] = set()
        code_pool_gap_days: set[tuple[str, date]] = set()
        code_gap_days: set[tuple[str, date]] = set()
        gap_rows = (
            await self._session.execute(
                select(
                    _MARKET_DATA_GAP.c.trade_date,
                    _MARKET_DATA_GAP.c.data_point,
                    _MARKET_DATA_GAP.c.code,
                )
                .where(_MARKET_DATA_GAP.c.trade_date.in_(date_list))
                .where(_MARKET_DATA_GAP.c.data_point.in_(("kline", "pools")))
                .where(_MARKET_DATA_GAP.c.resolved_at.is_(None))
                .where(
                    or_(
                        _MARKET_DATA_GAP.c.code.in_(code_list),
                        _MARKET_DATA_GAP.c.code == "",
                    )
                )
            )
        ).all()
        for trade_date, data_point, code in gap_rows:
            if data_point == "pools":
                if code:
                    code_pool_gap_days.add((str(code), trade_date))
                else:
                    pool_gap_days.add(trade_date)
                continue
            if code:
                code_gap_days.add((str(code), trade_date))
            else:
                kline_gap_days.add(trade_date)

        complete_written, partial_failure = await self._pool_coverage(
            date_list, zt_counts
        )

        # 当日「外围事实」是否齐：缺任何一层都不能对「没涨停」下结论。
        unavailable: dict[date, str] = {}
        for day in date_list:
            if bar_counts.get(day, 0) == 0:
                unavailable[day] = "当日全市场无日线数据"
            elif day in pool_gap_days:
                unavailable[day] = "当日涨停池未采集（market_data_gap: pools）"
            elif zt_counts.get(day, 0) == 0:
                unavailable[day] = "当日涨停池无任何记录，无法确认收盘封板"
            elif day not in complete_written:
                unavailable[day] = partial_failure.get(
                    day,
                    "当日缺少可信的涨停池全量采集凭据，无法确认收盘封板名单完整",
                )
            elif zt_counts[day] < complete_written[day]:
                unavailable[day] = (
                    "当日涨停池库内行数少于完整采集写入数，无法确认收盘封板名单完整"
                )

        facts: dict[str, dict[date, DayFact]] = {}
        for code in code_list:
            listed = listed_dates.get(code)
            rows: dict[date, DayFact] = {}
            for day in date_list:
                if (code, day) in seals:
                    rows[day] = DayFact(trade_date=day, sealed=True)
                elif day in unavailable:
                    # 这一层必须排在「有 bar / 有触板」之前：涨停池缺日时，有 bar 只能
                    # 说明当天成交过、有触板行也不保证 zt 那次采到了，都不能说明
                    # 「收盘没封板」。
                    rows[day] = DayFact(
                        trade_date=day, missing=True, gap=unavailable[day]
                    )
                elif (code, day) in touches:
                    rows[day] = DayFact(trade_date=day, touched=True)
                elif (code, day) in code_pool_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="该股当日涨停池采集有未解决缺口",
                    )
                elif (code, day) in bars:
                    rows[day] = DayFact(trade_date=day, has_bar=True)
                elif (code, day) in code_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="该股当日日线采集有未解决缺口",
                    )
                elif day in kline_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="当日日线采集有未解决缺口",
                    )
                elif listed is not None and day < listed:
                    # 上市前没有这只票，既不算停牌也不是缺数据；留空由 domain 判 unknown。
                    continue
                elif code in active_codes:
                    # 项目既有 is_suspended 口径：市场数据齐、该股当日没有任何记录。
                    rows[day] = DayFact(trade_date=day, suspended=True)
                # 非 active（退市/其它状态）且无记录：留空，不臆测停牌。
            facts[code] = rows

        return LimitUpHistoryFacts(facts=facts, listed_dates=listed_dates)


    async def _pool_coverage(
        self, dates: Sequence[date], zt_counts: dict[date, int]
    ) -> tuple[dict[date, int], dict[date, str]]:
        """从 `task_run`（task_name=pools, status=ok）提取逐日完整写入凭据。

        返回 `(complete_written, partial_failure)`：
        - `complete_written[day]`：一次在当日 15:05 之后完成、`written.zt > 0` 且
          `gaps` 里没有 zt 失败的写入数量（多次完整成功取最大写入数，库内行数须
          不少于它）；
        - `partial_failure[day]`：有明确记录但 zt 未完成全量写入时的缺口说明。

        这里只读已有采集结果，不改采集链路，也不新增回填。
        """
        date_set = set(dates)
        iso_dates = [day.isoformat() for day in dates]
        rows = (
            await self._session.execute(
                select(
                    _TASK_RUN.c.started_at,
                    _TASK_RUN.c.finished_at,
                    _TASK_RUN.c.result,
                )
                .where(_TASK_RUN.c.task_name == "pools")
                .where(_TASK_RUN.c.status == "ok")
                .where(
                    _TASK_RUN.c.result[("pools", "fact", "trade_date")].astext.in_(
                        iso_dates
                    )
                )
            )
        ).all()

        complete_written: dict[date, int] = {}
        partial_failure: dict[date, str] = {}
        # 历史窗口（原生 pools 采集 2026-11-30 才开始）没有 task_run 凭据的交易日，
        # 允许用 owner 批准的整日回填 provenance 作为完整凭据（见模块常量注释）。
        # 必须整日所有行都来自可信回填来源（不存在 legacy/mixed 行），才认可。
        source_rows = (
            await self._session.execute(
                select(_ZT_POOL.c.trade_date, _ZT_POOL.c.source)
                .distinct()
                .where(_ZT_POOL.c.trade_date.in_(dates))
            )
        ).all()
        sources_by_day: dict[date, set[str | None]] = {}
        for trade_date, source in source_rows:
            sources_by_day.setdefault(trade_date, set()).add(source)
        for day, sources in sources_by_day.items():
            if (
                sources
                and all(source in TRUSTED_POOL_BACKFILL_SOURCES for source in sources)
                and zt_counts.get(day, 0) > 0
            ):
                complete_written[day] = max(
                    complete_written.get(day, 0), zt_counts[day]
                )
                partial_failure.pop(day, None)

        for started_at, finished_at, result in rows:
            payload = result.get("pools") if isinstance(result, dict) else None
            fact = payload.get("fact") if isinstance(payload, dict) else None
            if not isinstance(fact, dict):
                continue
            raw_day = fact.get("trade_date")
            try:
                day = date.fromisoformat(str(raw_day))
            except (TypeError, ValueError):
                continue
            if day not in date_set:
                continue
            finished = finished_at or started_at
            if finished is None or to_cn(finished) < combine_cn(day, ZT_POOL_READY):
                # 盘中/未到涨停池定格时点写入的名单不能当收盘全量事实。
                if day not in complete_written:
                    partial_failure[day] = (
                        "当日涨停池采集完成时刻早于 15:05，无法确认收盘封板名单完整"
                    )
                continue
            written = fact.get("written")
            written = written if isinstance(written, dict) else {}
            gaps = fact.get("gaps")
            gaps = gaps if isinstance(gaps, list) else []
            zt_gap = any(
                isinstance(gap, str) and gap.split(":", 1)[0].strip() == "zt"
                for gap in gaps
            )
            zt_written = written.get("zt")
            if (
                not zt_gap
                and isinstance(zt_written, int)
                and not isinstance(zt_written, bool)
                and zt_written > 0
            ):
                complete_written[day] = max(
                    complete_written.get(day, 0), zt_written
                )
                partial_failure.pop(day, None)
            elif day not in complete_written:
                partial_failure[day] = (
                    "当日涨停池采集不完整或失败（task_run 未记录 zt 全量写入），"
                    "无法确认收盘封板名单完整"
                )
        return complete_written, partial_failure

    async def _pairs(
        self, target: TableClause, codes: list[str], dates: list[date]
    ) -> set[tuple[str, date]]:
        rows = (
            await self._session.execute(
                select(target.c.code, target.c.trade_date)
                .where(target.c.code.in_(codes))
                .where(target.c.trade_date.in_(dates))
            )
        ).all()
        return {(str(code), trade_date) for code, trade_date in rows}

    async def _counts_by_day(
        self, target: TableClause, dates: list[date]
    ) -> dict[date, int]:
        rows = (
            await self._session.execute(
                select(target.c.trade_date, func.count())
                .where(target.c.trade_date.in_(dates))
                .group_by(target.c.trade_date)
            )
        ).all()
        return {trade_date: int(count) for trade_date, count in rows}


class SqlLimitUpHistorySessionMarket:
    """自开短会话的只读端口：给下单前复核等持有自己事务的调用方用。

    每次 `load` 开一条独立只读会话，不加入调用方的写事务、不持有行锁；
    批量语义与 `SqlLimitUpHistoryMarket` 完全一致（同一份实现）。
    """

    async def load(
        self, codes: Sequence[str], dates: Sequence[date]
    ) -> LimitUpHistoryFacts:
        async with session_scope() as session:
            return await SqlLimitUpHistoryMarket(session).load(codes, dates)
