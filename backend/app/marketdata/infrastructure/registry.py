"""数据源注册表：把「源名」映射到适配器类（`module:Class`）。

外部开发者接自己的源，不需要改容器：
1. 写一个类实现需要的 Port（从 `app/marketdata/infrastructure/template.py` 复制）；
2. 在 `settings.marketdata_source_plugins` 里登记
   `mysource=my_pkg.my_module:MyAdapter`（`;` 分隔多个，或写成一个 JSON 对象）；
3. 把 `marketdata_source` / `marketdata_depth_source` / `marketdata_news_sources` /
   `marketdata_fallback_sources` 指向 `mysource`。

构造函数约定（会按参数名自动注入，不需要也**不应该**读全局 settings）：
- 第一个位置参数：`httpx.AsyncClient`（由容器的 transport 统一建好，生命周期由容器管）；
- 可选关键字参数：`raw_store` / `cache` / `timeout`，名字对上就注入。

一个源可能提供多个适配器（同名文件里两个类），用 `CAPABILITY_FACTORIES` 按用途区分：
- `news`：资讯源（要实现 `NewsSourcePort.fetch_latest`）；
- `kline`：K 线源（要实现 `KlinePort`）；
- `depth`：五档盘口源（要实现 `DepthPort.get_depth`）；
- 不传 capability 时用 `SOURCE_FACTORIES` 里的默认类。

为什么用 `"module:Class"` 而不是 `importlib.metadata.entry_points`：
pip 包级插件是「第三方装包即用」的场景，本项目还没到那一步；字符串 + importlib
更容易调试——报错能直接指出是哪个源的哪个 spec 坏了。
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore

logger = logging.getLogger(__name__)

# 内置源。改这里等于改「开箱可用」的源清单；ENDPOINTS（system 域）的 source
# 取值必须都能在这里找到（tests/test_datasource_registry.py 守着这条）。
SOURCE_FACTORIES: dict[str, str] = {
    "eastmoney": "app.marketdata.infrastructure.eastmoney:EastmoneyAdapter",
    "tencent": "app.marketdata.infrastructure.tencent:TencentAdapter",
    "sina": "app.marketdata.infrastructure.sina:SinaSectorAdapter",
    "ths": "app.marketdata.infrastructure.ths:ThsZtReasonAdapter",
    "cls": "app.marketdata.infrastructure.news_source:ClsNewsAdapter",
    "wscn": "app.marketdata.infrastructure.news_source:WscnNewsAdapter",
}

# 同名源按用途换类：同花顺的「资讯」与「涨停原因」是两个适配器，新浪的
# 「板块」与「指数 K 线」也是。只有内置类会被这里覆盖；插件覆盖了同名源时，
# 以插件为准（由插件自己决定要不要实现两种能力）。
CAPABILITY_FACTORIES: dict[tuple[str, str], str] = {
    ("ths", "news"): "app.marketdata.infrastructure.news_source:ThsNewsAdapter",
    ("sina", "kline"): "app.marketdata.infrastructure.sina:SinaKlineAdapter",
    # 五档与主源默认类相同，这里显式登记是为了让 `capability="depth"` 可被
    # 外部源按名字构建，也让 `marketdata_depth_source` 的选型走统一入口。
    ("tencent", "depth"): "app.marketdata.infrastructure.tencent:TencentAdapter",
}

# 主源必须能独立承担的读路径（容器会把它们接到行情/快照/排行/个股详情上）。
# 方法缺失在启动时就报错；方法存在但抛 NotImplementedError 属于「该能力未实现」，
# 由对应端点返回 gap（见 template.py 各方法 docstring）。
PRIMARY_METHODS: tuple[str, ...] = (
    "get_quote",
    "get_quotes",
    "get_kline_daily",
    "get_index_kline",
    "get_ranking_page",
    "get_ranking",
    "get_stock_extras",
    "get_zt_pool",
    "get_zb_pool",
    "get_dt_pool",
    "get_sprint_pool",
    "get_dragon_tiger",
    "get_lhb_detail",
    "get_sector_flow",
    "get_sector_members",
    "get_sector_flow_history",
)
QUOTE_METHODS: tuple[str, ...] = ("get_quote", "get_quotes")
KLINE_METHODS: tuple[str, ...] = ("get_index_kline",)
NEWS_METHODS: tuple[str, ...] = ("fetch_latest",)
DEPTH_METHODS: tuple[str, ...] = ("get_depth",)


@dataclass(frozen=True, slots=True)
class SourceContext:
    """构造适配器时要注入的进程级依赖。"""

    client: httpx.AsyncClient
    settings: Settings
    raw_store: RawStore | None = None
    cache: TTLCache | None = None


def _parse_plugins(raw: str) -> dict[str, str]:
    """解析 `settings.marketdata_source_plugins`：`a=mod:Cls;b=mod:Cls` 或 JSON。"""
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"marketdata_source_plugins 不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("marketdata_source_plugins 的 JSON 必须是 {源名: module:Class}")
        return {str(k).strip(): str(v).strip() for k, v in payload.items()}
    plugins: dict[str, str] = {}
    for chunk in text.split(";"):
        entry = chunk.strip()
        if not entry:
            continue
        name, sep, spec = entry.partition("=")
        if not sep or not name.strip() or not spec.strip():
            raise ValueError(
                f"marketdata_source_plugins 条目应为 name=module:Class，收到 {entry!r}"
            )
        plugins[name.strip()] = spec.strip()
    return plugins


def available_sources(plugins: str = "") -> dict[str, str]:
    """内置源 + 插件登记后的全部源（插件可覆盖同名内置源）。"""
    merged = dict(SOURCE_FACTORIES)
    merged.update(_parse_plugins(plugins))
    return merged


def resolve(spec: str) -> type:
    """`"module:Class"` → 类。导入/取属性失败时把源 spec 原样带回。"""
    module_name, sep, class_name = spec.partition(":")
    if not sep or not module_name.strip() or not class_name.strip():
        raise ValueError(f"数据源 spec 应为 'module:Class'，收到 {spec!r}")
    try:
        module = importlib.import_module(module_name.strip())
    except ImportError as exc:
        raise ValueError(f"无法导入数据源模块 {module_name!r}（spec={spec!r}）：{exc}") from exc
    obj = getattr(module, class_name.strip(), None)
    if obj is None:
        raise ValueError(f"模块 {module_name!r} 里没有 {class_name!r}（spec={spec!r}）")
    if not isinstance(obj, type):
        raise TypeError(f"数据源 spec {spec!r} 指向的不是类")
    return obj


def adapter_spec(name: str, *, capability: str | None = None, plugins: str = "") -> str:
    """源名 → spec。找不到时列出全部可用源，绝不静默回落到东财。"""
    merged = available_sources(plugins)
    spec = merged.get(name)
    if spec is None:
        raise ValueError(f"未知数据源 {name!r}，可用：{sorted(merged)}")
    overridden = name in _parse_plugins(plugins)
    if capability and not overridden:
        spec = CAPABILITY_FACTORIES.get((name, capability), spec)
    return spec


def adapter_class(name: str, *, capability: str | None = None, plugins: str = "") -> type:
    return resolve(adapter_spec(name, capability=capability, plugins=plugins))


def default_headers(cls: type) -> dict[str, str]:
    """适配器在类上声明的 client 级默认头（可选）。

    内置源里只有东财声明了（`_EM_HEADERS`）；别的源不声明就是空 client 头，
    不会继承东财的 Referer。
    """
    headers = getattr(cls, "DEFAULT_HEADERS", None)
    return dict(headers) if isinstance(headers, dict) else {}


def supports(obj: Any, method: str) -> bool:
    return callable(getattr(obj, method, None))


def require_methods(
    obj: Any,
    methods: tuple[str, ...],
    *,
    name: str,
    capability: str | None = None,
) -> None:
    missing = sorted(m for m in methods if not supports(obj, m))
    if not missing:
        return
    role = f"（{capability}）" if capability else ""
    raise ValueError(
        f"数据源 {name!r}{role}未实现：{', '.join(missing)}；"
        "请对照 app/marketdata/infrastructure/template.py 补齐，或改 settings 换源"
    )


def _build_eastmoney(cls: type, ctx: SourceContext) -> Any:
    """东财专属装配：边缘钉 IP 的全局开关也在这里，别的源实例化时不会碰它。"""
    s = ctx.settings
    return cls(
        ctx.client,
        base_url=s.eastmoney_base,
        his_base_url=s.eastmoney_his_base,
        ex_base_url=s.eastmoney_ex_base,
        raw_store=ctx.raw_store,
        cache=ctx.cache,
        quote_ttl=s.quote_ttl,
        kline_ttl=s.kline_ttl,
        snapshot_ttl=s.snapshot_ttl,
        timeout=s.http_timeout,
        install_edge=s.em_edge_enabled,
        edge_pins=s.em_edge_pins,
        edge_probe_ttl=s.em_edge_probe_ttl,
    )


_SPEC_BUILDERS: dict[str, Callable[[type, SourceContext], Any]] = {
    SOURCE_FACTORIES["eastmoney"]: _build_eastmoney,
}


def _build_generic(cls: type, ctx: SourceContext, *, name: str, spec: str) -> Any:
    params = inspect.signature(cls).parameters
    candidates: dict[str, Any] = {
        "raw_store": ctx.raw_store,
        "cache": ctx.cache,
        "timeout": ctx.settings.http_timeout,
    }
    kwargs = {
        key: value
        for key, value in candidates.items()
        if key in params
        and params[key].kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    try:
        return cls(ctx.client, **kwargs)
    except TypeError as exc:
        raise ValueError(
            f"数据源 {name!r}（{spec}）构造失败：{exc}；构造函数约定：第一个位置参数是 "
            "httpx.AsyncClient，可选参数命名为 raw_store / cache / timeout"
        ) from exc


def build(
    name: str,
    ctx: SourceContext,
    *,
    capability: str | None = None,
    plugins: str = "",
) -> Any:
    """按源名实例化适配器。参数错误（未知源 / 导入失败 / 构造失败）都抛 ValueError。"""
    spec = adapter_spec(name, capability=capability, plugins=plugins)
    cls = resolve(spec)
    builder = _SPEC_BUILDERS.get(spec)
    obj = builder(cls, ctx) if builder is not None else _build_generic(cls, ctx, name=name, spec=spec)
    logger.debug("数据源 %s（%s）已装配：%s", name, capability or "默认", spec)
    return obj
