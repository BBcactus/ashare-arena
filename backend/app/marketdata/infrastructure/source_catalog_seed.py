"""源目录物化的启动种子（P1 合一源注册表）。

`app/marketdata/domain/source_catalog.py` 是事实源；本函数把目录同步进
`market_source` / `market_source_capability`，让管理端能改运行期开关与优先级。

三条规则（设计稿 §4.4）：
1. 目录有、DB 无 → INSERT（priority 用目录默认）；
2. DB 有、目录无 → `enabled=false` 并在 `notes` 追加「catalog 已移除」，**不删行**；
3. 两边都有 → 只刷 `label`（能力行只补缺），`enabled` / `priority` / `limitations`
   等管理员值一律保留。

幂等：第二次跑 0 插入、0 更新（`test_source_catalog_seed.py` 守着）。表还没迁移时
调用方（`main.py`）只记日志，不拖垮启动。
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.source_catalog import BUILTIN_SOURCES, effective_priority
from app.marketdata.infrastructure.models import MarketSource, MarketSourceCapability

logger = logging.getLogger(__name__)

REMOVED_NOTE = "catalog 已移除"


async def seed_source_catalog(session: AsyncSession) -> dict[str, int]:
    """把代码目录物化到 DB；返回本次写入计数（sources_*/capabilities_*/disabled）。"""
    stats = {
        "sources_inserted": 0,
        "sources_updated": 0,
        "sources_disabled": 0,
        "capabilities_inserted": 0,
    }
    catalog = {spec.name: spec for spec in BUILTIN_SOURCES}
    existing = {
        row.name: row for row in (await session.execute(select(MarketSource))).scalars()
    }
    existing_caps = {
        (row.source, row.capability)
        for row in (await session.execute(select(MarketSourceCapability))).scalars()
    }

    for name, spec in catalog.items():
        row = existing.get(name)
        if row is None:
            session.add(
                MarketSource(
                    name=spec.name,
                    label=spec.label,
                    enabled=True,
                    priority=spec.priority,
                )
            )
            stats["sources_inserted"] += 1
        else:
            if row.label != spec.label:
                row.label = spec.label
                stats["sources_updated"] += 1
            # 目录重新加回已移除的源时，只恢复标签；enabled 仍由管理员决定。
        for declared in spec.capabilities:
            key = (spec.name, declared.capability.value)
            if key in existing_caps:
                continue
            session.add(
                MarketSourceCapability(
                    source=spec.name,
                    capability=declared.capability.value,
                    enabled=True,
                    # 能力级优先序覆盖源级（如竞价过程：新浪 10 排在腾讯 20 前）。
                    priority=effective_priority(spec.name, declared.capability),
                    equivalence=declared.equivalence,
                    limitations=list(declared.limitations),
                )
            )
            stats["capabilities_inserted"] += 1

    for name, row in existing.items():
        if name in catalog:
            continue
        notes = row.notes or ""
        if not row.enabled and REMOVED_NOTE in notes:
            continue
        row.enabled = False
        row.notes = f"{notes}；{REMOVED_NOTE}".lstrip("；") if notes else REMOVED_NOTE
        stats["sources_disabled"] += 1

    await session.commit()
    if any(stats.values()):
        logger.info("source catalog seeded: %s", stats)
    return stats


__all__ = ["seed_source_catalog"]
