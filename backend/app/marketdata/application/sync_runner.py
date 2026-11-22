"""采集编排：把 marketdata 读接口的数据写进本地库。

从 `scripts/sync_marketdata.py` 原样搬到 app 层，供 CLI 与 API（数据健康闭环修复）共用。
行为与搬迁前逐字节一致：`ALL_WHAT` / `EXTRA_WHAT` / `DEFAULT_INDEXES`、`_universe`、`run_sync`。

每个用例自己 commit，互不影响；调用方负责 container 生命周期。
"""
from __future__ import annotations

from datetime import date

from app.marketdata.application.sync import (
    SyncIndexKline,
    SyncLhb,
    SyncPools,
    SyncSectorDaily,
    SyncSectorFlowHistory,
    SyncSectorMembers,
    SyncZtReasons,
)
from app.marketdata.application.sync_extras import (
    SyncEmotion,
    SyncMinuteBars,
    SyncSealSnapshot,
    SyncStockFlows,
    SyncStockThemes,
    pool_universe,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

ALL_WHAT = ("pools", "reasons", "lhb", "sector", "sector-flow", "members", "index", "emotion")
EXTRA_WHAT = ("flows", "themes", "minute", "seal")
DEFAULT_INDEXES = ("sh", "sz", "cyb", "kc50", "bj50", "hs300")


async def _universe(container: MarketDataContainer, trade_date: date | None) -> list[str]:
    """池子并集：涨停 ∪ 炸板 ∪ 跌停 ∪ 强势股（采集 flows/themes/minute 的默认股票池）。"""
    from app.shared.kernel.time import now_cn as _now

    target = trade_date or _now().date()
    buckets = {}
    for name in ("zt", "zb", "dt"):
        try:
            result = await getattr(container, f"get_{name}_pool").execute(trade_date=target)
        except Exception:  # noqa: BLE001 - 单个池子失败不拖垮整体
            result = None
        fact = getattr(result, "fact", None) if result is not None else None
        buckets[name] = (fact or {}).get("stocks", []) if isinstance(fact, dict) else []
    try:
        sprint = await container.get_sprint_pool.execute()
        sprint_rows = (sprint.fact or {}).get("stocks", []) if isinstance(sprint.fact, dict) else []
    except Exception:  # noqa: BLE001
        sprint_rows = []
    return pool_universe(
        buckets.get("zt"),
        buckets.get("zb"),
        buckets.get("dt"),
        sprint_rows,
    )


async def run_sync(
    container: MarketDataContainer,
    what: list[str],
    *,
    session_scope,
    trade_date: date | None = None,
    indexes: tuple[str, ...] = DEFAULT_INDEXES,
    boards: list[str] | None = None,
    universe: list[str] | None = None,
) -> dict[str, dict]:
    """按 `what` 跑采集，返回 {任务名: 结果 payload}。调用方负责 container 生命周期。"""
    results: dict[str, dict] = {}
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        tasks: list[tuple[str, ToolResult]] = []
        if universe is None and any(kind in what for kind in EXTRA_WHAT):
            universe = await _universe(container, trade_date)
        universe = universe or []
        if "emotion" in what:
            tasks.append(("emotion", await SyncEmotion(container.get_emotion, repo).execute(trade_date=trade_date)))
        if "flows" in what:
            tasks.append(("flows", await SyncStockFlows(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "themes" in what:
            tasks.append(("themes", await SyncStockThemes(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "minute" in what:
            tasks.append(("minute", await SyncMinuteBars(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "seal" in what:
            tasks.append(("seal", await SyncSealSnapshot(container.snapshot_port, repo).execute(trade_date=trade_date)))
        if "pools" in what:
            tasks.append(("pools", await SyncPools(container.eastmoney, repo).execute(trade_date=trade_date)))
        if "reasons" in what:
            day = trade_date or now_cn().date()
            tasks.append(("reasons", await SyncZtReasons(container.ths, repo).execute(day)))
        if "lhb" in what:
            tasks.append(("lhb", await SyncLhb(container.eastmoney, repo).execute(trade_date=trade_date)))
        if "sector" in what:
            tasks.append(("sector", await SyncSectorDaily(container.eastmoney, repo).execute(trade_date=trade_date)))
        if "sector-flow" in what:
            tasks.append((
                "sector-flow",
                await SyncSectorFlowHistory(container.eastmoney, repo).execute(board_codes=boards),
            ))
        if "members" in what:
            tasks.append((
                "members",
                await SyncSectorMembers(container.eastmoney, repo).execute(board_codes=boards),
            ))
        if "index" in what:
            for index in indexes:
                result = await SyncIndexKline(container.kline_port, repo).execute(index)
                tasks.append((f"index:{index}", result))
        for name, result in tasks:
            results[name] = result.to_dict()
    return results
