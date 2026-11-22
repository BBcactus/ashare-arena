"""适配器一致性测试：新源接入前跑这一组，把「口径/类型/异常」三类错挡在门外。

不需要联网：空实现用 `_EmptyAdapter`，网络失败用 `httpx.MockTransport` 直接抛。
外部开发者照 docs/data-source-adapter.md 的「怎么验证」跑本文件即可。
"""
from __future__ import annotations

import inspect
from datetime import date, datetime

import httpx
import pytest

from app.marketdata.domain.ports import (
    AuctionSourcePort,
    DepthBatchPort,
    DepthPort,
    KlinePort,
    MarketSnapshotPort,
    NewsPort,
    NewsSourcePort,
    QuotePort,
    RankingPort,
    StockProfilePort,
    TradingCalendarPort,
    ZtReasonPort,
)
from app.marketdata.infrastructure import registry
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.marketdata.infrastructure.news_source import (
    ClsNewsAdapter,
    ThsNewsAdapter,
    WscnNewsAdapter,
)
from app.marketdata.infrastructure.sina import SinaKlineAdapter, SinaSectorAdapter
from app.marketdata.infrastructure.template import PROTOCOLS, TemplateAdapter
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.marketdata.infrastructure.ths import ThsZtReasonAdapter
from app.shared.kernel.errors import DataUnavailable, DomainError
from app.shared.kernel.time import now_utc

TRADE_DATE = date(2026, 11, 20)

PORT_COLLECTIONS: tuple[type, ...] = (
    QuotePort,
    ZtReasonPort,
    StockProfilePort,
    RankingPort,
    DepthPort,
    DepthBatchPort,
    KlinePort,
    MarketSnapshotPort,
    NewsPort,
    NewsSourcePort,
    AuctionSourcePort,
    TradingCalendarPort,
)


def _port_methods(proto: type) -> list[str]:
    return sorted(
        name
        for name, value in vars(proto).items()
        if not name.startswith("_") and inspect.isfunction(value)
    )


def _builtin_adapters() -> list[type]:
    specs = set(registry.SOURCE_FACTORIES.values()) | set(registry.CAPABILITY_FACTORIES.values())
    return sorted({registry.resolve(spec) for spec in specs}, key=lambda cls: cls.__name__)


class _EmptyAdapter(TemplateAdapter):
    """只覆写「空结果」方法：用来验证 [] / {} 的约定。"""

    async def get_quotes(self, codes: list[str]) -> dict:
        return {}

    async def get_depths(self, codes: list[str]) -> dict:
        return {}

    async def get_zt_reasons(self, trade_date: date) -> list:
        return []

    async def get_zt_pool(self, trade_date: date | None = None) -> list:
        return []

    async def get_zb_pool(self, trade_date: date | None = None) -> list:
        return []

    async def get_dt_pool(self, trade_date: date | None = None) -> list:
        return []

    async def get_sprint_pool(self) -> list:
        return []

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list:
        return []

    async def get_lhb_detail(self, trade_date: date | None = None) -> list:
        return []

    async def get_sector_flow(self, kind: str = "industry") -> list:
        return []

    async def get_sector_members(self, sector_code: str) -> list:
        return []

    async def get_sector_flow_history(self, sector_code: str, days: int = 90) -> list:
        return []

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list:
        return []

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list:
        return []

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list:
        return []

    async def get_news(self, topic: str | None, since: datetime) -> list:
        return []

    async def fetch_latest(self, *, limit: int = 50) -> list:
        return []

    async def fetch_auction(self) -> list:
        return []

    async def list_sector_codes(self, kind: str | None = None) -> list:
        return []

    async def list_sector_flow_latest(self) -> dict:
        return {}


def test_builtin_adapters_keep_port_signatures() -> None:
    """实现类不能悄悄改 Port 的必填参数名（上层按关键字调用会炸）。"""
    for cls in _builtin_adapters():
        for proto in PROTOCOLS:
            for method in _port_methods(proto):
                impl = getattr(cls, method, None)
                if impl is None:
                    continue
                base_params = inspect.signature(getattr(proto, method)).parameters
                impl_params = inspect.signature(impl).parameters
                for name, param in base_params.items():
                    if name == "self":
                        continue
                    if param.default is inspect.Parameter.empty:
                        assert name in impl_params, (
                            f"{cls.__name__}.{method} 缺 Port 必填参数 {name!r}"
                        )


