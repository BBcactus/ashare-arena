"""能力级探活（P2.2）：把 `system/infrastructure/datasource_probe.py` 的
`_probe_*` 方法体迁到 marketdata 域，按**能力**而不是按管理后台端点命名。

为什么迁：P2 的健康快照是 `(源, 能力)` 维度，探活必须按同一维度产出
`ok/failed`；旧 `MarketDatasourceProber` 按端点（`spec.probe`）打一次请求，
一个端点可能横跨多个能力。新 prober 只做「本源在本能力上能否返回可解析的数据」，
不写业务表、不推进游标。

`MarketDatasourceProber` 仍是管理后台「手动探活」的薄兼容包装（把能力结果映射回
`ProbeOutcome`），见 `system/infrastructure/datasource_probe.py`。
"""
from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any

from app.marketdata.domain.source_health import SourceProbeResult
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import now_cn

PROBE_CODES = ("600519", "000001", "300750")
#: 竞价探活只验证「源通 + 能返回竞价数据」，不拉全市场（见 `_probe_auction`）。
AUCTION_PROBE_CODES = ("600519", "300750")
NEWS_PROBE_LIMIT = 5
DAILY_KLINE_LOOKBACK_DAYS = 30

PortFactory = Callable[[str, DataCapability], Any | None]
Handler = Callable[[Any, date], Awaitable[str]]


def _count(rows: Any) -> int:
    if rows is None:
        return 0
    try:
        return len(rows)
    except TypeError:
        return 1


def _first_sector_code(boards: Any) -> str | None:
    for row in boards or []:
        code = getattr(row, "sector_code", None)
        if code:
            return str(code)
    return None


# -- 各能力探活 -------------------------------------------------------------
async def _probe_quote(adapter: Any, today: date) -> str:
    quotes = await adapter.get_quotes(list(PROBE_CODES))
    first = next(iter(quotes.values()), None) if isinstance(quotes, dict) else None
    price = getattr(first, "price", None) or getattr(first, "last", None)
    return f"行情 {_count(quotes)} 只（样例 600519 价 {price}）"


async def _probe_index_quote(adapter: Any, today: date) -> str:
    quotes = await adapter.get_index_quotes(["1.000001"])
    return f"指数行情 {_count(quotes)} 只"


async def _probe_depth(adapter: Any, today: date) -> str:
    depth = await adapter.get_depth("600519")
    bids = getattr(depth, "bids", None) or []
    asks = getattr(depth, "asks", None) or []
    return f"五档 600519：买 {_count(bids)} 档 / 卖 {_count(asks)} 档"


async def _probe_kline_stock(adapter: Any, today: date) -> str:
    rows = await adapter.get_kline_daily("600519", count=5)
    return f"600519 日线 {_count(rows)} 根"


async def _probe_kline_index(adapter: Any, today: date) -> str:
    rows = await adapter.get_index_kline("sh", count=5)
    return f"上证指数日线 {_count(rows)} 根"


async def _probe_kline_index_all(adapter: Any, today: date) -> str:
    rows = await adapter.get_index_kline_all("sh")
    return f"上证指数全量日线 {_count(rows)} 根"


async def _probe_daily_kline(adapter: Any, today: date) -> str:
    beg = today - timedelta(days=DAILY_KLINE_LOOKBACK_DAYS)
    rows = await adapter.get_daily_kline("600519", beg, today)
    return f"600519 日线归档 {_count(rows)} 根"


async def _probe_daily_snapshot(adapter: Any, today: date) -> str:
    snapshot = await adapter.get_daily_snapshot(today)
    return f"{today} 全市场日快照 {'有' if snapshot is not None else '无'}"


async def _probe_minute(adapter: Any, today: date) -> str:
    rows = await adapter.get_minute_bars("600519", count=5)
    return f"600519 5 分钟线 {_count(rows)} 根"


async def _probe_index_minute(adapter: Any, today: date) -> str:
    rows = await adapter.get_index_minute_bars("sh", count=5)
    return f"上证指数分钟线 {_count(rows)} 根"


