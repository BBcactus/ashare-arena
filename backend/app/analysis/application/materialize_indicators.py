"""P1 指标物化用例（S8）：把 `fact_indicator_daily` 增量补到今天。

调度侧 15:32 跑一次（`system/application/scheduler.py` 的 `indicator` 任务），
首启（表里一行都没有）自动回填 60 个交易日。查询侧只读物化列，**不做窗口扫描**。

调用关系：
    scheduler / scripts/backfill_indicators
        → MaterializeIndicators（本文件，纯用例 + 端口）
        → SqlIndicatorRepository（infrastructure，读写 kline_daily / fact_indicator_daily）
        → analysis.domain.indicators（求值引擎，配置驱动）

口径：逐票按日算，停牌日无 bar 不写行（查询侧 null，不是 0）。一次装载覆盖
`最早目标日 - 251 个交易日` 的窗口（最长窗口 + 扫描日自身），所以回填 60 天
只需要一趟读库，不是 60 趟。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from time import perf_counter
from typing import Any, Protocol

from app.analysis.domain.indicators import (
    MATERIALIZED_COLUMNS,
    MAX_WINDOW,
    Bar,
    build_indicator_rows,
    data_version_for,
)
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import KLINE_READY, snapshot_as_of

EVIDENCE = (
    "analysis/domain/indicators.py 注册表（声明式）+ kline_daily 不复权日线；"
    "vol_mult/box_* 窗口不含扫描日，rank_* 查询时按当日全市场截面算"
)
#: 求值需要的预热交易日：最长窗口 + 扫描日自身（ma250 / change_pct_250d）。
_WARMUP_BARS = MAX_WINDOW + 1
FIRST_RUN_BACKFILL_DAYS = 60


class IndicatorStorePort(Protocol):
    """物化读写端口（infrastructure 实现，测试可换内存假实现）。"""

    async def trade_dates(self, end: date, *, limit: int) -> list[date]:
        """返回 <= end 的最近 limit 个交易日（降序）。"""

    async def load_bars(self, start: date, end: date) -> dict[str, list[Bar]]:
        """[start, end] 的日线，按 code 分组、组内按日期升序。"""

    async def count_rows(self, day: date) -> int:
        """当日已有多少物化行（判断首启回填）。"""

    async def upsert(self, day: date, rows: Sequence[Mapping[str, Any]]) -> int:
        """按 (trade_date, code) 幂等覆盖写；返回写入行数。"""


@dataclass
class MaterializeIndicators:
    store: IndicatorStorePort

    async def execute(
        self,
        *,
        trade_date: date | None = None,
        days: int = 1,
        backfill_days: int = 0,
    ) -> ToolResult:
        started = perf_counter()
        target = (await self.store.trade_dates(trade_date or date.max, limit=1))
        if not target:
            return ToolResult.missing(
                "kline_daily 还没有任何日线，无法物化指标；先跑日线采集"
            )
        target_day = target[0]

        span = max(1, days)
        recent = await self.store.trade_dates(target_day, limit=max(span, 2))
        targets = list(reversed(recent[:span]))
        backfilled = False
        if backfill_days and await self.store.count_rows(target_day) == 0:
            # 首启 = 目标日和上一个交易日都没有物化行。只有目标日空时通常意味着
            # 当天日线还没落库（15:10 采集失败），回填 60 天既慢又补不出东西。
            previous_day = recent[1] if len(recent) > 1 else None
            first_run = previous_day is not None and await self.store.count_rows(previous_day) == 0
            if first_run:
                targets = list(
                    reversed(
                        await self.store.trade_dates(
                            target_day, limit=max(span, backfill_days)
                        )
                    )
                )
                span = len(targets)
                backfilled = True

        warmup = await self.store.trade_dates(targets[0], limit=_WARMUP_BARS)
        if warmup:
            load_start = warmup[-1]
        else:
            load_start = targets[0]
        bars_by_code = await self.store.load_bars(load_start, targets[-1])
        by_day = build_indicator_rows(bars_by_code, targets)

        written = 0
        gaps: list[str] = []
        versions: dict[str, str] = {}
        for day in targets:
            rows = by_day.get(day, [])
            if not rows:
                gaps.append(f"{day.isoformat()} 无成交（停牌/非交易日），跳过")
                continue
            version = data_version_for(day, rows)
            for row in rows:
                row["data_version"] = version
            written += await self.store.upsert(day, rows)
            versions[day.isoformat()] = version

        elapsed_ms = round((perf_counter() - started) * 1000, 1)
        fact = {
            "trade_date": target_day,
            "dates": [day.isoformat() for day in targets],
            "days": span,
            "rows_written": written,
            "codes": len(bars_by_code),
            "columns": list(MATERIALIZED_COLUMNS),
            "data_version": versions.get(target_day.isoformat()),
            "elapsed_ms": elapsed_ms,
            "backfilled": backfilled,
        }
        if written == 0:
            return ToolResult.missing(
                f"{target_day.isoformat()} 附近没有可物化的日线；gap={'；'.join(gaps) or '无 bar'}",
                evidence=EVIDENCE,
            )
        return ok(fact, evidence=EVIDENCE, as_of=snapshot_as_of(target_day, KLINE_READY))