def test_builtin_adapter_port_methods_are_async() -> None:
    for cls in _builtin_adapters():
        for proto in PORT_COLLECTIONS:
            for method in _port_methods(proto):
                impl = getattr(cls, method, None)
                if impl is None:
                    continue
                assert inspect.iscoroutinefunction(impl), (
                    f"{cls.__name__}.{method} 必须是 async def（上层 await 调用）"
                )


@pytest.mark.asyncio
async def test_empty_results_are_empty_collections_not_none() -> None:
    adapter = _EmptyAdapter()
    since = now_utc()
    results = [
        await adapter.get_quotes([]),
        await adapter.get_depths([]),
        await adapter.get_zt_reasons(TRADE_DATE),
        await adapter.get_zt_pool(TRADE_DATE),
        await adapter.get_sprint_pool(),
        await adapter.get_dragon_tiger(TRADE_DATE),
        await adapter.get_sector_flow(),
        await adapter.get_sector_members("BK0475"),
        await adapter.get_sector_flow_history("BK0475"),
        await adapter.get_kline_daily("600000"),
        await adapter.get_index_kline("sh"),
        await adapter.get_index_kline_all("sh"),
        await adapter.get_news(None, since),
        await adapter.fetch_latest(),
        await adapter.fetch_auction(),
        await adapter.list_sector_codes(),
    ]
    for value in results:
        assert value is not None
        assert isinstance(value, (list, dict))
    assert results[0] == {} and results[1] == {}
    assert results[2] == []


def _failing_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=0.1)


FAILURE_CASES = [
    ("tencent-quote", lambda c: TencentAdapter(c, timeout=0.1), "get_quote", ("600000",)),
    (
        "tencent-depth",
        lambda c: TencentAdapter(c, timeout=0.1),
        "get_depths",
        (["600000"],),
    ),
    (
        "sina-sector",
        lambda c: SinaSectorAdapter(c, timeout=0.1),
        "get_sector_flow",
        ("industry",),
    ),
    (
        "sina-kline",
        lambda c: SinaKlineAdapter(c, timeout=0.1),
        "get_index_kline",
        ("sh",),
    ),
    (
        "cls-news",
        lambda c: ClsNewsAdapter(c, timeout=0.1, retries=1),
        "fetch_latest",
        (),
    ),
    (
        "wscn-news",
        lambda c: WscnNewsAdapter(c, timeout=0.1, retries=1),
        "fetch_latest",
        (),
    ),
    (
        "ths-news",
        lambda c: ThsNewsAdapter(c, timeout=0.1, retries=1),
        "fetch_latest",
        (),
    ),
    (
        "ths-reason",
        lambda c: ThsZtReasonAdapter(c, timeout=0.1, retries=1),
        "get_zt_reasons",
        (TRADE_DATE,),
    ),
    (
        "eastmoney-quote",
        lambda c: EastmoneyAdapter(
            c, install_edge=False, timeout=0.1, retries=1
        ),
        "get_quote",
        ("600000",),
    ),
    (
        "eastmoney-kline",
        lambda c: EastmoneyAdapter(
            c, install_edge=False, timeout=0.1, retries=1
        ),
        "get_kline_daily",
        ("600000",),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "factory", "method", "args"), FAILURE_CASES, ids=[case[0] for case in FAILURE_CASES]
)
async def test_http_failures_surface_as_domain_errors(label, factory, method, args) -> None:
    """网络错误必须在适配器内收敛成领域异常，不能把 httpx 异常漏给用例层。"""
    client = _failing_client()
    try:
        adapter = factory(client)
        with pytest.raises(DomainError) as excinfo:
            await getattr(adapter, method)(*args)
        assert isinstance(excinfo.value, DataUnavailable)
    finally:
        await client.aclose()
