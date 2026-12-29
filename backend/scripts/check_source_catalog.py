#!/usr/bin/env python
"""源目录门禁（P1 合一源注册表）。

校验「端点 → 能力 → 源 → adapter 方法」这条链没有断点：

1. 每个端点的 `source` 都在 `BUILTIN_SOURCES` 里；
2. 每个端点的 `capability` / `extra_capabilities` 都被该源声明（本地派生的端点除外）；
3. 每个声明的能力都有源可用（不得出现「有端点要、没源提供」的能力）；
4. 每份 `SourceCapabilitySpec.methods` 都能在对应 adapter 类上找到（import 校验）；
5. 管理端/路由层用到的 `SourceCapabilitySpec` 能力名必须是 `DataCapability` 成员。

用法（在 `backend/` 下）：

    python -m scripts.check_source_catalog
    python scripts/check_source_catalog.py

退出码：0 通过；1 有错误（逐条打到 stderr）。
"""
from __future__ import annotations

import sys

from app.marketdata.domain.source_catalog import BUILTIN_SOURCES, supports_capability
from app.marketdata.infrastructure import registry
from app.shared.kernel.data_capability import DataCapability
from app.system.domain.datasource import ENDPOINTS

# 本地派生端点：数据由本地库/计算得出，不直接问源，故不声明能力。
DERIVED_ENDPOINTS = {"pool_flow", "seat-stats"}


def collect_errors() -> list[str]:
    errors: list[str] = []
    catalog = {spec.name: spec for spec in BUILTIN_SOURCES}

    declared: dict[str, set[DataCapability]] = {}
    for spec in BUILTIN_SOURCES:
        seen: set[DataCapability] = set()
        for item in spec.capabilities:
            if not isinstance(item.capability, DataCapability):
                errors.append(f"{spec.name}: 非法能力值 {item.capability!r}")
                continue
            if item.capability in seen:
                errors.append(f"{spec.name}: 能力 {item.capability.value} 重复声明")
            seen.add(item.capability)
            if not item.methods:
                errors.append(f"{spec.name}/{item.capability.value}: methods 不能为空")
            adapter_ref = item.adapter or spec.adapter
            try:
                adapter_cls = registry.resolve(adapter_ref)
            except (ImportError, AttributeError, TypeError) as exc:
                errors.append(
                    f"{spec.name}/{item.capability.value}: adapter {adapter_ref!r} 不可用（{exc}）"
                )
                continue
            missing = [name for name in item.methods if not hasattr(adapter_cls, name)]
            if missing:
                errors.append(
                    f"{spec.name}/{item.capability.value}: adapter "
                    f"{adapter_cls.__name__} 缺少方法 {', '.join(missing)}"
                )
        declared[spec.name] = seen

    for capability in DataCapability:
        if not any(capability in caps for caps in declared.values()):
            errors.append(f"能力 {capability.value} 没有任何源声明")

    for endpoint in ENDPOINTS:
        if endpoint.source not in catalog:
            errors.append(f"端点 {endpoint.id}: 数据源 {endpoint.source!r} 未登记")
            continue
        wanted = [endpoint.capability, *endpoint.extra_capabilities]
        if endpoint.id in DERIVED_ENDPOINTS:
            if any(item is not None for item in wanted):
                errors.append(f"端点 {endpoint.id}: 本地派生端点不应声明能力")
            continue
        if endpoint.capability is None:
            errors.append(f"端点 {endpoint.id}: 缺少 capability")
            continue
        for wanted_cap in wanted:
            if wanted_cap is None:
                continue
            # composite 端点（如 quote_snapshot：QUOTE 走主源、DEPTH 走五档源）的附加
            # 能力按能力各自路由，不要求端点主源具备；只要全局有源提供即可。
            provided = any(capability in caps for caps in declared.values())
            if not supports_capability(endpoint.source, capability) and (
                capability is endpoint.capability or not provided
            ):
                errors.append(
                    f"端点 {endpoint.id}: 源 {endpoint.source!r} 未声明能力 {capability.value}"
                )
    return errors


def main() -> int:
    errors = collect_errors()
    if errors:
        for item in errors:
            print(f"ERROR {item}", file=sys.stderr)
        print(f"source catalog: {len(errors)} error(s)", file=sys.stderr)
        return 1
    print(
        f"source catalog ok: {len(BUILTIN_SOURCES)} sources, "
        f"{len(ENDPOINTS)} endpoints, {len(list(DataCapability))} capabilities"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
