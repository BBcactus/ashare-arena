"""数据接口探活（`docs/admin-console.md` §3.5「手动操作·探活」）。

只做**连通 + 返回格式**校验：每端点打一次上游真实请求，返回延迟与样例。
**不写库、不推进游标、不改任何状态**——探活失败也要能安全重试。

边界取舍：
- 不 import `app.marketdata.infrastructure.container`：system 域的 infrastructure 只依赖
  `shared` + 自己的 domain，跨上下文的具体适配器由 `main.py` 在启动时注入（鸭子类型 + Protocol）；
- 用「同一适配器的一次轻量请求」代表端点，而不是重放整个采集用例：探活是运维按钮，
  不该跑出 20 秒的全市场翻页；`auction` 按源能力分派——`fetch_auction` 接受 `codes`
  就只打 2 只样例，不接受（东财 clist 是全市场快照）才整市场拉，见 `_probe_auction`；
  **注意**：生产里 `market.auction_source` 是 `SwitchablePort`，它的代理函数签名是
  `(*args, **kwargs)`，签名分派看不到 `codes`，所以后台手动探活线上仍走整市场（单次、
  非定时，可接受）；定时源健康探活已在 `marketdata/infrastructure/probe.py` 按源窄探生效，
  两处判断逻辑保持同构，等 `SwitchablePort` 能透出活动委托签名后再自动收窄；
- 超时取端点当前生效的 `timeout_ms`（后台可调），比它更松的 httpx 客户端超时不会被等到；
- 空结果不算错误：非交易日/盘中早于公布时点时上游本来就没有数据，如实打印「0 条」。
"""
from __future__ import annotations

import asyncio
import inspect
import time
from datetime import date
from typing import Any, Protocol

from app.shared.kernel.errors import DataUnavailable, DomainError
from app.shared.kernel.time import now_cn
from app.system.domain.datasource import EndpointSpec, ProbeOutcome

PROBE_CODES = ("600519", "000001", "300750")
#: 竞价探活只验证「源通 + 能返回竞价数据」，不拉全市场。
#: 与 `marketdata/infrastructure/probe.py` 同名常量同构——system 域 infrastructure
#: 不 import marketdata 的实现（见模块 docstring），所以这里单独写一份。
AUCTION_PROBE_CODES = ("600519", "300750")
NEWS_PROBE_LIMIT = 5


class MarketProbeTarget(Protocol):
    """`MarketDataContainer` 里探活用得到的部分（属性名即事实，不 import 实现）。"""

    eastmoney: Any
    depth_port: Any
    ths: Any
    sina: Any
    sina_kline: Any
    wscn_news: Any
    auction_source: Any
    #: 竞价**过程**能力级适配器（新浪）：探活只用它做按代码窄探，不走整帧。
    sina_auction_process: Any
    news_sources: list[Any]


def _count(rows: Any) -> int:
    if rows is None:
        return 0
    try:
        return len(rows)
    except TypeError:
        return 1