def _accepts_codes(fetch: Callable[..., Any]) -> bool:
    """`fetch_auction` 是否接受 `codes` 参数（源之间能窄探的粒度不同）。"""
    try:
        return "codes" in inspect.signature(fetch).parameters
    except (TypeError, ValueError):
        return False


async def _probe_auction(adapter: Any, today: date) -> str:
    # 新浪能按代码窄探；东财 clist 是全市场快照，没有 codes 参数，只能整市场拉。
    fetch = adapter.fetch_auction
    if _accepts_codes(fetch):
        rows = await fetch(codes=list(AUCTION_PROBE_CODES))
        return f"竞价快照 {_count(rows)} 条（样例 {'/'.join(AUCTION_PROBE_CODES)}）"
    rows = await fetch()
    return f"竞价快照 {_count(rows)} 条（源站整市场一次拉取）"


async def _probe_auction_process(adapter: Any, today: date) -> str:
    """竞价过程帧：只探「能取到帧」，不判窗口内外（探活多在盘中/盘后，非竞价时段）。

    非竞价时段两个源都会给出盘口但 `match_price` 为空（新浪现价 0、腾讯已定盘），
    帧数照常 > 0；真正「窗口内有没有数据」由 S3 采集链路按 `source_ts` 判。
    """
    frames = await adapter.fetch_auction_process(codes=list(AUCTION_PROBE_CODES))
    return f"竞价过程 {_count(frames)} 帧（样例 {'/'.join(AUCTION_PROBE_CODES)}）"


async def _probe_pool(adapter: Any, today: date) -> str:
    rows = await adapter.get_zt_pool(today)
    return f"{today} 涨停池 {_count(rows)} 只（15:05 前不是最终版）"


async def _probe_reason(adapter: Any, today: date) -> str:
    rows = await adapter.get_zt_reasons(today)
    return f"{today} 涨停原因 {_count(rows)} 条"


async def _probe_lhb(adapter: Any, today: date) -> str:
    rows = await adapter.get_dragon_tiger(today)
    return f"{today} 龙虎榜 {_count(rows)} 条"


async def _probe_sector_list(adapter: Any, today: date) -> str:
    rows = await adapter.get_sector_flow("industry")
    return f"行业板块资金流 {_count(rows)} 个"


async def _probe_sector_flow(adapter: Any, today: date) -> str:
    boards = await adapter.get_sector_flow("industry")
    code = _first_sector_code(boards)
    if code is None:
        return "板块清单为空，无法验证资金流历史接口"
    points = await adapter.get_sector_flow_history(code, days=5)
    return f"{code} 资金流历史 {_count(points)} 天"


async def _probe_sector_members(adapter: Any, today: date) -> str:
    boards = await adapter.get_sector_flow("industry")
    code = _first_sector_code(boards)
    if code is None:
        return "板块清单为空，无法验证成分股接口"
    rows = await adapter.get_sector_members(code)
    return f"{code} 成分股 {_count(rows)} 只"


async def _probe_stock_flow(adapter: Any, today: date) -> str:
    rows = await adapter.get_stock_flows(list(PROBE_CODES))
    return f"个股资金流 {_count(rows)} 只"


async def _probe_ranking(adapter: Any, today: date) -> str:
    rows = await adapter.get_ranking(count=5)
    return f"涨幅排行 {_count(rows)} 只"


async def _probe_security_master(adapter: Any, today: date) -> str:
    rows = await adapter.get_security_master()
    return f"证券主数据 {_count(rows)} 只"


async def _probe_stock_extras(adapter: Any, today: date) -> str:
    extras = await adapter.get_stock_extras("600519")
    return f"600519 资料 {'有' if extras is not None else '无'}"


async def _probe_news(adapter: Any, today: date) -> str:
    rows = await adapter.fetch_latest(limit=NEWS_PROBE_LIMIT)
    return f"资讯 {_count(rows)} 条"


async def _probe_overseas_kline(adapter: Any, today: date) -> str:
    bars = await adapter.get_overseas_kline("100.NDX", count=5)
    return f"纳指日线 {_count(bars)} 根（日线日期是美股当地交易日）"


