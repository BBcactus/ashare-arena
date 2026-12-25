"""数据源注册表：源目录（`marketdata.domain.source_catalog`）的执行面。

目录是事实源，本模块只做三件事：
1. `module:Class` 字符串 → 适配器类（含插件覆盖）；
2. 按源名 + 能力解析类（同一源不同能力可能换类，见目录里的能力级 `adapter`）；
3. 能力声明里的方法集合 → 启动期校验（`validate_adapter`）。

外部开发者接自己的源，不需要改容器：
1. 写一个类实现需要的 Port（从 `app/marketdata/infrastructure/template.py` 复制）；
2. 在 `settings.marketdata_source_plugins` 里登记
   `mysource=my_pkg.my_module:MyAdapter`（`;` 分隔多个，或写成一个 JSON 对象）；
3. 把 `marketdata_source` / `marketdata_depth_source` / `marketdata_news_sources` /
   `marketdata_fallback_sources` 指向 `mysource`。
插件新增的源没有目录声明，注册表不替它校验能力（由插件自己保证）。

构造函数约定（会按参数名自动注入，不需要也**不应该**读全局 settings）：
- 第一个位置参数：`httpx.AsyncClient`（由容器的 transport 统一建好，生命周期由容器管）；
- 可选关键字参数：`raw_store` / `cache` / `timeout` / `stream_timeout` /
  `stream_raw_enabled`（3 秒行情流），名字对上就注入。

为什么用 `"module:Class"` 而不是 `importlib.metadata.entry_points`：
pip 包级插件是「第三方装包即用」的场景，本项目还没到那一步；字符串 + importlib
更容易调试——报错能直接指出是哪个源的哪个 spec 坏了。
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings
from app.marketdata.domain.source_catalog import (
    BUILTIN_SOURCES,
    SourceCapabilitySpec,
    capability_spec,
    source_spec,
    supports_capability,
)
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.data_capability import DataCapability

logger = logging.getLogger(__name__)

#: 主源必须能独立承担的读路径（容器把它们接到行情/快照/排行/个股详情上）。
#: 能力名代替了旧的手工方法清单：方法集合从目录声明读，缺方法在启动时报错。
PRIMARY_SURFACE: tuple[DataCapability, ...] = (
    DataCapability.QUOTE,
    DataCapability.KLINE_STOCK,
    DataCapability.KLINE_INDEX,
    DataCapability.RANKING,
    DataCapability.STOCK_EXTRAS,
    DataCapability.POOL_SNAPSHOT,
    DataCapability.LHB,
    DataCapability.SECTOR_LIST,
    DataCapability.SECTOR_FLOW,
    DataCapability.SECTOR_MEMBERS,
)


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
    merged = {spec.name: spec.adapter for spec in BUILTIN_SOURCES}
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


def _as_capability(capability: DataCapability | str | None) -> DataCapability | None:
    if capability is None:
        return None
    if isinstance(capability, DataCapability):
        return capability
    try:
        return DataCapability(capability)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in DataCapability)
        raise ValueError(f"未知数据能力 {capability!r}；可用能力：{allowed}") from exc


def adapter_spec(
    name: str,
    *,
    capability: DataCapability | str | None = None,
    plugins: str = "",
) -> str:
    """源名（+ 能力）→ spec。找不到时列出全部可用源，绝不静默回落到东财。"""
    merged = available_sources(plugins)
    spec = merged.get(name)
    if spec is None:
        raise ValueError(f"未知数据源 {name!r}，可用：{sorted(merged)}")
    if name in _parse_plugins(plugins):
        # 插件覆盖同名内置源时以插件为准：插件自己决定实现哪些能力。
        return spec
    cap = _as_capability(capability)
    if cap is None:
        return source_spec(name).adapter
    declared = capability_spec(name, cap)
    return declared.adapter or spec


def adapter_class(
    name: str,
    *,
    capability: DataCapability | str | None = None,
    plugins: str = "",
) -> type:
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


def capabilities_of(name: str) -> tuple[DataCapability, ...]:
    """该源声明的全部能力（目录外的插件源返回空）。"""
    if name not in {spec.name for spec in BUILTIN_SOURCES}:
        return ()
    return tuple(item.capability for item in source_spec(name).capabilities)


def methods_for(name: str, capability: DataCapability | str) -> tuple[str, ...]:
    """能力声明的方法集合；目录外的插件源无从得知，返回空。"""
    if name not in {spec.name for spec in BUILTIN_SOURCES}:
        return ()
    cap = _as_capability(capability)
    if cap is None:
        return ()
    return capability_spec(name, cap).methods


def sources_for(capability: DataCapability | str) -> list[str]:
    """该能力下的源名，按目录优先级排序（P2 路由器的默认顺序）。"""
    cap = _as_capability(capability)
    assert cap is not None
    ordered = [
        spec for spec in BUILTIN_SOURCES if supports_capability(spec.name, cap)
    ]
    ordered.sort(key=lambda spec: spec.priority)
    return [spec.name for spec in ordered]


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


def _check_capability(source: str, declared: SourceCapabilitySpec, adapter: object) -> None:
    missing = sorted(m for m in declared.methods if not supports(adapter, m))
    if missing:
        raise ValueError(
            f"数据源 {source!r} 的 {declared.capability.name}"
            f"（{declared.capability.value}）能力缺少方法：{', '.join(missing)}；"
            "请对照 app/marketdata/infrastructure/template.py 补齐，或改 settings 换源"
        )


def validate_adapter(
    source: str,
    adapter: object,
    *,
    capability: DataCapability | str | None = None,
    plugins: str = "",
) -> None:
    """启动期逐能力校验 adapter 上的方法是否齐全。

    - `capability=None`：只校验「默认 adapter 承担」的能力；能力级 `adapter` 覆盖
      （东财竞价 / 全市场日线快照 / 交易日历）由容器构造对应类后单独传入能力再校验；
    - 插件新增的未知源没有目录声明，跳过（插件自查）。
    """
    if source not in {spec.name for spec in BUILTIN_SOURCES}:
        return
    # 插件覆盖同名内置源时，仍然要求它实现目录声明的能力——换实现不是缩能力的理由。
    if capability is None:
        for declared in source_spec(source).capabilities:
            if declared.adapter is not None:
                continue
            _check_capability(source, declared, adapter)
        return
    cap = _as_capability(capability)
    assert cap is not None
    _check_capability(source, capability_spec(source, cap), adapter)


def primary_surface_methods() -> tuple[str, ...]:
    """主源必须实现的全部方法（由能力声明派生，去重保序）。"""
    methods: list[str] = []
    for capability in PRIMARY_SURFACE:
        for method in methods_for("eastmoney", capability):
            if method not in methods:
                methods.append(method)
    return tuple(methods)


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


def _build_generic(cls: type, ctx: SourceContext, *, name: str, spec: str) -> Any:
    params = inspect.signature(cls).parameters
    candidates: dict[str, Any] = {
        "raw_store": ctx.raw_store,
        "cache": ctx.cache,
        "timeout": ctx.settings.http_timeout,
        # 3 秒行情流：单请求超时由配置真正注入适配器（不是只在用例层 wait_for）
        "stream_timeout": ctx.settings.quote_stream_timeout_seconds,
        "stream_raw_enabled": ctx.settings.quote_stream_raw_enabled,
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


def _builder_for(spec: str):
    """东财主适配器要注入边缘钉 IP 等专属参数，其余走通用注入。"""
    return _build_eastmoney if spec == source_spec("eastmoney").adapter else None


def build(
    name: str,
    ctx: SourceContext,
    *,
    capability: DataCapability | str | None = None,
    plugins: str = "",
) -> Any:
    """按源名实例化适配器。参数错误（未知源 / 导入失败 / 构造失败）都抛 ValueError。"""
    spec = adapter_spec(name, capability=capability, plugins=plugins)
    cls = resolve(spec)
    builder = _builder_for(spec)
    obj = builder(cls, ctx) if builder is not None else _build_generic(cls, ctx, name=name, spec=spec)
    logger.debug("数据源 %s（%s）已装配：%s", name, capability or "默认", spec)
    return obj
