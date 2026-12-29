"""集合竞价过程帧采集（S3）：09:15–09:25 按 20 秒节律抓全市场虚拟匹配状态。

与 `CollectAuction`（09:25 定盘后抓**一次**、落 `auction_daily`）并存，两张表两个
时点：本用例落的是 `auction_frame`——竞价过程中每个轮询时刻的一帧，用来复盘
「最后一秒价格怎么被拉上去的」这种只有过程数据能回答的问题（见
`docs/design/auction-process-capture.md`）。

三条口径（与设计稿 §4.2 对齐）：

1. **时段闸门**：只在交易日 09:15–09:25 跑（`is_open_auction`，不是
   `is_continuous_trading`）。窗口外/非交易日直接 `skipped`，不打源、不写 gap——
   「不在窗口」不是缺口。
2. **单帧预算**：一帧（全市场 ≈45 个请求）最多 `FRAME_BUDGET_SECONDS`(15s)。
   超时就把**这一帧**丢掉并记 gap，绝不让它拖住下一帧：下一帧该是新的市场状态，
   补抓一帧旧状态没有意义。
3. **整帧 gap、单票不 gap**：只有整帧失败（超时 / 源全挂 / 全批脏行）才写
   `market_data_gap(data_point="auction_process")`。个别票这一帧没数据是常态
   （停牌、流动性差），覆盖率由查询侧按帧算（§5.3），不在这里写 200 行 gap。

幂等靠仓储 PK `(code, trade_date, captured_at)` + `IS DISTINCT FROM`：同一帧重放
不会新增行，业务列没变也不 update（调度重试 / 手工补采都安全）。

`trade_date` / `captured_at` 由本用例**统一改写**成「发起这一轮轮询的时刻（截断到
秒）」，而不是沿用适配器每一批各自的抓取时刻：一帧就是一个时刻的全市场截面，
各批请求完成时刻差几秒会把同一帧拆成多个 `captured_at`，帧序列就乱了。
源端时间戳仍逐票保留在 `source_ts`（源不更新时它停住，能判出「源死了」）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from app.marketdata.domain.models import AuctionFrame
from app.marketdata.domain.ports import (
    AuctionFrameRepositoryPort,
    AuctionProcessSourcePort,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.marketdata.domain.volume_unit import is_volume_unit_suspect, volume_unit_gap
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import (
    is_open_auction,
    now_cn,
    to_beijing_iso,
    to_cn,
    trade_date_of,
)
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

#: `market_data_gap.data_point`：竞价过程帧。与 `auction`（auction_daily）分开记，
#: 一个是「日快照没采到」，一个是「这一帧没采到」，数据健康看板要能分别看。
AUCTION_PROCESS_DATA_POINT = "auction_process"

#: 单帧预算（秒）：全市场一轮 ≈2.6–5s，15s 已含 3 倍余量。超时即丢帧。
FRAME_BUDGET_SECONDS = 15.0

#: 竞价窗口人话描述（写进 gap detail，方便人工定位）。
AUCTION_WINDOW_LABEL = "09:15-09:25"


@dataclass(frozen=True, slots=True)
class AuctionProcessResult:
    """一帧的采集结果（落进 `task_run.result`，也给人看）。"""

    ran: bool
    skipped: str | None
    trade_date: date | None
    captured_at: datetime | None
    fetched: int
    written: int
    gaps: tuple[str, ...]
    as_of: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "trade_date": None if self.trade_date is None else self.trade_date.isoformat(),
            "captured_at": to_beijing_iso(self.captured_at),
            "fetched": self.fetched,
            "written": self.written,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


class CollectAuctionProcess:
    """采一帧竞价过程（全市场或限流子集），返回本帧的落库结果。

    `max_symbols=0` 表示全市场（交给源适配器自己按 `securities` 解析代码）；
    `>0` 只采前 N 只（按代码排序），用于限流调试或压测，不用于生产。
    """

    def __init__(
        self,
        source: AuctionProcessSourcePort | None,
        repository: AuctionFrameRepositoryPort,
        *,
        gap_recorder: Any | None = None,
        max_symbols: int = 0,
        budget_seconds: float = FRAME_BUDGET_SECONDS,
    ) -> None:
        self._source = source
        self._repository = repository
        self._gap_recorder = gap_recorder
        self._max_symbols = max(0, int(max_symbols))
        self._budget = float(budget_seconds)

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> AuctionProcessResult:
        """采一帧。`force=True` 只给测试/手工补采用，跳过时段与交易日闸门。"""
        as_of = to_cn(now) if now is not None else now_cn()
        trade_date = trade_date_of(as_of)
        gaps: list[str] = []

        if not force:
            # 顺序：先判交易日（周末 09:20 也算「竞价时段」），再看时段。
            if not is_trading_day(trade_date):
                return self._skipped("not_trading_day", as_of, trade_date, gaps)
            if not is_open_auction(as_of):
                return self._skipped("outside_auction_window", as_of, trade_date, gaps)

        if self._source is None:
            # 源没装配是配置问题，不是市场没数据；仍按整帧失败记 gap，别静默空转。
            gaps.append("auction_process:source_unavailable")
            await self._record_gap(
                trade_date, as_of, reason="source_unavailable", error_type="all_sources_failed"
            )
            return self._skipped("source_unavailable", as_of, trade_date, gaps)

        captured_at = as_of.replace(microsecond=0)
        codes = await self._codes()
        try:
            rows = await asyncio.wait_for(
                self._source.fetch_auction_process(codes), timeout=self._budget
            )
        except TimeoutError:
            # 丢帧：这一帧的市场状态已经过去了，补抓没意义；下一帧照常。
            gaps.append(f"auction_process:frame_timeout:{self._budget:g}s")
            logger.warning(
                "竞价过程帧超时（>%gs），丢帧 trade_date=%s captured_at=%s",
                self._budget,
                trade_date,
                captured_at.isoformat(),
            )
            await self._record_gap(trade_date, as_of, reason="frame_timeout", error_type="timeout")
            return self._skipped("frame_timeout", as_of, trade_date, gaps, captured_at=captured_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 源异常转 gap，不能把调度打挂
            gaps.append(f"auction_process:fetch_failed:{type(exc).__name__}")
            logger.warning("竞价过程帧抓取失败 trade_date=%s: %s", trade_date, exc)
            await self._record_gap(
                trade_date, as_of, reason="fetch_failed", error_type="all_sources_failed"
            )
            return self._skipped("fetch_failed", as_of, trade_date, gaps, captured_at=captured_at)

        fetched = len(rows)
        valid, invalid, suspect = self._sanitize(
            rows, trade_date=trade_date, captured_at=captured_at
        )
        if invalid:
            # 全批脏行要给得出原因（written=0 不能只是「没采到」），但不出 gap 行。
            gaps.append(f"auction_process:invalid_rows:{invalid}")
            logger.warning(
                "竞价过程：%d 行匹配价<=0 或代码非法，已跳过（其余 %d 行照常写入）",
                invalid,
                len(valid),
            )
        if suspect:
            gaps.append(volume_unit_gap(suspect, "auction_frame", fetched, action="量已置空"))
        if not valid:
            reason = "invalid_rows" if invalid else "empty"
            gaps.append(f"auction_process:{reason}")
            await self._record_gap(trade_date, as_of, reason=reason, error_type="empty")
            return self._skipped(
                reason, as_of, trade_date, gaps, captured_at=captured_at, fetched=fetched
            )

        written = await self._repository.upsert_frames(valid, ingested_at=as_of)
        return AuctionProcessResult(
            ran=True,
            skipped=None,
            trade_date=trade_date,
            captured_at=captured_at,
            fetched=fetched,
            written=written,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    # ------------------------------------------------------------ 内部

    def _sanitize(
        self,
        rows: Sequence[AuctionFrame],
        *,
        trade_date: date,
        captured_at: datetime,
    ) -> tuple[list[AuctionFrame], int, int]:
        """脏行过滤 + 归一 PK：返回 `(保留行, 丢弃行数, 量置空行数)`。

        - 代码非法 / `match_price <= 0`：丢弃（0 价不是「没匹配到」，是脏数据；
          真推不出匹配价时源给的是 `None`，那种帧要留，买一/卖一仍有信息）。
        - 量级可疑（`is_volume_unit_suspect`）：**只把量置 NULL**，价/额照留——
          按手入库那类错只污染量，整行丢掉会连价格截面一起缺。
        """
        valid: list[AuctionFrame] = []
        seen: set[str] = set()
        invalid = 0
        suspect = 0
        for row in rows:
            try:
                code = normalize_code(row.code)
            except InvalidArgument:
                invalid += 1
                continue
            if row.match_price is not None and row.match_price <= 0:
                invalid += 1
                continue
            if code in seen:
                continue
            seen.add(code)
            if is_volume_unit_suspect(row.match_volume, row.match_price, row.match_amount):
                suspect += 1
                row = replace(row, match_volume=None)
            valid.append(replace(row, code=code, trade_date=trade_date, captured_at=captured_at))
        return valid, invalid, suspect

    async def _codes(self) -> list[str] | None:
        """限流调试用：`max_symbols>0` 时取代码子集，否则 None = 全市场。

        仓储不支持列代码时退回全市场（宁可慢，不能因为调试开关把采集打空）。
        """
        if self._max_symbols <= 0:
            return None
        provider = getattr(self._repository, "active_security_codes", None)
        if provider is None:
            logger.warning("竞价过程限流：仓储不支持 active_security_codes，按全市场采集")
            return None
        codes = list(await provider())
        return codes[: self._max_symbols]

    async def _record_gap(
        self,
        trade_date: date,
        as_of: datetime,
        *,
        reason: str,
        error_type: str,
    ) -> None:
        """整帧失败落一行 gap（同一个交易日多次失败按 `attempts` 累加）。"""
        if self._gap_recorder is None:
            return
        try:
            await self._gap_recorder.record(
                trade_date=trade_date,
                data_point=AUCTION_PROCESS_DATA_POINT,
                error_type=error_type,
                detail={
                    "reason": reason,
                    "endpoint_id": AUCTION_PROCESS_DATA_POINT,
                    "window": AUCTION_WINDOW_LABEL,
                    "served_from": "scheduled_sync",
                    "note": "整帧失败才记；单票缺帧由覆盖率查询算",
                },
                now=as_of,
            )
        except Exception:  # 记录器失败不能反过来打挂采集
            logger.warning("记录竞价过程缺口失败", exc_info=True)

    @staticmethod
    def _skipped(
        reason: str,
        as_of: datetime,
        trade_date: date,
        gaps: list[str],
        *,
        captured_at: datetime | None = None,
        fetched: int = 0,
    ) -> AuctionProcessResult:
        return AuctionProcessResult(
            ran=False,
            skipped=reason,
            trade_date=trade_date,
            captured_at=captured_at,
            fetched=fetched,
            written=0,
            gaps=tuple(gaps),
            as_of=as_of,
        )


__all__ = [
    "AUCTION_PROCESS_DATA_POINT",
    "AUCTION_WINDOW_LABEL",
    "FRAME_BUDGET_SECONDS",
    "AuctionProcessResult",
    "CollectAuctionProcess",
]
