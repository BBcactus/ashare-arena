"""marketdata 落库用例：把读接口拿到的快照/榜单写进本地表。

设计口径：
- 用例只依赖 `MarketSnapshotPort` / `KlinePort`（取数）与 `SyncRepository`（落库），
  不知道 SQL、不知道调度器；
- 每个用例返回 `ToolResult`，`fact` 里是写入行数与事实日期，便于采集任务记审计与重跑；
- 采集不到就返回 `missing`（写 gap），绝不写 0 冒充数据。
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Coroutine
from datetime import date, datetime, timedelta
from typing import Any

from app.marketdata.domain import index_catalog
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE, GapRecorderPort
from app.marketdata.domain.models import (
    DtStock,
    IndexMetaRow,
    LhbDetail,
    SectorFlow,
    ZbStock,
    ZtStock,
    target_day_details,
)
from app.marketdata.domain.ports import (
    KlinePort,
    MarketSnapshotPort,
    SyncRepository,
    ZtReasonPort,
)
from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

logger = logging.getLogger(__name__)

POOL_KINDS = ("zt", "zb", "dt")

#: 最长连休（国庆 + 中秋）也在这个天数以内；超过就说明休市表本身有问题，不再回退。
MAX_HOLIDAY_LOOKBACK = 10


async def gather_cancel_siblings[T](coros: list[Coroutine[Any, Any, T]]) -> list[T]:
    """`asyncio.gather` 的失败收尾版：任一协程抛错时立刻取消所有兄弟任务。

    为什么不用裸 `gather`：它在一个协程抛错时**不会取消**其余协程，父任务被唤醒前
    兄弟仍可能进写路径；而本模块的写操作共享调用方传入的同一个 `AsyncSession`，
    SQLAlchemy 不支持并发使用，外层 `session_scope` 的 rollback/close 之后也不能
    再有任何协程写库。这里在异常发生的那一帧同步 `cancel()` 兄弟任务，并在异常
    传回调用方之前 `await` 全部任务收尾。
    """
    tasks: list[asyncio.Task[T]] = []

    async def guarded(coro: Coroutine[Any, Any, T]) -> T:
        try:
            return await coro
        except BaseException:
            current = asyncio.current_task()
            for task in tasks:
                if task is not current:
                    task.cancel()
            raise

    tasks.extend(asyncio.create_task(guarded(coro)) for coro in coros)
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise



def latest_trading_day(day: date) -> date:
    """`day` 当天或之前最近的交易日。

    周末/节假日手动触发采集时，"最新交易日"是上一个交易日，不是今天——
    拿今天当目标会让每张表都判成「还没更新」，把全量历史重拉一遍。
    """
    for _ in range(MAX_HOLIDAY_LOOKBACK):
        if is_trading_day(day):
            return day
        day -= timedelta(days=1)
    return day


class SyncPools:
    """同步涨停 / 炸板 / 跌停池（按 `(code, trade_date)` 幂等 upsert）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, kinds: tuple[str, ...] = POOL_KINDS, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        unknown = [kind for kind in kinds if kind not in POOL_KINDS]
        if unknown:
            return missing(f"未知的池子类型：{unknown}，只支持 {list(POOL_KINDS)}")
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
        for kind in kinds:
            try:
                stocks = await self._fetch(kind, target)
            except DataUnavailable as exc:
                gaps.append(f"{kind}: {exc}")
                continue
            if not stocks:
                gaps.append(f"{kind}: 空池（非交易日或数据未就绪）")
                continue
            written[kind] = await self._repo.upsert_pools(
                kind, target, stocks, ingested_at=ingested_at
            )
        if not written:
            return missing("；".join(gaps) or "无数据", as_of=ingested_at)
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "written": written, "gaps": gaps},
            evidence=f"三池快照（涨停/炸板/跌停）；source={current_source() or 'unknown'}",
            as_of=ingested_at,
        )

    async def _fetch(self, kind: str, trade_date: date) -> list[ZtStock | ZbStock | DtStock]:
        if kind == "zt":
            return await self._port.get_zt_pool(trade_date)  # type: ignore[attr-defined]
        if kind == "zb":
            return await self._port.get_zb_pool(trade_date)  # type: ignore[attr-defined]
        return await self._port.get_dt_pool(trade_date)  # type: ignore[attr-defined]