async def _probe_margin(adapter: Any, today: date) -> str:
    rows = await adapter.get_margin_trades(days=5)
    return f"两融汇总 {_count(rows)} 条"


async def _probe_calendar(adapter: Any, today: date) -> str:
    calendar = await adapter.get_calendar()
    return f"交易日历 {'有' if calendar is not None else '无'}"


_PROBES: dict[DataCapability, Handler] = {
    DataCapability.QUOTE: _probe_quote,
    DataCapability.INDEX_QUOTE: _probe_index_quote,
    DataCapability.DEPTH: _probe_depth,
    DataCapability.KLINE_STOCK: _probe_kline_stock,
    DataCapability.KLINE_INDEX: _probe_kline_index,
    DataCapability.KLINE_INDEX_ALL: _probe_kline_index_all,
    DataCapability.DAILY_KLINE: _probe_daily_kline,
    DataCapability.DAILY_SNAPSHOT: _probe_daily_snapshot,
    DataCapability.MINUTE: _probe_minute,
    DataCapability.INDEX_MINUTE: _probe_index_minute,
    DataCapability.AUCTION: _probe_auction,
    DataCapability.AUCTION_PROCESS: _probe_auction_process,
    DataCapability.POOL_SNAPSHOT: _probe_pool,
    DataCapability.ZT_REASON: _probe_reason,
    DataCapability.LHB: _probe_lhb,
    DataCapability.SECTOR_LIST: _probe_sector_list,
    DataCapability.SECTOR_FLOW: _probe_sector_flow,
    DataCapability.SECTOR_MEMBERS: _probe_sector_members,
    DataCapability.STOCK_FLOW: _probe_stock_flow,
    DataCapability.RANKING: _probe_ranking,
    DataCapability.SECURITY_MASTER: _probe_security_master,
    DataCapability.STOCK_EXTRAS: _probe_stock_extras,
    DataCapability.NEWS: _probe_news,
    DataCapability.OVERSEAS_KLINE: _probe_overseas_kline,
    DataCapability.MARGIN: _probe_margin,
    DataCapability.CALENDAR: _probe_calendar,
}


def probe_supports(capability: DataCapability) -> bool:
    """该能力有没有探活实现（没有的跳过并记 `skipped`）。"""
    return capability in _PROBES


class MarketSourceProber:
    """按 `(源, 能力)` 探活；适配器由容器按需构建（`port_for`）。"""

    def __init__(self, port_for: PortFactory) -> None:
        self._port_for = port_for

    async def probe(
        self, source: str, capability: DataCapability, timeout_ms: int
    ) -> SourceProbeResult:
        started = time.monotonic()

        def _latency() -> int:
            return int((time.monotonic() - started) * 1000)

        handler = _PROBES.get(capability)
        if handler is None:  # 防御：目录声明了能力但没有探活实现
            return SourceProbeResult(
                ok=False, latency_ms=0, error=f"能力 {capability} 没有探活实现"
            )
        adapter = self._port_for(source, capability)
        if adapter is None:
            return SourceProbeResult(
                ok=False, latency_ms=0, error=f"源 {source} 未装配（未启用）"
            )
        try:
            sample = await asyncio.wait_for(
                handler(adapter, now_cn().date()), timeout=max(1.0, timeout_ms / 1000)
            )
        except TimeoutError:
            return SourceProbeResult(
                ok=False, latency_ms=_latency(), error=f"超时（>{timeout_ms} ms 未返回）"
            )
        except DomainError as exc:
            return SourceProbeResult(
                ok=False, latency_ms=_latency(), error=f"{exc.code}: {exc.message}"
            )
        except Exception as exc:  # noqa: BLE001 - 探活要把任何失败都变成可读结果
            return SourceProbeResult(
                ok=False, latency_ms=_latency(), error=f"{type(exc).__name__}: {exc}"
            )
        return SourceProbeResult(ok=True, latency_ms=_latency(), sample=sample)


__all__ = [
    "AUCTION_PROBE_CODES",
    "DAILY_KLINE_LOOKBACK_DAYS",
    "NEWS_PROBE_LIMIT",
    "PROBE_CODES",
    "MarketSourceProber",
    "probe_supports",
]
