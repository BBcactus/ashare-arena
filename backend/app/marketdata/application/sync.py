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
from collections.abc import Coroutine
from datetime import date, datetime, timedelta
from typing import Any

from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import (
    DtStock,
    IndexMetaRow,
    LhbDetail,
    SectorFlow,
    ZbStock,
    ZtStock,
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
    声明目标日，判断不散在两处。本批没有目标日明细时 raw 层跳过整日删并记
    `no_target_rows` warning（派生层仍按目标日重写，见 docs/roadmap.md 三·六第 5 项）。
    """

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self, *, trade_date: date | None = None, skip_if_landed: bool = False
    ) -> ToolResult:
        """`skip_if_landed`：该交易日已在库里就直接返回，不再爬东财。

        只给调度器的窗口轮询用（17:00–20:00 每 5 分钟一次）。手动 `sync_marketdata
        --what lhb` 不传这个开关，重跑仍然先删后插，能刷新上游订正。
        """
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        if skip_if_landed and await self._repo.lhb_landed(target):
            return ok(
                {"trade_date": target.isoformat(), "landed": True},
                evidence="lhb_record 当天已有数据",
                as_of=ingested_at,
            )
        try:
            details: list[LhbDetail] = await self._port.get_lhb_detail(target)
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
        from app.marketdata.application.lhb_stats import derive_lhb_by_day

        # 派生统计按明细各自的交易日分组，保证目标日的 record_count / net_amt / 机构
        # 金额只数目标日的记录，不被上游混入的其它交易日拉高；目标日无明细时保留空组，
        # 仍能清掉库里旧的目标日派生行。
        derived_by_day = derive_lhb_by_day(details, target)
        stats, market, orgs = derived_by_day[target]
        # 只有目标日是本批「完整覆盖」的交易日（`get_lhb_detail(target)` 按日取数）；
        # 其余交易日是上游混入的零散记录，据其整日重删派生表会静默扩大删除面
        # （删掉这些日子库里既有、不在本批的派生行）。保守起见只重写目标日，其余跳过并
        # 记 warning——口径与遗留项见 docs/roadmap.md 三·六、docs/collection-schedule.md。
        await self._repo.replace_lhb_derived(
            target,
            stock_stats=stats,
            market_stat=market,
            orgs=orgs,
            ingested_at=ingested_at,
        )
        stray_days = sorted(day for day in derived_by_day if day != target)
        if stray_days:
            logger.warning(
                "lhb：本批混入非目标交易日 %s 的明细，仅重写目标日 %s 的派生统计，"
                "未整日覆盖这些日期（避免删掉它们库里既有的派生行）",
                [day.isoformat() for day in stray_days],
                target.isoformat(),
            )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "records": records,
                "seats": seats,
                # fact 口径（2026-12-04 P7 起）：均只统计目标日。`stats` = 个股统计行数、
                # `orgs` = 营业部/席位统计行数，`market` = 当日全市场统计是否落库（1/0 标记，
                # 旧含义是营业部行数，见 docs/mcp-tools.md 的采集结果说明与 changelog P7 条目）。
                "stats": len(stats),
                "market": 1 if market is not None else 0,
                "orgs": len(orgs),
            },
            evidence=f"东财 datacenter 龙虎榜 3 报表；source={current_source() or 'eastmoney'}",
            as_of=ingested_at,
        )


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
                        "stopped": False,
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

        async def one(code: str) -> int:
            nonlocal stopped
            async with sem:
                if stopped:
                    return 0
                try:
                    points = await self._port.get_sector_flow_history(code, days)
                except (DataUnavailable, InvalidArgument) as exc:
                    gaps.append(f"{code}: {exc}")
                    if len(gaps) >= max_errors:
                        stopped = True
                    return 0
                finally:
                    # 东财 fflow 并发稍高就整段断连（Server disconnected），必须限速
                    await asyncio.sleep(pause_seconds)
                async with write_lock:
                    return await self._repo.upsert_sector_flow(
                        code, points, ingested_at=ingested_at
                    )

        written = await gather_cancel_siblings([one(code) for code in codes])
        total = sum(written)
        if total == 0:
            return missing("；".join(gaps) or "无资金流数据", as_of=ingested_at)
        await self._repo.commit()
        return ok(
            {
                "boards": len(codes),
                "rows": total,
                "skipped": len(skipped),
                "trade_date": target.isoformat(),
                "gaps": gaps[:5],
                "gap_count": len(gaps),
                "stopped": stopped,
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