class SyncSprintPool:
    """同步强势股池（15:05 后当日榜定格）。

    为什么单独落一张表：上游 `getTopicQSPool` **只认当日**，盘后再打一次拿不到
    「昨天那份」，被限流时返回空——`/market/sprint-pool` 就只能一直标「盘中快照」。
    落一份定格行之后，盘后读库即可：`is_final=true`、可回溯、可对账。
    """

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        try:
            stocks = await self._port.get_sprint_pool()
        except DataUnavailable as exc:
            return missing(f"sprint: {exc}", as_of=ingested_at)
        if not stocks:
            return missing("sprint: 空池（非交易日或数据未就绪）", as_of=ingested_at)
        written = await self._repo.upsert_sprint_pool(
            target, stocks, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "written": written},
            evidence=f"强势股池快照；source={current_source() or 'unknown'}",
            as_of=ingested_at,
        )


class SyncSectorDaily:
    """同步板块当日资金流/水位（行业与概念各一遍）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, kinds: tuple[str, ...] = ("industry", "concept"), *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        # clist 快照永远只有「此刻」这一份：传历史日期会把今天的数据盖上昨天的日期
        # （2026-12-04 实证：--date 12-03 写出 1063 行 12-04 的成交额，与 12-04 逐字相同）。
        # 历史成交额/占比走板块日 K 回补脚本，不从这里补。
        today = trade_date_of(now_cn())
        if target != today:
            raise InvalidArgument(
                f"板块快照只有当日 clist（今天是 {today}），不能写历史日 {target}；"
                "历史成交额/占比请用 scripts.backfill_sector_daily_history"
            )
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
        for kind in kinds:
            try:
                flows: list[SectorFlow] = await self._port.get_sector_flow(kind)
            except DataUnavailable as exc:
                gaps.append(f"{kind}: {exc}")
                continue
            count = await self._repo.upsert_sector_daily(
                target, kind, flows, ingested_at=ingested_at
            )
            written[kind] = count
        if not written:
            return missing("；".join(gaps) or "无数据", as_of=ingested_at)
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "written": written, "gaps": gaps},
            evidence=f"板块资金流；source={current_source() or 'unknown'}",
            as_of=ingested_at,
        )


class SyncIndexKline:
    """同步指数日线（默认全历史，20000 根上限内一次拉完）。"""

    def __init__(self, port: KlinePort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, index: str, *, count: int = 20000) -> ToolResult:
        key = index.strip().lower()
        ingested_at = now_utc()
        try:
            if hasattr(self._port, "get_index_kline_all"):
                bars = await self._port.get_index_kline_all(key, adjust="none")  # type: ignore[attr-defined]
            else:
                bars = await self._port.get_index_kline(key, count=count, adjust="none", period="1d")
        except DataUnavailable as exc:
            return missing(str(exc), evidence=f"东财 push2his kline/get（指数 {key}）")
        if not bars:
            return missing(f"{key} 无日线数据", as_of=ingested_at)
        written = await self._repo.upsert_index_kline(key, bars, ingested_at=ingested_at)
        # 元数据跟着目录走：`index_meta` 是 `index_kline` 的父表（数据健康按它查覆盖），
        # 新指数第一次同步进来时补一行，避免「有日线但父表没登记」。
        defn = index_catalog.find_index(key)
        if defn is not None:
            await self._repo.upsert_index_meta(
                [IndexMetaRow(code=defn.key, name=defn.name, secid=defn.secid, kind="index")],
                ingested_at=ingested_at,
            )
        await self._repo.commit()
        return ok(
            {
                "index": key,
                "written": written,
                "start": bars[0].trade_date.isoformat(),
                "end": bars[-1].trade_date.isoformat(),
            },
            evidence=(
                f"东财 push2his kline/get（指数 {key}）；"
                f"source={current_source() or 'unknown'}"
            ),
            as_of=ingested_at,
        )


def dedupe_lhb_details(details: list[LhbDetail]) -> list[LhbDetail]:
    """按 `(trade_date, trade_id)` 去重，保留第一条（上游重试/混源会重复返回同一记录）。

    榜单明细与派生统计**必须吃同一份去重后的列表**：仓储层 `replace_lhb` 的兜底去重
    与本函数同键（`(trade_date, trade_id)`），但它只保证 `lhb_record` 不撞主键，
    `derive_lhb` 若拿原始列表会把重复记录算两次
    （`record_count` / `net_amt` / 机构金额全部翻倍）。`trade_id` 为空时退化为
    `code:reason`，与仓储层主键口径一致；同一只股票不同上榜原因是不同 trade_id，
    不能按 code 去重（金额不可跨记录相加）。
    """
    seen: set[tuple[date, str]] = set()
    unique: list[LhbDetail] = []
    for detail in details:
        key = (detail.trade_date, detail.trade_id or f"{detail.code}:{detail.reason}")
        if key in seen:
            continue
        seen.add(key)
        unique.append(detail)
    dropped = len(details) - len(unique)
    if dropped:
        logger.warning(
            "lhb：上游 %d 条明细含 %d 条重复 (trade_date, trade_id)，保留第一条后 %d 条",
            len(details),
            dropped,
            len(unique),
        )
    return unique


class SyncLhb:
    """同步龙虎榜（榜单 + 买卖五席位）。

    只有 `target` 是本批**完整覆盖**的交易日（`get_lhb_detail(target)` 按日取数），
    raw 明细与派生统计都只对它整日先删后插；明细里混进来的其它交易日按主键精确替换、
    不整日删。删除口径由仓储层实现（`replace_lhb` / `replace_lhb_derived`），本用例只负责
    声明目标日，判断不散在两处。本批没有目标日明细时 raw 层与派生层都跳过目标日整日替换、
    记 `no_target_rows` warning 并保留既有行（P9 起两层对称）。
    """

    def __init__(
        self,
        port: MarketSnapshotPort,
        repo: SyncRepository,
        gap_recorder: GapRecorderPort | None = None,
    ) -> None:
        self._port = port
        self._repo = repo
        self._gap_recorder = gap_recorder

    async def execute(
        self, *, trade_date: date | None = None, skip_if_landed: bool = False
    ) -> ToolResult:
        """`skip_if_landed`：该交易日已**完整落库**就直接返回，不再爬东财。

        只给调度器的窗口轮询用（17:00–20:00 每 5 分钟一次）。手动 `sync_marketdata
        --what lhb` 不传这个开关，重跑仍然先删后插，能刷新上游订正。
        """
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        if skip_if_landed and await self._repo.lhb_landed(target):
            return ok(
                {"trade_date": target.isoformat(), "landed": True},
                evidence="lhb_record 当天已有数据且无未收口的 partial 缺口",
                as_of=ingested_at,
            )
        # C 路线评审 F1：取数必须带「三报表是否翻页取尽」的元数据。优先走
        # `get_lhb_batch`（东财适配器实现）；端口没有这个方法时**不能**默认完整——
        # 保守按 partial 处理（不落「已完整落库」声明、fact 走可重试态），把契约
        # 缺口显式暴露出来，而不是静默把未知当成功。
        fetch_batch = getattr(self._port, "get_lhb_batch", None)
        try:
            if fetch_batch is None:
                logger.warning(
                    "lhb：取数端口 %s 未实现 get_lhb_batch（三报表完整性契约），"
                    "本批按 partial 处理，不声明完整落库",
                    type(self._port).__name__,
                )
                details: list[LhbDetail] = await self._port.get_lhb_detail(target)
                partial_reports: tuple[str, ...] = ("contract_unknown",)
            else:
                batch = await fetch_batch(target)
                details = list(batch.details)
                partial_reports = tuple(batch.partial_reports)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 datacenter RPT_DAILYBILLBOARD_DETAILSNEW")
        if not details:
            return missing(
                f"{target} 龙虎榜尚未发布（东财盘后陆续出，通常 19:20 后才稳定）",
                as_of=ingested_at,
            )
        # 落库与派生统计共用同一份去重结果；仓储层的兜底去重只防撞主键，拦住统计翻倍
        # 必须在用例入口先做。
        details = dedupe_lhb_details(details)
        records, seats = await self._repo.replace_lhb(
            target, details, ingested_at=ingested_at
        )
        from app.marketdata.application.lhb_stats import (
            derive_lhb,
            primary_count_anomalies,
        )

        # 派生统计只重写目标日，因此也只派生 `target_details`：顺带日不进入派生计算——
        # 它们只是上游混入的零散记录（本批并不完整覆盖它们那天），`derive_lhb_by_day`
        # 会把它们也派一遍，顺带日任一 primary 的非法 code 都会让整批（raw 已写、未
        # commit）回滚。目标日**一条明细都没有**（全顺带日 / 输入异常）时跳过重写：
        # raw 层已跳过整日删，派生层若照旧拿空组替换，就会把目标日既有派生行删空且
        # 不补——两层在异常输入下不对称。守卫与 raw 层同一原因串（no_target_rows），
        # 正常生产不可达（适配器按请求日盖章），是契约防护。
        target_details = target_day_details(details, target)
        if target_details:
            stats, market, orgs = derive_lhb(target_details, target)
            # `stock_stats` / `market_stat` / `org_stats` 假设每票恰好一条 primary：
            # 0 条让该票无统计、市场家数少算，≥2 条（含 sh600000 / 600000 混写）按归一
            # code 折叠、走共享选择器 `select_primary_trade_id`（|净额| 降序 + trade_id
            # 升序，C 路线评审 F4）——三个派生函数与仓储去重键一致，不会再出现同一票两行
            # 被仓储静默吞掉、家数/金额/营业部桶重复计。派生结果本身不因异常校验改变，
            # 只在写库前把异常点名（warning + fact），不因此判整批失败。
            primary_anomalies = primary_count_anomalies(target_details)
            if primary_anomalies:
                logger.warning(
                    "lhb：目标交易日 %s 有 %d 只票的 is_primary 记录数不为 1"
                    "（0 条=该票无个股统计、市场家数少算；≥2 条=派生统计按归一 code "
                    "去重只留第一条，家数/金额不重复计）：%s",
                    target.isoformat(),
                    len(primary_anomalies),
                    "、".join(
                        f"{code}×{count}" for code, count in primary_anomalies.items()
                    ),
                )
            # 只有目标日是本批「完整覆盖」的交易日（`get_lhb_detail(target)` 按日取数）；
            # 其余交易日是上游混入的零散记录，据其整日重删派生表会静默扩大删除面
            # （删掉这些日子库里既有、不在本批的派生行）。保守起见只重写目标日。
            await self._repo.replace_lhb_derived(
                target,
                stock_stats=stats,
                market_stat=market,
                orgs=orgs,
                ingested_at=ingested_at,
            )
        else:
            stats, market, orgs = [], None, []
            primary_anomalies = {}
            logger.warning(
                "lhb：本批不含目标交易日 %s 的任何明细（no_target_rows），跳过派生统计"
                "重写、保留库里既有的目标日派生行；请核对上游返回与调用方传入的 "
                "trade_date",
                target,
            )
        stray_days = sorted(
            {detail.trade_date for detail in details if detail.trade_date != target}
        )
        if stray_days:
            # 两种情况的派生行为不同，文案必须跟着实际走：目标日有明细时只重写目标日；
            # 全顺带日时上面已跳过整个派生重写，不能说成「只重写目标日」（那是误称）。
            if target_details:
                logger.warning(
                    "lhb：本批混入非目标交易日 %s 的明细，派生统计只重写目标日 %s，"
                    "未整日覆盖这些日期（避免删掉它们库里既有的派生行）",
                    [day.isoformat() for day in stray_days],
                    target.isoformat(),
                )
            else:
                logger.warning(
                    "lhb：本批混入非目标交易日 %s 的明细，且本批不含目标日 %s 的任何"
                    "明细，派生统计整体跳过、未重写任何日期（目标日既有派生行保留；"
                    "raw 层仍会按主键精确替换本批顺带日行）",
                    [day.isoformat() for day in stray_days],
                    target.isoformat(),
                )
        # 席位行可见性：明细有行而写出的席位行为 0 时按「无席位」写入（不升级
        # gap/error，是否升级待产品口径，见 docs/roadmap.md 三·六），但必须点名日期
        # 与明细条数——别让「没有席位行」静默变成「这些票没有席位」。席位行为 0 不等于
        # 上游席位报表为空：席位缺名被丢弃、TRADE_ID 归属不上也会如此，这里只报事实。
        seats_empty = bool(details) and seats == 0
        if seats_empty:
            counts: dict[date, int] = defaultdict(int)
            for detail in details:
                counts[detail.trade_date] += 1
            logger.warning(
                "lhb：本批 %d 条明细未写入任何席位行（seats=0），按「无席位」"
                "写入；成因可能是东财席位报表为空 / 未发布、席位缺名被丢弃或 "
                "TRADE_ID 归属不上（不区分）。日期：%s",
                len(details),
                "、".join(
                    f"{day.isoformat()}：{count} 条"
                    for day, count in sorted(counts.items())
                ),
            )
        # 完整性收口（C 路线评审 F1）：只有「三报表都取尽」且「本批确实覆盖目标日」
        # 才允许声明完整落库（resolve partial 缺口行）；否则保留/新记
        # `market_data_gap`（data_point=lhb, code=partial）行，并在 fact 里写
        # `skipped="fetch_failed"`——调度器既有 `_needs_another_round` 判据据此在
        # 窗口内继续轮询补采，`lhb_landed` 也因这条缺口行不再放行跳过。已落库的
        # 部分照留（下一轮整日替换覆盖），绝不静默把 partial 当成功。
        complete = not partial_reports and bool(target_details)
        if not complete:
            logger.warning(
                "lhb：%s 本批未完整落库（partial_reports=%s%s），已落库部分保留，"
                "记 partial 缺口并允许窗口轮询继续补",
                target.isoformat(),
                list(partial_reports),
                "" if target_details else "、且本批不含目标日明细",
            )
        await self._settle_partial_gap(
            target,
            complete=complete,
            partial_reports=partial_reports,
            ingested_at=ingested_at,
        )
        await self._repo.commit()
        fact: dict[str, Any] = {
            "trade_date": target.isoformat(),
            "records": records,
            "seats": seats,
            # fact 口径：`stats` / `orgs` / `market` / `primary_anomalies` 只统计
            # 目标日；`records` / `seats` / `seats_empty` 是本批口径。
            # `stats` = 个股统计行数、`orgs` = 营业部/席位统计行数，`market` = 本批
            # 是否写出目标日全市场统计（1/0 标记，旧含义是营业部行数；0 = 本批未写，
            # 其中 no_target_rows 分支里库里既有行仍保留）。目标日无明细时派生重写
            # 被跳过（P9 守卫），三个字段均为 0、库里既有派生行保留。
            "stats": len(stats),
            "market": 1 if market is not None else 0,
            "orgs": len(orgs),
            # P9 可见性（审计/排障用，不改变写入与派生结果）：`primary_anomalies`
            # = 目标日 is_primary 条数不为 1 的票（键为归一 code）→ 条数。
            # 空对象在正常路径 = 全部正常；`no_target_rows` 跳过分支 = 未经校验
            # （本批没有目标日明细），消费方不要读成「全部正常」。`seats_empty`
            # = 本批明细非空但未写入任何席位行的 0/1 标记（成因不区分：报表为空 /
            # 席位缺名 / TRADE_ID 归属不上）。见 docs/mcp-tools.md §9.5。
            "primary_anomalies": primary_anomalies,
            "seats_empty": 1 if seats_empty else 0,
            # F1 起：`partial_reports` = 未取尽的报表名（空数组 = 完整）；
            # 不完整时另带 `skipped="fetch_failed"`（调度器窗口内续跑判据）。
            "partial_reports": list(partial_reports),
        }
        if not complete:
            fact["skipped"] = "fetch_failed"
        return ok(
            fact,
            evidence=f"东财 datacenter 龙虎榜 3 报表；source={current_source() or 'eastmoney'}",
            as_of=ingested_at,
        )

    async def _settle_partial_gap(
        self,
        target: date,
        *,
        complete: bool,
        partial_reports: tuple[str, ...],
        ingested_at: datetime,
    ) -> None:
        """把当天 lhb 的 partial 缺口行收口：完整→resolve，不完整→record。

        这行 `market_data_gap`（data_point=lhb, code=partial）是「当天已落库 ≠
        当天完整落库」的持久事实源：`SqlSyncRepository.lhb_landed` 与评分侧
        「已发布」判据都读它（见 docs/collection-schedule.md 龙虎榜窗口轮询）。
        缺口记录失败不拦采集主流程（记录器本身也是容错设计），只在日志点名；
        未配置记录器时仅 fact 的 skipped 态能撑住窗口内补采，跨进程的完整性
        判定退化为「有行即 landed」（旧行为），生产装配（sync_runner）必须注入。
        """
        if self._gap_recorder is None:
            return
        try:
            if complete:
                await self._gap_recorder.resolve(
                    trade_date=target,
                    data_point=LHB_DATA_POINT,
                    code=PARTIAL_GAP_CODE,
                    now=ingested_at,
                )
            else:
                await self._gap_recorder.record(
                    trade_date=target,
                    data_point=LHB_DATA_POINT,
                    error_type="insufficient_rows",
                    code=PARTIAL_GAP_CODE,
                    detail={
                        "partial_reports": list(partial_reports),
                        "served_from": "scheduled_sync",
                        "note": "三报表未全部翻页取尽，已落库部分保留、等窗口轮询继续补",
                    },
                    now=ingested_at,
                )
        except Exception:
            logger.warning("lhb：%s partial 缺口收口失败", target, exc_info=True)


class SyncSectorFlowHistory:
    """回填板块资金流历史（fflow/daykline，每板块最多 90 天）。

    板块清单默认取本地 `sector_daily` 已有的 board_code —— 这样即使 push2 clist 被限流
    （拿不到当日板块榜），也能用历史清单继续回填资金流。

    「哪些板块不用再拉」的基准是**目标交易日**（`trade_date`，默认今天；周末/节假日回退到
    上一交易日），不是本地数据自身的最大日期。用本地最大日期当基准的话，库里一旦整片停在
    某一天（2026-11-23 全部板块停在 11-20），`max(latest)` 就等于那个旧日期、所有板块都被
    判成「已是最新」而永久跳过，采集任务每天记 ok、页面上却永远是旧数据。
    """

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self,
        *,
        board_codes: list[str] | None = None,
        kind: str | None = None,
        trade_date: date | None = None,
        days: int = 90,
        concurrency: int = 2,
        pause_seconds: float = 0.25,
        max_errors: int = 30,
    ) -> ToolResult:
        ingested_at = now_utc()
        target = latest_trading_day(trade_date or trade_date_of(now_cn()))
        codes = board_codes or await self._repo.list_sector_codes(kind)
        if board_codes is None:
            # 申万代码（801010）走的是 swsresearch，不是东财 BKxxxx，本地清单里要排除
            codes = [code for code in codes if code.upper().startswith("BK")]
        # 已经拿到目标交易日资金流的板块不再重复请求：进程重启（uvicorn --reload）会补跑
        # 当天错过的时点，不跳过的话每次重启都会把上千个板块的 90 天历史重拉一遍。
        skipped: list[str] = []
        if board_codes is None and codes:
            latest = await self._repo.list_sector_flow_latest()
            skipped = [
                code
                for code in codes
                if (day := latest.get(code)) is not None and day >= target
            ]
            current = set(skipped)
            codes = [code for code in codes if code not in current]
        if not codes:
            if skipped:
                return ok(
                    {
                        "boards": 0,
                        "rows": 0,
                        "skipped": len(skipped),
                        "trade_date": target.isoformat(),
                        "gaps": [],
                        "gap_count": 0,
                        "stopped": None,  # 全部板块已回填到目标日，本轮即终态（F7 口径）
                    },
                    evidence=(
                        "东财 push2his fflow/daykline"
                        f"（全部板块已回填到目标交易日 {target}，跳过）"
                    ),
                    as_of=ingested_at,
                )
            return missing("本地没有板块清单，先跑一次 --what sector 或传入 --board", as_of=ingested_at)
        sem = asyncio.Semaphore(max(1, concurrency))
        # 取数可以并发（东财 fflow 的瓶颈是网络与限速），但写库必须在共享 session 上串行：
        # `SqlSyncRepository` 与调用方共用同一个 `AsyncSession`，SQLAlchemy 不允许并发
        # `execute`。写只有一条 upsert、耗时可忽略，串行化不影响整体窗口。
        write_lock = asyncio.Lock()
        gaps: list[str] = []

        stopped = False
        consecutive_errors = 0

        async def one(code: str) -> int:
            nonlocal stopped, consecutive_errors
            async with sem:
                if stopped:
                    return 0
                try:
                    points = await self._port.get_sector_flow_history(code, days)
                except (DataUnavailable, InvalidArgument) as exc:
                    gaps.append(f"{code}: {exc}")
                    # 只有**连续**失败才中止（上游整体断连/限流）；零星失败不拖垮整轮，
                    # 已成功板块照常落库，缺口留给下一轮（skipped 会跳过已到目标日的板块）。
                    consecutive_errors += 1
                    if consecutive_errors >= max_errors:
                        stopped = True
                    return 0
                finally:
                    # 东财 fflow 并发稍高就整段断连（Server disconnected），必须限速
                    await asyncio.sleep(pause_seconds)
                consecutive_errors = 0
                async with write_lock:
                    return await self._repo.upsert_sector_flow(
                        code, points, ingested_at=ingested_at
                    )

        written = await gather_cancel_siblings([one(code) for code in codes])
        total = sum(written)
        if total == 0:
            # 补单#2（P1）：首轮全失败不再是纯 `missing()`（fact=None 时调度器解包
            # 后看不见续跑态，`_done` 照写、当天不再自动补）。返回 fact+gap 并存：
            # `ToolResult.ok = gap is None` 语义不变 → sync_runner 零写轮守卫仍记
            # `(sector-flow)` 结构化缺口行；fact.skipped="fetch_failed" → 调度器按
            # 作业时窗（15:40–17:00，每 5 分钟）续跑，窗口关自然收敛，不会 20s 死循环。
            # 已知语义（第 3 轮评审 R1 登记，roadmap 三·六 11）：窗口内每个零写轮都会
            # 走 record_failure，同一 dedupe_key 把 `(sector-flow,"")` 缺口行的
            # attempts 每轮 +1（最多 +16）——attempts 语义是「失败轮数」而非「采集
            # 次数」，在用于告警阈值前不必改。人工补跑不受时窗限制（scheduler.
            # run_now 只做并发/周更闸门，过窗后仍可拉回，评审 R5 实测确认）。
            return ToolResult(
                fact={
                    "boards": len(codes),
                    "rows": 0,
                    "inserted": 0,
                    "skipped": "fetch_failed",
                    "trade_date": target.isoformat(),
                    "gaps": gaps[:5],
                    "gap_count": len(gaps),
                    "stopped": None,
                },
                gap="；".join(gaps) or "无资金流数据",
                evidence="东财 push2his fflow/daykline",
                as_of=ingested_at,
            )
        await self._repo.commit()
        # 只要有缺口就标 stopped="budget"，调度器在 inserted>0 时会自动续跑到补齐；
        # 若下一轮只剩永久失败板块（零写轮）则走上面 skipped="fetch_failed" 分支
        # （同样受作业时窗约束），不会 20s 死循环。
        return ok(
            {
                "boards": len(codes),
                "rows": total,
                # F7（C 路线评审）+ 补单#2：部分板块失败（gaps 非空）时本轮**没干完**，
                # 调度器按 `stopped=="budget" 且 inserted>0` 判续跑（日线回补同形态），
                # 下一轮只重取未落库板块（已回填的被 skip 过滤挡住）；全失败轮
                # （inserted=0）走上面的 `skipped="fetch_failed"` 分支。两种续跑态
                # 都由作业时窗（15:40–17:00，每 5 分钟）收敛，窗口关当天不再排。
                # 全部板块成功时 stopped=None，当天记 done。
                "inserted": total,
                "skipped": len(skipped),
                "trade_date": target.isoformat(),
                "gaps": gaps[:5],
                "gap_count": len(gaps),
                "stopped": "budget" if gaps else None,
            },
            evidence="东财 push2his fflow/daykline",
            as_of=ingested_at,
        )


class SyncSectorMembers:
    """刷新板块成分股（clist `fs=b:BKxxxx`，每页硬上限 100，按 total 翻页）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self,
        *,
        board_codes: list[str] | None = None,
        kind: str | None = None,
        concurrency: int = 2,
    ) -> ToolResult:
        """刷新板块成分。

        网络取数并发（`concurrency` 控制），数据库写入串行：`SqlSyncRepository`
        与调用方共享同一个 `AsyncSession`，SQLAlchemy 不允许并发使用，因此
        `gather` 只做网络请求，拿到结果后再逐个 `replace_sector_members`。
        """
        ingested_at = now_utc()
        codes = board_codes or await self._repo.list_sector_codes(kind)
        if board_codes is None:
            codes = [code for code in codes if code.upper().startswith("BK")]
        if not codes:
            return missing("本地没有板块清单，先跑一次 --what sector 或传入 --board", as_of=ingested_at)
        sem = asyncio.Semaphore(max(1, concurrency))
        gaps: list[str] = []
        boards = 0
        failed = 0
        empty = 0

        async def one(code: str) -> tuple[str, list[str], datetime, str | None] | None:
            nonlocal boards, failed, empty
            async with sem:
                try:
                    members = await self._port.get_sector_members(code)
                except (DataUnavailable, InvalidArgument) as exc:
                    gaps.append(f"{code}: {exc}")
                    failed += 1
                    return None
                if not members:
                    gaps.append(f"{code}: 空成分")
                    empty += 1
                    return None
                boards += 1
                return code, [m.code for m in members], now_utc(), current_source()

        fetched = await asyncio.gather(*(one(code) for code in codes))
        total = 0
        # 网络并发，数据库同一 session 的写入串行。
        for item in fetched:
            if item is not None:
                code, members, observed, source = item
                total += await self._repo.replace_sector_members(
                    code, None, members, ingested_at=observed, source=source
                )
        if total == 0:
            # 全失败/上游全挂：fact 带上 partial，调度器据此不写本周完成标记、冷却后重试
            # （不能退化成 `missing`：`partial` 字段丢了，一次全量故障会锁死整周）。
            return missing("；".join(gaps) or "无成分股数据", as_of=ingested_at,
                           partial=True, failed=failed, empty=empty, gap_count=len(gaps))
        await self._repo.commit()
        return ok(
            {
                "boards": boards,
                "rows": total,
                "gaps": gaps[:5],
                "gap_count": len(gaps),
                "failed": failed,
                "empty": empty,
                # 部分板块取数失败 = 本轮不算完整成功；调度器据此在本周内补跑。
                # 「空成分」是上游正常返回（板块确实没有成分），不算 partial。
                "partial": failed > 0,
            },
            evidence="东财 push2 clist/get（fs=b:BKxxxx）",
            as_of=ingested_at,
        )


class SyncZtReasons:
    """涨停原因落库（同花顺涨停揭秘）：按 (trade_date, code) 幂等 upsert。"""

    def __init__(self, port: ZtReasonPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, trade_date: date, *, now: datetime | None = None) -> ToolResult:
        ingested = now_utc()
        try:
            rows = await self._port.get_zt_reasons(trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), as_of=ingested)
        if not rows:
            return missing(f"{trade_date} 无涨停原因", as_of=ingested)
        written = await self._repo.upsert_zt_reasons(rows, ingested_at=ingested)
        await self._repo.commit()
        return ok(
            {
                "trade_date": trade_date.isoformat(),
                "rows": written,
                "with_reason": sum(1 for row in rows if row.reason),
            },
            evidence=f"同花顺 limit_up_pool reason_type；source={current_source() or 'ths'}",
            as_of=ingested,
        )
