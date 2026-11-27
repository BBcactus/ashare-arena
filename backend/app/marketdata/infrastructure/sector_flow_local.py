"""板块资金本地聚合的 infra 适配：把库 + 东财快照喂给 `application/sector_flow_local` 的用例。

这里只做「取数 / 存数」，不做口径判断（口径都在用例层，测试不碰数据库也能覆盖）：

- 引用数据（全市场代码 / 板块成分 / 板块名与类别）按交易日缓存一份——一天内不会变，
  16:00 的 `members` 任务刷新后进程重启或跨日自然重取；
- 逐只快照**落库**（`sector_flow_tick`，一拍一次批量 upsert）：盘中板块水位只从这张表
  聚合，读路径不打上游；落库失败不抛，返回 0 由用例记 gap；
- 单批失败用上一拍的值兜底并计入 `stale_codes`，跨交易日不继承上一拍的脏值；
- 对拍只写 `sector_flow_recon`（每天每 kind 一行，留 5 天），不改上游 `sector_flow_daily`。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.marketdata.application.sector_flow_local import (
    RECON_DETAIL_LIMIT,
    RECON_KEEP_DAYS,
    SectorFlowRecon,
    SectorFlowSnapshot,
    SectorLiveCache,
    SectorReference,
    aggregate_sector_flow,
)
from app.marketdata.domain.models import FlowTick, MarketFlowTickBatch
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import jsonable
from app.shared.kernel.time import now_cn, to_cn, trade_date_of

logger = logging.getLogger(__name__)

#: 读路径认为「这一拍还新鲜」的最大年龄。轮询间隔默认 300s，取 2 倍留一次重试余量；
#: 超过就回退上游值（宁可显示上游的收盘值，也不显示 20 分钟前的本地值）。
DEFAULT_MAX_AGE_SECONDS = 600.0


class LocalSectorFlowAdapter:
    """实现 `SectorLiveSourcePort` 与 `SectorReconPort`（一个实例同时服务轮询、对拍、读路径）。"""

    def __init__(
        self,
        session_scope: Callable[[], AbstractAsyncContextManager[Any]],
        flows: Any,
        *,
        cache: SectorLiveCache | None = None,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
        clock: Callable[[], datetime] = now_cn,
    ) -> None:
        self._session_scope = session_scope
        self._flows = flows
        self._cache = cache or SectorLiveCache()
        self._max_age = max(float(max_age_seconds), 60.0)
        self._clock = clock
        self._reference: SectorReference | None = None
        self._reference_day: date | None = None
        self._ticks_day: date | None = None
        self._previous_ticks: dict[str, FlowTick] = {}

    # ------------------------------------------------------------ 引用数据
    async def load_reference(
        self, trade_date: date, *, exact_day: bool = False
    ) -> SectorReference:
        cached = self._reference
        if (
            cached is not None
            and self._reference_day == trade_date
            and (not exact_day or cached.codes_day == trade_date)
        ):
            return cached
        async with self._session_scope() as repo:
            codes = await repo.kline_codes_on(trade_date)
            codes_day: date | None = trade_date if codes else None
            if not codes and not exact_day:
                # 盘中当天还没有日线（15:10 才采）：用上一个交易日的全市场代码当口径。
                # 差几只新股，对板块求和没有影响；对拍走 exact_day=True，不在这里凑。
                codes_day, codes = await repo.latest_kline_codes(on_or_before=trade_date)
                if codes:
                    logger.info(
                        "当日 %s 还没有 kline_daily 代码清单，盘中聚合改用 %s 的 %d 只代码",
                        trade_date,
                        codes_day,
                        len(codes),
                    )
            members = await repo.sector_members_by_board()
            names, kinds = await repo.sector_names_kinds()
        reference = SectorReference(
            trade_date=trade_date,
            codes=tuple(codes),
            members=members,
            board_names=names,
            board_kinds=kinds,
            codes_day=codes_day,
        )
        # 盘前 kline_daily 还没有当天清单时不要缓存空值（否则一整天都聚合不出来）
        if codes:
            self._reference, self._reference_day = reference, trade_date
        return reference

    # ------------------------------------------------------------ 盘中快照
    async def fetch_ticks(
        self, codes: Sequence[str], *, trade_date: date | None = None
    ) -> MarketFlowTickBatch:
        day = trade_date or trade_date_of(self._clock())
        if self._ticks_day != day:
            # 跨交易日不继承上一拍：昨天的主力净额和今天的累计值没有可比性
            self._previous_ticks = {}
            self._ticks_day = day
        try:
            batch = await self._flows.get_market_flow_ticks(list(codes))
        except DataUnavailable as exc:
            if not self._previous_ticks:
                raise
            logger.warning(
                "板块盘中快照整轮失败，沿用上一拍：%s（%d 只）", exc, len(self._previous_ticks)
            )
            return MarketFlowTickBatch(
                ticks=dict(self._previous_ticks),
                requested=len(codes),
                failed_batches=1,
                stale_codes=len(self._previous_ticks),
            )
        ticks = dict(batch.ticks)
        stale = 0
        for code in codes:
            if code in ticks:
                continue
            previous = self._previous_ticks.get(code)
            if previous is not None:
                ticks[code] = previous
                stale += 1
        self._previous_ticks = ticks
        return MarketFlowTickBatch(
            ticks=ticks,
            requested=batch.requested,
            failed_batches=batch.failed_batches,
            stale_codes=stale,
        )

    def store_snapshot(self, snapshot: SectorFlowSnapshot) -> None:
        self._cache.store(snapshot)

    async def persist_ticks(
        self,
        *,
        trade_date: date,
        captured_at: datetime,
        ticks: Mapping[str, FlowTick],
    ) -> int:
        """一拍逐只快照落 `sector_flow_tick`（盘中水位的唯一数据源）。

        写失败不抛：返回 0，让 `PollSectorFlow` 记 `sector_flow.tick_not_persisted` gap。
        内存快照照旧可用——资金流读路径不受影响，只是水位读不到这一拍。
        """
        if not ticks:
            return 0
        try:
            async with self._session_scope() as repo:
                written = await repo.persist_sector_flow_ticks(
                    trade_date=trade_date,
                    captured_at=captured_at,
                    ticks=ticks,
                    ingested_at=self._clock(),
                )
                await repo.commit()
        except SQLAlchemyError as exc:
            logger.warning(
                "sector_flow_tick persist failed: %s", exc, extra={"trade_date": str(trade_date)}
            )
            return 0
        return written

    def cached_snapshot(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None:
        return self._cache.get(now=now)

    def live_snapshot(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None:
        """读路径专用：只返回「今天 + 够新」的快照，否则 None（调用方回退上游值）。"""
        moment = to_cn(now or self._clock())
        snapshot = self._cache.get(now=moment)
        if snapshot is None:
            return None
        if snapshot.trade_date != trade_date_of(moment):
            return None
        age = (moment - to_cn(snapshot.as_of)).total_seconds()
        if age > self._max_age:
            logger.info(
                "板块本地快照过期（%.0fs > %.0fs），读路径回退上游", age, self._max_age
            )
            return None
        return snapshot

    # ------------------------------------------------------------ 收盘对拍
    async def local_close_flows(self, trade_date: date) -> dict[str, Decimal]:
        """本地收盘板块资金：Σ成分股 `stock_flow`（15:20 flows 任务落的全市场日频）。"""
        # exact_day=True：对拍要的是当天 kline_daily 的清单，不能沿用盘中回退的上一交易日口径
        reference = await self.load_reference(trade_date, exact_day=True)
        async with self._session_scope() as repo:
            stock_flows = await repo.stock_flow_on(trade_date)
        ticks = {code: FlowTick(main_net=value) for code, value in stock_flows.items()}
        boards = aggregate_sector_flow(
            members=reference.members,
            board_names=reference.board_names,
            board_kinds=reference.board_kinds,
            ticks=ticks,
            universe=reference.codes,
        )
        return {
            code: board.main_net
            for code, board in boards.items()
            if board.main_net is not None and board.flow_derived
        }

    async def upstream_flows(self, trade_date: date) -> dict[str, Decimal]:
        async with self._session_scope() as repo:
            return await repo.sector_flow_on(trade_date)

    async def store_recon(self, recon: SectorFlowRecon) -> None:
        values = {
            "trade_date": recon.trade_date,
            "kind": recon.kind,
            "boards": recon.boards,
            "compared": recon.compared,
            "mismatched": recon.mismatched,
            "skipped_no_members": recon.skipped_no_members,
            "skipped_dynamic": recon.skipped_dynamic,
            "skipped_missing": recon.skipped_missing,
            "max_rel_diff": None if recon.max_rel_diff is None else Decimal(str(recon.max_rel_diff)),
            "median_rel_diff": None
            if recon.median_rel_diff is None
            else Decimal(str(recon.median_rel_diff)),
            "details": [
                jsonable(diff.to_payload()) for diff in recon.details[:RECON_DETAIL_LIMIT]
            ],
            "as_of": recon.as_of,
            "ingested_at": recon.ingested_at or recon.as_of,
        }
        async with self._session_scope() as repo:
            await repo.upsert_sector_flow_recon(values)
            await repo.commit()

    async def keep_recon_days(self, *, days: int = RECON_KEEP_DAYS) -> int:
        async with self._session_scope() as repo:
            pruned = await repo.prune_sector_flow_recon(keep_days=days)
            await repo.commit()
        return pruned

    async def recon_rows(
        self, *, trade_date: date | None = None, days: int = RECON_KEEP_DAYS
    ) -> list[dict]:
        """读路径与 data_health 用：最近 N 个交易日的对拍留档。

        留档表是可选的加分项（迁移没跑 / 还没到 15:45 都可能没有）：读路径不能因为它
        整条 500，所以这里只降级成「没有对拍数据」（`reconcile=None`），并留一条 warning 让人看见。
        """
        try:
            async with self._session_scope() as repo:
                return await repo.sector_flow_recon_rows(trade_date=trade_date, days=days)
        except SQLAlchemyError:
            logger.warning("读取板块资金对拍留档失败，本次不返回 reconcile", exc_info=True)
            return []
