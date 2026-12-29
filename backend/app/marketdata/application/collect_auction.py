"""集合竞价每日采集用例：09:25 定开盘价后抓一次全市场竞价撮合结果 → `auction_daily`。

口径（见 `docs/collection-schedule.md`）：
- **只在「交易日 + 09:25–09:31」窗口采**：09:30 一开盘，最新价就混入连续竞价，
  抓晚了数据就不纯；宁可当天缺数据，也不要把开盘后的价格当竞价写进去。
- **幂等**：按 `(code, trade_date)` 落库；同一窗口重复跑只在价格/量额变化时更新。
- **缺数据写 gap 不崩**：单页失败在适配器里跳过，整轮失败记 gap 等下一轮；
  节假日 / 窗口外直接 skipped，不伪造数据。
- **脏行不静默**：全批价格 ≤0 / 代码非法时返回 `skipped="invalid_rows"` 并带
  `auction:invalid_rows:<n>`（属可重试态，窗口内下一轮再试）；部分非法时合法行照常
  落库，gap 仍记被跳过的条数。
- **窗口关后失败必须可见**：窗口内每 20s 重试，单次失败只让调度器续跑，不刷事件；
  到了 09:31 仍没有当天数据，才置 `failure`（调度器把 task_run 标 error）并落
  `market_data_gap`（`data_point="auction"`，触发 `system.data_gap`）。
  竞价不能事后回填——09:30 后抓到的已是连续竞价价。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING

from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.volume_unit import is_volume_unit_suspect, volume_unit_gap
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_cn, to_beijing_iso, to_cn, trade_date_of
from app.shared.kernel.trading_rules import ListingPosition, limit_prices, normalize_code

if TYPE_CHECKING:
    from app.marketdata.domain.gap import GapRecorderPort
    from app.marketdata.domain.models import AuctionTick
    from app.marketdata.domain.ports import (
        AuctionRepositoryPort,
        AuctionSourcePort,
        ListingIndexPort,
        TradingCalendarPort,
    )

logger = logging.getLogger(__name__)

# 09:25 定开盘价；09:30 后混入连续竞价，留 1 分钟容错
AUCTION_WINDOW_START = time(9, 25)
AUCTION_WINDOW_END = time(9, 31)

#: 缺口表里的数据点 = `datasource.ENDPOINTS` 的端点 id（不是任务名），
#: 管理端 `GET /admin/datasources/gaps?data_point=auction` 才能对上。
AUCTION_DATA_POINT = "auction"


@dataclass(frozen=True, slots=True)
class AuctionCollectResult:
    """一轮竞价采集的结果（可直接 to_payload 落日志/接口）。

    `failure` 只用于**窗口关后仍然没有当天数据**（或数据源未配置）这种确定性失败：
    调度器看到它就把 task_run 标 error；窗口内的瞬时失败（`fetch_failed` / `empty`）
    照旧留空，让调度器下一 tick 重试，不提前报警。
    """

    ran: bool
    skipped: str | None
    trade_date: date | None
    fetched: int
    written: int
    gaps: tuple[str, ...]
    as_of: datetime
    failure: str | None = None

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "trade_date": None if self.trade_date is None else self.trade_date.isoformat(),
            "fetched": self.fetched,
            "written": self.written,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
            "failure": self.failure,
        }


class CollectAuction:
    """集合竞价每日快照用例（交易日 09:25 触发）。"""

    def __init__(
        self,
        source: AuctionSourcePort | None,
        repository: AuctionRepositoryPort,
        *,
        calendar: TradingCalendarPort | None = None,
        listing: ListingIndexPort | None = None,
        gap_recorder: GapRecorderPort | None = None,
    ) -> None:
        self._source = source
        self._repository = repository
        self._calendar = calendar
        self._listing = listing
        self._gap_recorder = gap_recorder

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> AuctionCollectResult:
        as_of = now or now_cn()
        trade_date = trade_date_of(as_of)
        gaps: list[str] = []

        if not force:
            moment = to_cn(as_of).time()
            if moment >= AUCTION_WINDOW_END:
                # 窗口已关：先排除非交易日，再看当天到底有没有落库。
                # 有数据（手动补过/上一轮成功但没记 done）就正常跳过；
                # 没数据就是末次失败，必须让 task_run 和缺口表都看得见。
                if not await self._is_trading_day(as_of, gaps):
                    return self._skipped("non_trading_day", as_of, trade_date, gaps)
                if await self._auction_stored(trade_date):
                    return self._skipped("outside_auction_window", as_of, trade_date, gaps)
                return await self._window_missed(as_of, trade_date, gaps)
            if moment < AUCTION_WINDOW_START:
                return self._skipped("outside_auction_window", as_of, trade_date, gaps)
            if not await self._is_trading_day(as_of, gaps):
                return self._skipped("non_trading_day", as_of, trade_date, gaps)

        if self._source is None:
            # 数据源没装/没配：窗口内重试也不会好，按确定性失败处理。
            await self._record_gap(trade_date, as_of, reason="source_unavailable")
            return self._skipped(
                "source_unavailable",
                as_of,
                trade_date,
                gaps,
                failure="竞价数据源不可用（auction_source 未配置），当日竞价无法采集",
            )

        try:
            rows = await self._source.fetch_auction()
        except Exception as exc:  # noqa: BLE001 — 单源失败降级为 gap，不把定时任务打挂
            logger.warning("集合竞价采集失败: %s: %s", type(exc).__name__, exc)
            gaps.append(f"auction:fetch_failed:{type(exc).__name__}")
            return self._skipped("fetch_failed", as_of, trade_date, gaps)

        valid: list[AuctionTick] = []
        seen: set[str] = set()
        suspect = 0
        invalid_rows = 0
        for row in rows:
            # 先归一 + 校验合法，再按归一 code 去重：`seen` 若先标记，同一 code
            # 的脏行（price=0）会把后面的合法行挡掉；用例层与仓储层也必须用
            # 同一个归一 code 键，否则 `written < len(valid)`。
            try:
                code = normalize_code(row.code)
            except InvalidArgument:
                # 防御性，正常路径不可达：东财 `parse_auction_row` 只放 6 位数字、新浪
                # `_LINE_RE` 只匹配 `sh|sz|bj` + 6 位，两个适配器当前都已过滤脏 code。
                # 保留是为了适配器将来变更时别把脏 code 送到写的环节。
                invalid_rows += 1
                continue
            if row.auction_price <= 0:
                # 价格缺失/为 0 的行不能当 0 写进库；记数后跳过，最后按 gap 报出来。
                invalid_rows += 1
                continue
            if code in seen:
                continue
            seen.add(code)
            if is_volume_unit_suspect(
                row.auction_volume, row.auction_price, row.auction_amount
            ):
                # 单位明显不对（按手入库那类）：价格/金额照常留，**量置空**不猜，
                # 空值在库里是 NULL（不是 0），最后按 gap 报出来
                suspect += 1
                row = replace(row, auction_volume=None)
            valid.append(row)
        if suspect:
            gaps.append(
                volume_unit_gap(suspect, "auction_daily", len(rows), action="量已置空")
            )

        valid, invalid_codes = await self._apply_listing_limits(valid, trade_date)
        invalid_rows += invalid_codes
        if invalid_rows:
            # 全批脏行/非法 code 不能静默写成 written=0：调度器与 task_run 都要能看出原因。
            gaps.append(f"auction:invalid_rows:{invalid_rows}")
            logger.warning(
                "集合竞价：%d 行价格<=0 或代码非法，已跳过（其余 %d 行照常写入）",
                invalid_rows,
                len(valid),
            )
        if not valid:
            reason = "invalid_rows" if invalid_rows else "empty"
            return AuctionCollectResult(
                ran=False,
                skipped=reason,
                trade_date=trade_date,
                # 抓回的条数是现场证据：全批脏行不能伪报「没抓到」（fetched=0）。
                fetched=len(rows),
                written=0,
                gaps=tuple(gaps),
                as_of=as_of,
            )

        written = await self._repository.upsert_auction(
            valid,
            trade_date=trade_date,
            captured_at=as_of,
            ingested_at=as_of,
            source=current_source(),
        )
        return AuctionCollectResult(
            ran=True,
            skipped=None,
            trade_date=trade_date,
            fetched=len(rows),
            written=written,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    async def _apply_listing_limits(
        self, rows: list[AuctionTick], trade_date: date
    ) -> tuple[list[AuctionTick], int]:
        """按上市位置重算涨跌停价：上市初期无涨跌幅的标的一律 `limit_up=None`。

        解析器（`parse_auction_row`）拿不到上市日，只能按板块比例算；这里用上市日
        覆盖。解析器算的普通股票结果与这里完全一致，所以老股一行都不会变。

        非法证券代码逐行跳过并 warning（上游偶发脏行时不能让整批竞价落库失败；
        防御性：入口已先逐行 `normalize_code` 校验，正常路径不可达）；
        返回 `(保留行, 跳过行数)`，跳过数由调用方计入 gap。
        """
        if self._listing is None:
            return rows, 0
        positions = await self._listing.positions([row.code for row in rows], trade_date)
        out: list[AuctionTick] = []
        skipped = 0
        for row in rows:
            try:
                position = positions.get(normalize_code(row.code), ListingPosition())
                if row.prev_close is None or row.prev_close <= 0:
                    out.append(row)
                    continue
                limits = limit_prices(
                    row.prev_close,
                    row.code,
                    row.name,
                    listing_trade_index=position.trade_index,
                    listed_date=position.listed_date,
                )
            except InvalidArgument:
                skipped += 1
                logger.warning("集合竞价：跳过非法证券代码 %r", row.code)
                continue
            out.append(
                replace(
                    row,
                    limit_up=limits.up,
                    is_limit=bool(
                        limits.up is not None and row.auction_price >= limits.up - Decimal("0.005")
                    ),
                )
            )
        return out, skipped

    async def _is_trading_day(self, as_of: datetime, gaps: list[str]) -> bool:
        if self._calendar is None:
            return True
        try:
            calendar = await self._calendar.get_calendar()
            return calendar.is_trading_day(trade_date_of(as_of))
        except Exception as exc:  # noqa: BLE001 — 日历不可用时与调度器同口径：按交易日处理
            logger.warning("集合竞价交易日历不可用，按交易日处理: %s", exc)
            gaps.append("auction:calendar_unavailable")
            return True

    async def _window_missed(
        self, as_of: datetime, trade_date: date, gaps: list[str]
    ) -> AuctionCollectResult:
        """窗口关后仍无当天数据：确定性失败（不可回填），落 gap 并交给调度器标 error。

        `error_type` 用 `all_sources_failed`：竞价只有东财一条源，到窗口关都没拿到，
        等价于全源失败；数据健康看板据此判 fail（`empty` 只会判 warn，不够重）。
        """
        gaps.append("auction:window_missed")
        await self._record_gap(trade_date, as_of, reason="auction_window_missed")
        failure = (
            f"竞价窗口 {AUCTION_WINDOW_START:%H:%M}–{AUCTION_WINDOW_END:%H:%M} 已结束，"
            f"{trade_date} 未采到竞价数据（09:30 后只能抓到连续竞价价，不能回填）"
        )
        logger.error("集合竞价当天缺数据：%s", failure)
        return self._skipped(
            "window_missed", as_of, trade_date, gaps, failure=failure
        )

    async def _auction_stored(self, trade_date: date) -> bool:
        """当天 `auction_daily` 是否已有行（判断窗口关后是真缺还是已经采过）。"""
        probe = getattr(self._repository, "has_auction", None)
        if probe is None:
            # 旧仓储实现没有查询能力：宁可漏报一次，也不要误报「已采到/没采到」
            logger.warning("竞价仓储不支持 has_auction，跳过窗口关后判定")
            return True
        try:
            return bool(await probe(trade_date=trade_date))
        except Exception:  # 查询失败不把采集用例打挂
            logger.warning("查询竞价落库状态失败，按已采到处理", exc_info=True)
            return True

    async def _record_gap(
        self, trade_date: date, as_of: datetime, *, reason: str
    ) -> None:
        """把当天竞价缺口写进 `market_data_gap`（首次写入时 `SqlGapRecorder` 发事件）。"""
        if self._gap_recorder is None:
            return
        try:
            await self._gap_recorder.record(
                trade_date=trade_date,
                data_point=AUCTION_DATA_POINT,
                error_type="all_sources_failed",
                detail={
                    "reason": reason,
                    "endpoint_id": AUCTION_DATA_POINT,
                    "window": f"{AUCTION_WINDOW_START:%H:%M}-{AUCTION_WINDOW_END:%H:%M}",
                    "served_from": "scheduled_sync",
                    "note": "竞价窗口过期不可回填：09:30 后抓到的是连续竞价价",
                },
                now=as_of,
            )
        except Exception:  # 记录器自己吞异常，这里再兜一层
            logger.warning("记录竞价缺口失败", exc_info=True)

    @staticmethod
    def _skipped(
        reason: str,
        as_of: datetime,
        trade_date: date,
        gaps: list[str],
        *,
        failure: str | None = None,
    ) -> AuctionCollectResult:
        return AuctionCollectResult(
            ran=False,
            skipped=reason,
            trade_date=trade_date,
            fetched=0,
            written=0,
            gaps=tuple(gaps),
            as_of=as_of,
            failure=failure,
        )
