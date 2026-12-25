"""采集编排：把 marketdata 读接口的数据写进本地库。

从 `scripts/sync_marketdata.py` 原样搬到 app 层，供 CLI 与 API（数据健康闭环修复）共用。
行为与搬迁前逐字节一致：`ALL_WHAT` / `EXTRA_WHAT` / `DEFAULT_INDEXES`、`_universe`、`run_sync`。

**铁律：同步用例的数据来源必须是上游，不能用本库的「读优先」包装端口。**
`container.kline_port` / `snapshot_port` / `quote_port` / `get_emotion` 都是
`LockedFirst*`（盘后先读本库）。拿它们做同步就是自举——同步把库里的旧行读出来再写回库，
库里永远学不到新的一天（2026-11-23 指数盘后停在 11-20 就是这个原因）。
同步一律用 `container.source_*`：源端口只连上游，不读本库。

每个用例自己 commit，互不影响；调用方负责 container 生命周期。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import column, select, table

from app.marketdata.application.sync import (
    SyncIndexKline,
    SyncLhb,
    SyncPools,
    SyncSectorDaily,
    SyncSectorFlowHistory,
    SyncSectorMembers,
    SyncSprintPool,
    SyncZtReasons,
)
from app.marketdata.application.sync_daily_tables import SyncMarginTrade, SyncPoolFlow
from app.marketdata.application.sync_extras import (
    SyncEmotion,
    SyncMinuteBars,
    SyncOverseasKline,
    SyncSealSnapshot,
    SyncStockFlows,
    SyncStockThemes,
    pool_universe,
)
from app.marketdata.application.sync_securities import SyncSecurities
from app.marketdata.application.sync_security_status import SyncSecurityStatus
from app.marketdata.application.sync_stock_status_history import SyncStockStatusHistory
from app.marketdata.domain import index_catalog
from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND
from app.marketdata.domain.source_health import current_source
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.provenance import HealthTaggedPort, SourceTaggedPort
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn
from app.shared.kernel.trading_rules import is_stock_code

logger = logging.getLogger(__name__)

ALL_WHAT = (
    "pools",
    "reasons",
    "lhb",
    "sector",
    "sector-flow",
    "members",
    "index",
    "emotion",
    "sprint",
)
EXTRA_WHAT = ("flows", "themes", "minute", "seal")
#: 日更、且不需要股票池的表（item 115 / 172 / 193）。`overseas` 是 10 条外盘指数、
#: `margin` 写上游最近 5 个交易日（窗口内自愈）、`pool-flow` 从同交易日已落库的四张表派生、
#: `float-shares` 是全市场证券主数据 + 流通股本（item 193 起新股会 INSERT；任务名沿用历史名，
#: `securities` 是同一件事的规范别名，两者只跑一次）、`security-status` 是盘前风险警示板
#: ST 快照（08:30 只取 1–2 页）。
DAILY_TABLE_WHAT = (
    "overseas",
    "margin",
    "pool-flow",
    "float-shares",
    "securities",
    "security-status",
)
#: 个股日线（全市场逐只，5900 只十几分钟到一两个小时），默认不跑，要显式指定。
#: 不放进 EXTRA_WHAT：那批按「池子并集」取股票，日线要的是全市场。
KLINE_WHAT = ("kline",)
#: `--what kline` 一次的窗口：最近 30 天，重跑就能把断点/漏采的几天补齐。
KLINE_WINDOW_DAYS = 30
DEFAULT_INDEXES = index_catalog.default_index_keys()


#: 自选 / 持仓的只读投影（跨域不 import 对方 ORM 模型，见 _holder_codes）
_WATCH_ITEM = table("watch_item", column("code"))
_POSITION = table("oms_position", column("code"), column("qty_total"))


async def _holder_codes(session) -> list[str]:
    """自选 + 持仓（`qty_total > 0`）的代码：只读投影。

    `watch_item` 归 agent 域、`oms_position` 归 trading 域，跨域刻意不 import 对方的
    ORM 模型，只按表名取列（与 `shared/events/infrastructure/directory.py` 同口径）。
    用户点开个股详情看的往往是这两类票，池子并集覆盖不到它们，历史分时就会缺。

    **只收 6 位个股代码**：`watch_item` 允许指数短键（`sh`/`hs300`…）和涨跌家数
    `market`（docs/api-reference.md「自选」三类目标），它们没有个股级的资金流 / 题材 /
    分钟线。把这些目标当代码打给上游会抛 `InvalidArgument` 并中断整批采集
    （2026-11-30），所以在这里就剥掉——这是正常的目标类型，记 INFO 不记 WARNING。
    """
    watched = (await session.execute(select(_WATCH_ITEM.c.code))).scalars().all()
    held = (
        await session.execute(select(_POSITION.c.code).where(_POSITION.c.qty_total > 0))
    ).scalars().all()
    codes: list[str] = []
    non_stock: list[str] = []
    for raw in (*watched, *held):
        code = str(raw).strip() if raw else ""
        if not code:
            continue
        (codes if is_stock_code(code) else non_stock).append(code)
    if non_stock:
        logger.info(
            "sync: 自选/持仓里的非个股目标按目标类型跳过（指数/涨跌家数不采个股级数据）：%s",
            non_stock,
        )
    return codes


async def _universe(
    container: MarketDataContainer,
    trade_date: date | None,
    *,
    extra: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """池子并集：涨停 ∪ 炸板 ∪ 跌停 ∪ 强势股 ∪ 自选持仓（采集 flows/themes/minute 的默认股票池）。"""
    from app.shared.kernel.time import now_cn as _now

    target = trade_date or _now().date()
    buckets = {}
    for name in ("zt", "zb", "dt"):
        try:
            # 源端口（不读本库）：同步链路的股票池也必须是上游当天的，不能用读优先包装
            pool = getattr(container, f"source_{name}_pool")
            result = await pool.execute(trade_date=target)
        except Exception:  # noqa: BLE001 - 单个池子失败不拖垮整体
            result = None
        fact = getattr(result, "fact", None) if result is not None else None
        buckets[name] = (fact or {}).get("stocks", []) if isinstance(fact, dict) else []
    try:
        # 源端口（不读本库）：强势股池盘后已定格，读优先包装会拿库里的旧行当上游
        sprint = await container.source_sprint_pool.execute(trade_date=target)
        sprint_rows = (sprint.fact or {}).get("stocks", []) if isinstance(sprint.fact, dict) else []
    except Exception:  # noqa: BLE001
        sprint_rows = []
    return pool_universe(
        buckets.get("zt"),
        buckets.get("zb"),
        buckets.get("dt"),
        sprint_rows,
        extra=extra,
    )


def _batch_port(container: MarketDataContainer, attr: str) -> Any:
    """批量任务的源端口（P5.5）：routed 交给路由器，legacy 补一层记源代理。

    `container.source_*` 是「只连上游、不读本库」的端口（见模块头铁律）。
    routed 模式下端口自己会 `note_source` + 回写健康；legacy 模式的
    `source_snapshot_port` / `source_minute_port` / `source_overseas_port` 是裸主源，
    交给写用例前套一层 `SourceTaggedPort`，保持 P3 provenance 不退化。
    不改 container 的公开端口身份（`test_container_exposes_unwrapped_source_ports`
    钉着「legacy 的 source_snapshot_port 就是 primary」）。
    """
    port = getattr(container, attr, None)
    if port is None:
        return None
    if getattr(container, "routed", False):
        return port
    return SourceTaggedPort(getattr(container, "primary_name", "eastmoney"), port)


async def run_sync(
    container: MarketDataContainer,
    what: list[str],
    *,
    session_scope,
    trade_date: date | None = None,
    indexes: tuple[str, ...] = DEFAULT_INDEXES,
    boards: list[str] | None = None,
    universe: list[str] | None = None,
    seal_slot: str | None = None,
    skip_if_landed: tuple[str, ...] = (),
    margin_days: int = 5,
    only_due: tuple[str, ...] = (),
    now: datetime | None = None,
) -> dict[str, dict]:
    """按 `what` 跑采集，返回 {任务名: 结果 payload}。调用方负责 container 生命周期。

    `margin_days`：`margin` 任务向上游要多少个交易日的行（默认 5，上游 `pageSize`
    上限 30）。窗口外历史回补用 `--margin-days N`（见 `docs/data-bootstrap.md`）。

    `seal_slot`：调度器按任务名（`seal:10:00`）传入的目标时点。**必须显式传**——
    进程重启后补跑时，时钟早已过了时点窗口，靠当下时刻反推会返回
    `outside_seal_slot` 把这一槽静默丢掉（2026-11-23 10:00 槽就是这么没的）。
    显式传时点后，补跑的数据以 `late=True` 落库，不丢也不冒充准时。

    `skip_if_landed`：这些 `what` 当天数据已在库就跳过（不重复爬上游）。目前只有
    `lhb` 实现了这一步——它盘后窗口轮询 5 分钟一次，手动 CLI 补过的数不该再爬。
    新增其它 `what` 进来时必须自己实现同样的跳过，否则这个参数对它无效。

    `now`：本次采集的墙钟时刻。生产不传时取 `now_cn()`（行为不变）；测试注入固定
    时刻，让「补跑是否迟到」「缺省交易日是哪天」不再取决于跑测试的时间。
    """
    moment = now or now_cn()
    results: dict[str, dict] = {}
    # P5.5：批量路径按能力换端口。
    # - 有等价源的（pools/sprint/sector/sector-flow/members/minute/overseas）走
    #   `container.source_*`：routed 模式由 SourceRouter 选源并回写健康；legacy
    #   仍是主源直连，行为与之前一致。
    # - 无等价源的（lhb/margin/flows/themes/float-shares）保留直连东财，但套一层
    #   `HealthTaggedPort` 把成功/失败喂给健康存储。**只标内存脏**，由调度器每
    #   `SOURCE_HEALTH_FLUSH_SECONDS`（15s）批量落库——逐请求写表会把 3 秒轮询
    #   放大成写热点（设计稿 §7 风险 5）。
    health = getattr(container, "health_store", None)
    direct_primary = getattr(container, "eastmoney", None)

    def direct(capability: DataCapability) -> Any:
        if direct_primary is None:
            return None
        if health is not None:
            return HealthTaggedPort("eastmoney", direct_primary, capability, health)
        return SourceTaggedPort("eastmoney", direct_primary)

    flows_port = direct(DataCapability.STOCK_FLOW)
    themes_port = direct(DataCapability.SECTOR_MEMBERS)
    lhb_port = direct(DataCapability.LHB)
    margin_port = direct(DataCapability.MARGIN)
    securities_port = direct(DataCapability.SECURITY_MASTER)
    snapshot_port = _batch_port(container, "source_snapshot_port")
    minute_port = _batch_port(container, "source_minute_port")
    overseas_port = _batch_port(container, "source_overseas_port")
    ths: Any = (
        SourceTaggedPort("ths", container.ths)
        if getattr(container, "ths", None) is not None
        else None
    )
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        tasks: list[tuple[str, ToolResult]] = []
        if universe is None and any(kind in what for kind in EXTRA_WHAT if kind != "flows"):
            universe = await _universe(
                container,
                trade_date or moment.date(),
                extra=await _holder_codes(session),
            )
        universe = universe or []
        if "emotion" in what:
            tasks.append(("emotion", await SyncEmotion(container.source_emotion, repo).execute(trade_date=trade_date)))
        if "flows" in what:
            # 全市场个股资金流（板块本地聚合的原料）：universe 取目标交易日 kline_daily 的全体代码。
            # 旧口径「三池 ∪ 持仓」只覆盖 199 只（11-23 实测），板块求和会集体失真；
            # 当天日线还没落（kline 15:10 任务失败）时退回三池，至少别整轮空转。
            flow_universe = universe
            if not flow_universe:
                target = trade_date or moment.date()
                flow_universe = await repo.kline_codes_on(target)
                if not flow_universe:
                    flow_universe = await _universe(
                        container, target, extra=await _holder_codes(session)
                    )
            tasks.append((
                "flows",
                await SyncStockFlows(flows_port, repo).execute(
                    flow_universe, trade_date=trade_date
                ),
            ))
        if "themes" in what:
            tasks.append(("themes", await SyncStockThemes(themes_port, repo).execute(universe, trade_date=trade_date)))
        if "minute" in what:
            tasks.append(("minute", await SyncMinuteBars(minute_port, repo).execute(universe, trade_date=trade_date)))
        if "seal" in what:
            tasks.append((
                "seal",
                await SyncSealSnapshot(snapshot_port, repo).execute(
                    slot=seal_slot, trade_date=trade_date, now=moment
                ),
            ))
        if "pools" in what:
            tasks.append(("pools", await SyncPools(snapshot_port, repo).execute(trade_date=trade_date)))
        if "sprint" in what:
            tasks.append(
                ("sprint", await SyncSprintPool(snapshot_port, repo).execute(trade_date=trade_date))
            )
        if "reasons" in what:
            day = trade_date or moment.date()
            tasks.append(("reasons", await SyncZtReasons(ths, repo).execute(day)))
        if "lhb" in what:
            tasks.append((
                "lhb",
                await SyncLhb(
                    lhb_port, repo, getattr(container, "gap_recorder", None)
                ).execute(
                    trade_date=trade_date, skip_if_landed="lhb" in skip_if_landed
                ),
            ))
        if "sector" in what:
            tasks.append(("sector", await SyncSectorDaily(snapshot_port, repo).execute(trade_date=trade_date)))
        if "sector-flow" in what:
            tasks.append((
                "sector-flow",
                await SyncSectorFlowHistory(snapshot_port, repo).execute(
                    board_codes=boards, trade_date=trade_date
                ),
            ))
        if "sector" in what or "sector-flow" in what:
            # 五列派生值依赖三张表：sector_daily（15:25）、sector_flow_daily（15:40）、
            # zt_pool（15:05）。两个任务各自跑完都刷一次（幂等）：
            # sector 先填 rank_pct/crowd/share_delta，sector-flow 再补 main_net。
            metrics_day = trade_date or moment.date()
            metrics = await repo.refresh_sector_daily_metrics(metrics_day)
            logger.info("sector_daily 派生列刷新：%s %s", metrics_day, metrics)
        if "members" in what:
            tasks.append((
                "members",
                await SyncSectorMembers(snapshot_port, repo).execute(board_codes=boards),
            ))
        if "overseas" in what:
            # 外盘日线：近 520 根 upsert（幂等由 (secid, us_date) 主键保证）。
            # 调度器按各市场收盘时点跑，`only_due` 时只采这一拍到期的标的；
            # CLI 手动跑不带它，全量补历史。
            tasks.append(
                (
                    "overseas",
                    await SyncOverseasKline(overseas_port, repo).execute(
                        only_due="overseas" in only_due, now=moment
                    ),
                )
            )
        if "margin" in what:
            tasks.append(
                (
                    "margin",
                    await SyncMarginTrade(
                        margin_port, repo, container.calendar
                    ).execute(trade_date=trade_date, days=margin_days),
                )
            )
        if "float-shares" in what or "securities" in what:
            # 全市场证券主数据 + 股本：clist 逐页取 f14/f26/f21/f2；
            # 新代码仅在拿到真实上市日时 INSERT，已有行刷新 name/market/board/is_st、
            # 只补 NULL 上市日、刷股本；同一次请求顺带合并 ST 历史区间。
            tasks.append(
                (
                    # 任务名沿用 `float-shares`：调度/数据健康/手动触发都按它取结果，
                    # 换名会让今晚的头一次健康检查误报「今天没跑」。`securities` 只是 CLI 别名。
                    "float-shares",
                    await SyncSecurities(
                        securities_port,
                        repo,
                        history=SyncStockStatusHistory(repo),
                    ).execute(trade_date=trade_date),
                )
            )
        if "security-status" in what:
            # 盘前风险警示板快照：只取 ST 板 1–2 页，命中置 true；完整列表时才清 false。
            # 与 15:06 全量共用同一套历史区间写入（08:30 先记、15:06 纠正名称）。
            tasks.append(
                (
                    "security-status",
                    await SyncSecurityStatus(
                        securities_port,
                        repo,
                        history=SyncStockStatusHistory(repo),
                    ).execute(trade_date=trade_date),
                )
            )
        if "pool-flow" in what:
            tasks.append(
                ("pool-flow", await SyncPoolFlow(repo).execute(trade_date=trade_date))
            )
        if "index" in what:
            for index in indexes:
                result = await SyncIndexKline(container.source_kline_port, repo).execute(index)
                tasks.append((f"index:{index}", result))
        if "kline" in what:
            day = trade_date or moment.date()
            collected = await container.collect_daily_kline.execute(
                beg=day - timedelta(days=KLINE_WINDOW_DAYS), end=day
            )
            payload = collected.to_payload()
            if collected.gaps and not collected.inserted:
                # payload 里已有 "as_of"（ISO 字符串），不能再显式传 as_of，
                # 否则 TypeError: got multiple values for keyword argument 'as_of'。
                # 用 collected.as_of（datetime）覆盖，语义与 ok 分支一致。
                gap_extra = {**payload, "as_of": collected.as_of}
                tasks.append(
                    (
                        "kline",
                        missing(
                            "；".join(collected.gaps[:3]),
                            evidence=f"kline/get klt=101 fqt=0；source={current_source() or 'unknown'}",
                            **gap_extra,
                        ),
                    )
                )
            else:
                tasks.append(
                    (
                        "kline",
                        ok(
                            payload,
                            evidence=f"kline/get klt=101 fqt=0；source={current_source() or 'unknown'}",
                            as_of=collected.as_of,
                        ),
                    )
                )
        if {"members", "kline"} & set(what):
            from app.marketdata.application.sector_history import RebuildLocalSectorHistory

            # 收盘后补当天；盘中仅重算已收盘日期，避免把半截日线当成日终水位。
            local = await RebuildLocalSectorHistory(repo).recent(now=moment)
            results["sector-local-history"] = ToolResult(
                fact=local,
                gap="；".join(local["gaps"]) or None,
                evidence="sector_member_snapshot + kline_daily（同日成分聚合）",
                as_of=moment,
            ).to_dict()
        await _record_gaps(
            container,
            tasks,
            trade_date or moment.date(),
            moment,
            has_data=getattr(repo, "has_trade_data", None),
        )
        for name, result in tasks:
            results[name] = result.to_dict()
    return results


async def _record_gaps(
    container: MarketDataContainer,
    tasks: list[tuple[str, ToolResult]],
    day: date,
    moment: datetime,
    *,
    has_data: Callable[[str, date], Awaitable[bool]] | None = None,
) -> None:
    """P3.3：把每个调度数据点的失败落缺口、成功置已解决。

    只记 `run_sync` 产出的任务（调度数据点）；实时读请求失败不写这里。
    缺口写入失败不影响采集结果（记录器自己吞异常并告警）。

    `has_data(data_point, trade_date)`：混合场景下判断「被拒日期库内是否已有有效行」。
    有就只保留 fact/task_run 里的结构化 `rejected_dates`，不再新建未解决缺口——那种
    缺口永远不可能被下一次成功 resolve（守卫拒的是上游脏行，不是库内数据），只会
    形成每天重复的 warn 噪音。目标日被拒仍按既有语义记缺口；未注入检查函数时
    （旧调用方/单测）一律按「没有数据」记，保持原行为。
    """
    recorder = getattr(container, "gap_recorder", None)
    if recorder is None:
        return
    from app.marketdata.domain.gap import classify_error

    for name, result in tasks:
        try:
            written_days = _written_dates(result.fact)
            if _is_expected_skip(result):
                # 预期内的跳过不是缺口：不写 market_data_gap，并把目标日/已写日的
                # 历史未解决行合上（item 500：否则每天一条、永远 resolve 不掉）。
                for resolved_day in sorted({day, *written_days}):
                    await recorder.resolve(
                        trade_date=resolved_day, data_point=name, now=moment
                    )
                logger.info(
                    "采集缺口：%s 本轮只有预期内跳过（%s），不记缺口",
                    name,
                    result.gap,
                )
                continue
            # 只要实际写入了日期就 resolve，**不依赖 result.ok**：margin 部分行被单位
            # 守卫拒绝时仍会带 gap（ok=False），但 valid 行已经落库。旧实现只在 ok 时
            # resolve，已写日期的旧缺口会一直留到窗口外才再被看见。
            # ok 时仍额外 resolve 目标日（任务成功即视为当天已有数据）。
            resolved_days = ({day, *written_days} if result.ok else set(written_days))
            for written_day in sorted(resolved_days):
                await recorder.resolve(
                    trade_date=written_day, data_point=name, now=moment
                )
            rejected_dates = _rejected_dates(result.fact)
            if not result.ok and not written_days:
                # 整轮零写入（目标日没有数据）：给目标日记一条缺口，被拒日期放进 detail。
                detail: dict[str, object] = {
                    "gap": result.gap,
                    "evidence": result.evidence,
                    "served_from": "scheduled_sync",
                }
                if rejected_dates:
                    # 结构化缺口：哪些日期被拒（margin 单位守卫）。文本 gap 仍保留给人读，
                    # 这里给数据健康/告警按日期消费，不用再解析中文句子。
                    detail["rejected_dates"] = rejected_dates
                await recorder.record(
                    trade_date=day,
                    data_point=name,
                    error_type=classify_error(
                        result.gap, error_type=_structured_error_type(result)
                    ),
                    detail=detail,
                    now=moment,
                )
            elif rejected_dates:
                # 混合场景（有 valid 行落库 + 某些日期被单位守卫拒绝）：上面的分支不会写，
                # 但被拒日期确实是缺数据，逐日记一条，否则这部分在缺口表里完全不可见。
                # 目标日被拒但其它日期有效（显式 `--date` 回补）也走这里，记为当天的缺口。
                for rejected in rejected_dates:
                    rejected_day = date.fromisoformat(rejected)
                    if rejected_day in written_days:
                        continue
                    # 目标日被拒按既有语义记缺口（本轮目标日确实没写入）。
                    # 非目标日：库内已有有效行时只保留 fact 里的结构化 rejected_dates，
                    # 不再新建一条无法消解的未解决缺口（每天重复的 warn 噪音）。
                    if rejected_day != day and await _has_existing_rows(
                        has_data, name, rejected_day
                    ):
                        # 库内已有有效行：不新建缺口；但此前若记过未解决缺口，数据既然
                        # 已经在了就顺手 resolve，否则它会一直挂到窗口外才被看见。
                        await recorder.resolve(
                            trade_date=rejected_day, data_point=name, now=moment
                        )
                        logger.info(
                            "采集缺口：%s 的 %s 被单位守卫拒绝，但库内已有有效行，"
                            "不新建未解决缺口并 resolve 既有缺口"
                            "（事实见 task_run/result 的 rejected_dates）",
                            name,
                            rejected_day,
                        )
                        continue
                    await recorder.record(
                        trade_date=rejected_day,
                        data_point=name,
                        error_type=classify_error(
                            result.gap, error_type=_structured_error_type(result)
                        ),
                        detail={
                            "gap": result.gap,
                            "evidence": result.evidence,
                            "served_from": "scheduled_sync",
                            "rejected_dates": [rejected],
                        },
                        now=moment,
                    )
        except Exception:
            logger.warning("记录采集缺口失败：%s", name, exc_info=True)


async def _has_existing_rows(
    has_data: Callable[[str, date], Awaitable[bool]] | None,
    data_point: str,
    day: date,
) -> bool:
    """`has_data` 的容错包装：检查失败按「没有数据」处理，缺口照记。

    缺口是可见性兜底，不能因为一次存在性查询失败就把失败藏起来。
    """
    if has_data is None:
        return False
    try:
        return bool(await has_data(data_point, day))
    except Exception:
        logger.warning(
            "检查库内是否已有数据失败（%s %s），按无数据处理", data_point, day, exc_info=True
        )
        return False


def _structured_error_type(result: ToolResult) -> str | None:
    """`ToolResult.extra` 里的结构化错误类型（调用方按异常类型传入）。"""
    raw = getattr(result, "extra", None)
    if not isinstance(raw, dict):
        return None
    value = raw.get("error_type")
    return value if isinstance(value, str) and value else None


def _is_expected_skip(result: ToolResult) -> bool:
    """采集器是否把本轮 gap 标成了「预期内跳过、不是缺口」。"""
    raw = getattr(result, "extra", None)
    if not isinstance(raw, dict):
        return False
    return raw.get("gap_kind") == EXPECTED_SKIP_GAP_KIND


def _written_dates(fact: object) -> list[date]:
    """fact 里 `written_dates`（任务实际写到的交易日）→ date 列表；没有/非法返回空。"""
    if not isinstance(fact, dict):
        return []
    raw = fact.get("written_dates")
    if not isinstance(raw, list):
        return []
    days: list[date] = []
    for item in raw:
        try:
            days.append(date.fromisoformat(str(item)))
        except ValueError:
            continue
    return days


def _rejected_dates(fact: object) -> list[str]:
    """fact 里结构化的 `rejected_dates`（被拒日期，ISO 字符串）→ 合法字符串列表。"""
    if not isinstance(fact, dict):
        return []
    raw = fact.get("rejected_dates")
    if not isinstance(raw, list):
        return []
    days: list[str] = []
    for item in raw:
        try:
            days.append(date.fromisoformat(str(item)).isoformat())
        except ValueError:
            continue
    return days
