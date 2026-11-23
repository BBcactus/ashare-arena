"""个股日线采集用例：按代码逐只回补 `kline_daily`（只补缺，不覆盖）。

口径（见 `docs/data-bootstrap.md`）：
- **主列存不复权原价**，与库里既有历史一致；前复权只作 `adj_*` 派生列，本用例不写；
- **只补缺**：`ON CONFLICT (code, trade_date) DO NOTHING`，已有行是权威，回补不覆盖；
- **不写未收盘的当日 K 线**：盘中断点续跑时，当根 bar 只是半截，写进去就永久错了；
- **限速**：一只一个请求，全市场 5900 只全量回补要一两个小时，按 `throttle` 串行节流，
  不能打成并发风暴；按批落库，可随时中断、重跑只补缺。
- **单次预算**：定时任务传 `budget_seconds`，到点就停止继续拉、把已拉到的落库并正常返回
  （`stopped="budget"`）。不然一轮跑 1.5 小时、跨过下一次调度，`task_run` 会长期停在 running。
- **断点续跑**：库里最新日期还没到 `end` 的票排前面；预算截断后下一轮从这批接着补，
  已补齐的票排在后面，被截断也不影响正确性（重跑只补缺）。
"""
from __future__ import annotations

import asyncio
import logging
import time as time_module
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import MARKET_CLOSE, now_cn, to_beijing_iso, to_cn

if TYPE_CHECKING:
    from app.marketdata.domain.ports import DailyKlinePort

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 每攒够这么多行落一次库，中断时已落库的部分不会丢
BATCH_ROWS = 2000
#: 进度日志间隔（只数）
LOG_EVERY = 200
#: 定时任务单次运行的默认时间预算（15 分钟）：够补当日漏采，又不会跨过下一次调度
KLINE_TASK_BUDGET_SECONDS = 15 * 60


@dataclass(frozen=True, slots=True)
class DailyKlineCollectResult:
    """一轮日线回补的结果（可直接 to_payload 落日志/接口）。"""

    beg: date
    end: date
    codes: int
    fetched: int
    inserted: int
    skipped: int
    gaps: tuple[str, ...]
    as_of: datetime
    #: 开跑时「库内最新日期 < end」的票数（断点续跑要看这个降没降）
    pending: int = 0
    #: None = 正常跑完；"budget" = 单次时间预算用尽，提前停
    stopped: str | None = None

    def to_payload(self) -> dict:
        return {
            "beg": self.beg.isoformat(),
            "end": self.end.isoformat(),
            "codes": self.codes,
            "fetched": self.fetched,
            "inserted": self.inserted,
            "skipped": self.skipped,
            "pending": self.pending,
            "stopped": self.stopped,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


class CollectDailyKline:
    """个股日线回补/增量用例（bootstrap 与每日 15:10 定时任务共用）。"""

    def __init__(
        self,
        source: DailyKlinePort | None,
        repo_scope: RepoScope,
        *,
        throttle: float = 0.9,
        batch_rows: int = BATCH_ROWS,
    ) -> None:
        self._source = source
        self._repo_scope = repo_scope
        self._throttle = max(0.0, throttle)
        self._batch_rows = max(1, batch_rows)

    async def execute(
        self,
        *,
        beg: date,
        end: date,
        codes: Sequence[str] | None = None,
        now: datetime | None = None,
        budget_seconds: float | None = None,
    ) -> DailyKlineCollectResult:
        started = time_module.monotonic()
        as_of = now or now_cn()
        gaps: list[str] = []
        if self._source is None:
            return self._result(beg, end, 0, 0, 0, 0, ("未配置行情源，无法回补日线",), as_of)

        async with self._repo_scope() as repo:
            universe = (
                list(codes)
                if codes is not None
                else list(await repo.active_security_codes())  # type: ignore[attr-defined]
            )
            if not universe:
                return self._result(
                    beg, end, 0, 0, 0, 0, ("securities 里没有 active 代码，先初始化证券主数据",), as_of
                )

            # 断点续跑：库里最新日期还没到 end 的票先补，补齐的排后面。
            # 预算截断只影响「谁先跑」，不影响正确性——重跑时 upsert 只补缺。
            latest = await repo.kline_latest_dates(universe)  # type: ignore[attr-defined]
            backlog = [code for code in universe if (latest.get(code) or date.min) < end]
            backlog_set = set(backlog)
            ordered = backlog + [code for code in universe if code not in backlog_set]

            fetched = inserted = skipped = 0
            stopped: str | None = None
            buffer = []
            for index, code in enumerate(ordered, start=1):
                if budget_seconds is not None and time_module.monotonic() - started >= budget_seconds:
                    stopped = "budget"
                    logger.warning(
                        "日线回补触发单次预算 %.0fs，停在 %d/%d（剩余 %d 只下一轮继续）",
                        budget_seconds,
                        index - 1,
                        len(ordered),
                        len(ordered) - index + 1,
                    )
                    break
                try:
                    bars = await self._source.get_daily_kline(code, beg, end)
                except DataUnavailable as exc:
                    gaps.append(f"{code}: {exc}")
                    bars = []
                except Exception as exc:  # noqa: BLE001 - 单只失败不拖垮整轮回补
                    logger.warning("日线回补失败 %s: %s", code, exc)
                    gaps.append(f"{code}: {exc}")
                    bars = []

                for bar in bars:
                    if bar.trade_date > as_of.date():
                        skipped += 1
                        continue
                    if bar.trade_date == as_of.date() and to_cn(as_of).time() < MARKET_CLOSE:
                        # 当日还没收盘：这半根 bar 写进去就再也改不回来了
                        skipped += 1
                        continue
                    buffer.append(bar)

                fetched += len(bars)
                if len(buffer) >= self._batch_rows:
                    inserted += await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                        buffer, ingested_at=as_of
                    )
                    buffer = []
                if index % LOG_EVERY == 0:
                    logger.info(
                        "日线回补进度 %d/%d，已取 %d 行，新增 %d 行",
                        index,
                        len(ordered),
                        fetched,
                        inserted,
                    )
                if self._throttle and index < len(ordered):
                    await asyncio.sleep(self._throttle)

            if buffer:
                inserted += await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                    buffer, ingested_at=as_of
                )

        return self._result(
            beg,
            end,
            len(universe),
            fetched,
            inserted,
            skipped,
            tuple(gaps),
            as_of,
            pending=len(backlog),
            stopped=stopped,
        )

    @staticmethod
    def _result(
        beg: date,
        end: date,
        codes: int,
        fetched: int,
        inserted: int,
        skipped: int,
        gaps: tuple[str, ...],
        as_of: datetime,
        *,
        pending: int = 0,
        stopped: str | None = None,
    ) -> DailyKlineCollectResult:
        return DailyKlineCollectResult(
            beg=beg,
            end=end,
            codes=codes,
            fetched=fetched,
            inserted=inserted,
            skipped=skipped,
            gaps=gaps,
            as_of=as_of,
            pending=pending,
            stopped=stopped,
        )