class MarketDatasourceProber:
    def __init__(self, market: MarketProbeTarget) -> None:
        self._market = market

    async def probe(self, spec: EndpointSpec, *, timeout_ms: int) -> ProbeOutcome:
        started = time.monotonic()

        def _latency() -> float:
            return (time.monotonic() - started) * 1000

        try:
            sample = await asyncio.wait_for(
                self._call(spec), timeout=max(1.0, timeout_ms / 1000)
            )
        except TimeoutError:
            return ProbeOutcome(
                ok=False,
                latency_ms=_latency(),
                error=f"超时（>{timeout_ms} ms 未返回）",
            )
        except DomainError as exc:
            return ProbeOutcome(
                ok=False, latency_ms=_latency(), error=f"{exc.code}: {exc.message}"
            )
        except Exception as exc:  # noqa: BLE001 - 探活要把任何失败都变成可读结果
            return ProbeOutcome(
                ok=False,
                latency_ms=_latency(),
                error=f"{type(exc).__name__}: {exc}",
            )
        return ProbeOutcome(ok=True, latency_ms=_latency(), sample=sample)

    async def _call(self, spec: EndpointSpec) -> str:
        market = self._market
        today: date = now_cn().date()
        handler = getattr(self, f"_probe_{spec.probe}", None)
        if handler is None:  # 防御：注册表写了未实现的探活键
            raise RuntimeError(f"端点 {spec.id} 没有探活实现（{spec.probe}）")
        return await handler(market, today)

    # -- 各端点探活 -------------------------------------------------------

    async def _probe_auction(self, market: MarketProbeTarget, today: date) -> str:
        # 新浪能按代码窄探；东财 clist 是全市场快照，没有 codes 参数，只能整市场拉。
        # 生产里 auction_source 是 SwitchablePort（代理签名 (*args, **kwargs)），这里会
        # 判成「不接受 codes」→ 整市场；这是当前装配下的正确行为，不是漏判。
        fetch = market.auction_source.fetch_auction
        if _accepts_codes(fetch):
            rows = await fetch(codes=list(AUCTION_PROBE_CODES))
            codes = "/".join(AUCTION_PROBE_CODES)
            return f"竞价快照 {_count(rows)} 条（样例 {codes}）"
        rows = await fetch()
        return f"竞价快照 {_count(rows)} 条（源站整市场一次拉取）"

    async def _probe_auction_process(
        self, market: MarketProbeTarget, today: date
    ) -> str:
        # 竞价过程一帧 = 全市场 ≈45 个请求（20 秒级），探活只验证「源通 + 能解析」，
        # 不能为了运维点一下按钮跑整帧。能力级适配器（新浪）接受 codes，就窄探 2 只；
        # 插件换了源、拿不到能力级实例时如实说明跳过原因，不假装连通。
        fetch = getattr(
            getattr(market, "sina_auction_process", None),
            "fetch_auction_process",
            None,
        )
        if fetch is None or not _accepts_codes(fetch):
            return "竞价过程源不支持按代码窄探（整帧约 45 个请求，探活跳过）"
        codes = "/".join(AUCTION_PROBE_CODES)
        rows = await fetch(codes=list(AUCTION_PROBE_CODES))
        return f"竞价过程帧 {_count(rows)} 条（样例 {codes}）"

    async def _probe_quotes(self, market: MarketProbeTarget, today: date) -> str:
        quotes = await market.eastmoney.get_quotes(list(PROBE_CODES))
        first = next(iter(quotes.values()), None) if isinstance(quotes, dict) else None
        price = getattr(first, "price", None) or getattr(first, "last", None)
        return f"东财行情 {_count(quotes)} 只（样例 600519 价 {price}）"

    async def _probe_depth(self, market: MarketProbeTarget, today: date) -> str:
        depth = await market.depth_port.get_depth("600519")
        bids = getattr(depth, "bids", None) or []
        asks = getattr(depth, "asks", None) or []
        return f"五档 600519：买 {_count(bids)} 档 / 卖 {_count(asks)} 档"

    async def _probe_pool(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_zt_pool(today)
        return f"{today} 涨停池 {_count(rows)} 只（15:05 前不是最终版）"

    async def _probe_reasons(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.ths.get_zt_reasons(today)
        return f"{today} 涨停原因 {_count(rows)} 条"

    async def _probe_minute(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_minute_bars("600519", count=5)
        return f"600519 5 分钟线 {_count(rows)} 根"

    async def _probe_flows(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_stock_flows(list(PROBE_CODES))
        return f"个股资金流 {_count(rows)} 只"

    async def _probe_themes(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_stock_themes(list(PROBE_CODES))
        return f"题材标签 {_count(rows)} 只"

    async def _probe_sector_list(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_sector_flow("industry")
        return f"行业板块资金流 {_count(rows)} 个"

    async def _probe_sector_flow_history(
        self, market: MarketProbeTarget, today: date
    ) -> str:
        boards = await market.eastmoney.get_sector_flow("industry")
        code = _first_sector_code(boards)
        if code is None:
            return "板块清单为空，无法验证资金流历史接口"
        points = await market.eastmoney.get_sector_flow_history(code, days=5)
        return f"{code} 资金流历史 {_count(points)} 天"

    async def _probe_members(self, market: MarketProbeTarget, today: date) -> str:
        boards = await market.eastmoney.get_sector_flow("industry")
        code = _first_sector_code(boards)
        if code is None:
            return "板块清单为空，无法验证成分股接口"
        rows = await market.eastmoney.get_sector_members(code)
        return f"{code} 成分股 {_count(rows)} 只"

    async def _probe_index_kline(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_index_kline("sh", count=5)
        return f"上证指数日线 {_count(rows)} 根"

    async def _probe_kline(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_kline_daily("600519", count=5)
        return f"600519 日线 {_count(rows)} 根"

    async def _probe_sina_kline(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.sina_kline.get_index_kline("sh", count=5)
        return f"新浪上证指数日线 {_count(rows)} 根（兜底源）"

    async def _probe_sina_sector(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.sina.get_sector_flow("industry")
        return f"新浪行业板块 {_count(rows)} 个（无主力净流入）"

    async def _probe_wscn(self, market: MarketProbeTarget, today: date) -> str:
        source = market.wscn_news
        if source is None:
            return "未配置 wscn 资讯源（MARKETDATA_NEWS_SOURCES 不含 wscn）"
        rows = await source.fetch_latest(limit=NEWS_PROBE_LIMIT)
        return f"华尔街见闻资讯 {_count(rows)} 条"

    async def _probe_lhb(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_dragon_tiger(today)
        return f"{today} 龙虎榜 {_count(rows)} 条（盘后陆续发布，通常 19:20 后才稳定）"

    async def _probe_overseas(self, market: MarketProbeTarget, today: date) -> str:
        bars = await market.eastmoney.get_overseas_kline("100.NDX", count=5)
        return f"纳指日线 {_count(bars)} 根（日线日期是美股当地交易日）"

    async def _probe_share_capital(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_security_master()
        return f"全市场证券主数据 {_count(rows)} 只（含上市日/流通股本）"

    async def _probe_security_status(self, market: MarketProbeTarget, today: date) -> str:
        snapshot = await market.eastmoney.get_security_status()
        suffix = "完整" if snapshot.complete else "不完整（只置 true、不清 false）"
        return f"风险警示板 ST {_count(snapshot.rows)} 只（列表{suffix}）"

    async def _probe_margin(self, market: MarketProbeTarget, today: date) -> str:
        rows = await market.eastmoney.get_margin_trades(days=5)
        if not rows:
            raise DataUnavailable("东财两融汇总未返回任何行")
        latest = max(rows, key=lambda item: item.trade_date)
        return (
            f"两融最新 {latest.trade_date}：融资余额 {latest.margin_finance}"
            "（单位元，T+1 发布）"
        )

    async def _probe_snapshot(self, market: MarketProbeTarget, today: date) -> str:
        """行情快照 = tick（主源）+ 五档（`marketdata_depth_source`），两边都要通。"""
        quotes = await market.eastmoney.get_quotes(list(PROBE_CODES))
        depth = await market.depth_port.get_depth("600519")
        bids = getattr(depth, "bids", None) or []
        return f"东财 tick {_count(quotes)} 只 + 五档 600519 买 {_count(bids)} 档"

    async def _probe_news(self, market: MarketProbeTarget, today: date) -> str:
        """三源并发探活：任一源可用即连通（单源失败隔离是既有契约）。"""
        results = await asyncio.gather(
            *(
                source.fetch_latest(limit=NEWS_PROBE_LIMIT)
                for source in market.news_sources
            ),
            return_exceptions=True,
        )
        parts: list[str] = []
        ok = 0
        for source, result in zip(market.news_sources, results, strict=False):
            name = getattr(source, "source_name", type(source).__name__)
            if isinstance(result, BaseException):
                parts.append(f"{name} 失败（{type(result).__name__}）")
                continue
            ok += 1
            parts.append(f"{name} {_count(result)} 条")
        if not ok:
            raise RuntimeError("三个资讯源全部失败：" + "；".join(parts))
        return " / ".join(parts)


def _accepts_codes(fetch: Any) -> bool:
    """`fetch_auction` 是否接受 `codes` 参数（源之间能窄探的粒度不同）。"""
    try:
        return "codes" in inspect.signature(fetch).parameters
    except (TypeError, ValueError):
        return False


def _first_sector_code(boards: Any) -> str | None:
    for row in boards or []:
        code = getattr(row, "sector_code", None)
        if code:
            return str(code)
    return None
