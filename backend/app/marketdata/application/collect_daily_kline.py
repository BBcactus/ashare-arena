"""个股日线采集用例：按代码逐只回补 `kline_daily`（只补缺，不覆盖）。

口径（见 `docs/data-bootstrap.md`）：
- **主列存不复权原价**，与库里既有历史一致；前复权只作 `adj_*` 派生列，本用例不写；
- **只补缺**：`ON CONFLICT (code, trade_date) DO NOTHING`，已有行是权威，回补不覆盖；
- **不写未收盘的当日 K 线**：盘中断点续跑时，当根 bar 只是半截，写进去就永久错了；
- **限速**：一只一个请求，全市场 5900 只全量回补要一两个小时，按 `throttle` 串行节流，
  不能打成并发风暴；按批落库，可随时中断、重跑只补缺。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import MARKET_CLOSE, now_cn, to_cn

if TYPE_CHECKING:
    from app.marketdata.domain.ports import DailyKlinePort

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 每攒够这么多行落一次库，中断时已落库的部分不会丢
BATCH_ROWS = 2000
#: 进度日志间隔（只数）
LOG_EVERY = 200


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

    def to_payload(self) -> dict:
        return {
            "beg": self.beg.isoformat(),
            "end": self.end.isoformat(),
            "codes": self.codes,
            "fetched": self.fetched,
            "inserted": self.inserted,
            "skipped": self.skipped,
            "gaps": list(self.gaps),
            "as_of": self.as_of.isoformat(),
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
    ) -> DailyKlineCollectResult:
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

            fetched = inserted = skipped = 0
            buffer = []
            for index, code in enumerate(universe, start=1):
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
                        len(universe),
                        fetched,
                        inserted,
                    )
                if self._throttle and index < len(universe):
                    await asyncio.sleep(self._throttle)

            if buffer:
                inserted += await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                    buffer, ingested_at=as_of
                )

        return self._result(
            beg, end, len(universe), fetched, inserted, skipped, tuple(gaps), as_of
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
        )
