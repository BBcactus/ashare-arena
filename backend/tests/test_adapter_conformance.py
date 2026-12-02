"""适配器一致性测试：新源接入前跑这一组，把「口径/类型/异常」三类错挡在门外。

不需要联网：空实现用 `_EmptyAdapter`，网络失败用 `httpx.MockTransport` 直接抛。
外部开发者照 docs/data-source-adapter.md 的「怎么验证」跑本文件即可。
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil
from datetime import date, datetime
from typing import Self, get_args, get_origin

import httpx
import pytest

from app.core.config import Settings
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
from app.marketdata.domain.source_catalog import BUILTIN_SOURCES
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
from app.shared.kernel.data_capability import DataCapability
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
    specs = {source.adapter for source in BUILTIN_SOURCES}
    specs |= {
        declared.adapter
        for source in BUILTIN_SOURCES
        for declared in source.capabilities
        if declared.adapter is not None
    }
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


@pytest.mark.asyncio
async def test_depth_selection_goes_through_registry_capability() -> None:
    """五档选型与其它能力同一条注册表路径：按源名 + capability="depth" 构建。

    容器默认 `marketdata_depth_source=tencent`；这里离线验证该路径仍解析到腾讯，
    且实现满足 DepthPort（不联网）。
    """
    client = _failing_client()
    try:
        ctx = registry.SourceContext(
            client=client, settings=Settings(em_edge_enabled=False)
        )
        adapter = registry.build("tencent", ctx, capability=DataCapability.DEPTH)
        assert isinstance(adapter, TencentAdapter)
        assert isinstance(adapter, DepthPort)
        registry.validate_adapter("tencent", adapter, capability=DataCapability.DEPTH)
    finally:
        await client.aclose()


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


# ---- 批量行情（get_quotes）契约 ---------------------------------------------
# 背景：盘后 `LockedFirstQuote` 把库里的批量结果**原样透出**，一旦某个实现返回 list，
# 下游 `MarketDataMarketAdapter.quotes`（`raw.items()`）就抛 AttributeError，
# `GET /portfolio/account`、`GET /portfolio/position` 必 500。这里把契约钉死。

QUOTE_CODES = ["600000", "000001"]


def _quote_implementations() -> list[tuple[str, object]]:
    """扫 `app.marketdata.infrastructure` 下所有自己定义 `get_quotes` 的类。

    按模块扫描而不是手写清单：新增数据源时自动纳入，漏写就是漏测。
    """
    package = importlib.import_module("app.marketdata.infrastructure")
    found: list[tuple[str, object]] = []
    for info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        for name, obj in vars(module).items():
            if not inspect.isclass(obj) or obj.__module__ != module.__name__:
                continue
            if "get_quotes" not in obj.__dict__:
                continue
            found.append((f"{module.__name__}.{name}.get_quotes", obj.__dict__["get_quotes"]))
    return sorted(found, key=lambda item: item[0])


def test_get_quotes_declares_code_keyed_dict_return() -> None:
    """每个 `get_quotes` 实现都必须声明 `dict[str, Quote]`（键是股票代码）。"""
    impls = _quote_implementations()
    assert len(impls) >= 5, f"没扫到批量行情实现，扫描逻辑坏了：{[name for name, _ in impls]}"
    for label, func in impls:
        annotation = inspect.signature(func, eval_str=True).return_annotation
        assert get_origin(annotation) is dict, f"{label} 必须返回 dict[str, Quote]，实际 {annotation!r}"
        args = get_args(annotation)
        assert args and args[0] is str, f"{label} 的键必须是股票代码 str，实际 {args!r}"


@pytest.mark.asyncio
async def test_get_quotes_returns_dict_not_list() -> None:
    """可离线构造的内置源，空输入下必须返回 `{}` 而不是 `[]`。"""
    checked = 0
    for cls in _builtin_adapters():
        impl = cls.__dict__.get("get_quotes")
        if impl is None:
            continue
        client = _failing_client()
        try:
            try:
                adapter = cls(client)
            except TypeError:
                continue
            try:
                quotes = await impl(adapter, [])
            except DomainError:
                continue
            assert isinstance(quotes, dict), (
                f"{cls.__name__}.get_quotes 返回了 {type(quotes).__name__}，必须是 dict"
            )
            checked += 1
        finally:
            await client.aclose()
    assert checked, "没有任何内置源被验证到，用例形同虚设"


class _FakeResult:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list:
        return list(self._rows)


class _FakeQuoteSession:
    """只回答 `DbQuoteAdapter` 用到的两种查询：日线（execute）与名称（scalar）。"""

    def __init__(self, bars: list, name: str) -> None:
        self._bars = bars
        self._name = name

    async def execute(self, stmt) -> _FakeResult:
        # 第一次查（600000）给日线，之后（000001）返回空 —— 模拟「库里有这只没那只」
        rows, self._bars = self._bars, []
        return _FakeResult(rows)

    async def scalar(self, stmt) -> str:
        return self._name

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False


def _bar(trade_date: date, close: str):
    from decimal import Decimal
    from types import SimpleNamespace

    return SimpleNamespace(
        code="600000",
        trade_date=trade_date,
        open=Decimal("10.10"),
        high=Decimal("11.20"),
        low=Decimal("10.00"),
        close=Decimal(close),
        volume=1_000,
        amount=Decimal(11000000),
        ingested_at=now_utc(),
    )


@pytest.mark.asyncio
async def test_db_quote_adapter_keys_are_normalized_codes() -> None:
    """盘后读库的批量行情必须按代码建字典（账户页靠 `quotes.get(position.code)` 取值）。"""
    from app.marketdata.infrastructure.db_snapshot import DbQuoteAdapter
    from app.shared.kernel.time import now_cn

    today = now_cn().date()
    bars = [_bar(today, "11.00"), _bar(date(2026, 11, 20), "10.00")]
    session = _FakeQuoteSession(bars, "浦发银行")
    adapter = DbQuoteAdapter(lambda: session)

    # 000001 在库里没有日线 → 该只被丢弃，不能整批失败
    quotes = await adapter.get_quotes(["600000", "000001"])

    assert isinstance(quotes, dict)
    assert list(quotes) == ["600000"]
    assert quotes["600000"].code == "600000"
    assert quotes["600000"].price == bars[0].close
