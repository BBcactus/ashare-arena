"""源目录物化的 SQLAlchemy 适配器（读 + 管理端写）。

代码目录是事实源，本实现只读写 DB 里的运行期可调项；`methods/mode/adapter`
永远来自 `source_catalog.py`，管理端改不到。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.source_catalog import (
    CapabilityView,
    SourceCatalogUnavailable,
    SourceView,
)
from app.marketdata.infrastructure.models import MarketSource, MarketSourceCapability
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import NotFound

AUDIT_SOURCE_ACTION = "datasource.source_update"
AUDIT_ROUTE_ACTION = "datasource.route_update"
AUDIT_SUBJECT_TYPE = "market_source"


def _capability_view(row: MarketSourceCapability) -> CapabilityView | None:
    try:
        capability = DataCapability(row.capability)
    except ValueError:
        # 历史脏行（目录已删掉的旧能力值）不参与路由，也不让管理页 500。
        return None
    return CapabilityView(
        capability=capability,
        equivalence=row.equivalence,  # type: ignore[arg-type]
        limitations=tuple(row.limitations or ()),
        min_rows=None,
        allow_empty=False,
        enabled=row.enabled,
        priority=row.priority,
    )


def _source_view(
    row: MarketSource, capabilities: list[MarketSourceCapability]
) -> SourceView:
    views = [
        view
        for view in (_capability_view(item) for item in capabilities)
        if view is not None
    ]
    return SourceView(
        name=row.name,
        label=row.label,
        enabled=row.enabled,
        priority=row.priority,
        capabilities=tuple(views),
    )


class SqlSourceCatalog:
    """`SourceCatalogAdminPort` 的 SQLAlchemy 实现（一个请求一个 session）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _load(self) -> tuple[list[MarketSource], list[MarketSourceCapability]]:
        try:
            sources = list((await self.session.execute(select(MarketSource))).scalars())
            capabilities = list(
                (await self.session.execute(select(MarketSourceCapability))).scalars()
            )
        except ProgrammingError as exc:
            raise SourceCatalogUnavailable(
                "源目录表不存在，请先跑 alembic upgrade head",
                code="datasource.catalog_unavailable",
            ) from exc
        return sources, capabilities

    async def sources(self) -> list[SourceView]:
        sources, capabilities = await self._load()
        by_source: dict[str, list[MarketSourceCapability]] = {}
        for item in capabilities:
            by_source.setdefault(item.source, []).append(item)
        return [
            _source_view(row, by_source.get(row.name, []))
            for row in sorted(sources, key=lambda row: (row.priority, row.name))
        ]

    async def source_order(self, capability: DataCapability) -> list[str]:
        sources, capabilities = await self._load()
        enabled = {row.name for row in sources if row.enabled}
        matched = [
            item
            for item in capabilities
            if item.capability == capability.value and item.enabled and item.source in enabled
        ]
        matched.sort(key=lambda item: (item.priority, item.source))
        return [item.source for item in matched]

    async def endpoint_options(self, capability: DataCapability) -> list[str]:
        return await self.source_order(capability)

    async def _source_row(self, name: str) -> MarketSource:
        row = await self.session.get(MarketSource, name)
        if row is None:
            raise NotFound(f"数据源 {name!r} 不存在", code="datasource.source_not_found")
        return row

    async def set_source(
        self,
        name: str,
        *,
        enabled: bool,
        notes: str | None,
        actor_id: str,
        actor_name: str,
    ) -> SourceView:
        row = await self._source_row(name)
        old = {"enabled": row.enabled, "notes": row.notes}
        row.enabled = enabled
        if notes is not None:
            row.notes = notes
        await audit_record(
            self.session,
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_SOURCE_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=name,
                detail={
                    "actor_name": actor_name,
                    "old": old,
                    "new": {"enabled": row.enabled, "notes": row.notes},
                },
            ),
        )
        await self.session.commit()
        capabilities = list(
            (
                await self.session.execute(
                    select(MarketSourceCapability).where(
                        MarketSourceCapability.source == name
                    )
                )
            ).scalars()
        )
        return _source_view(row, capabilities)

    async def set_capability(
        self,
        source: str,
        capability: DataCapability,
        *,
        enabled: bool,
        priority: int,
        actor_id: str,
        actor_name: str,
    ) -> CapabilityView:
        await self._source_row(source)
        row = await self.session.get(
            MarketSourceCapability, (source, capability.value)
        )
        if row is None:
            raise NotFound(
                f"数据源 {source!r} 未声明 {capability.value} 能力",
                code="datasource.capability_not_found",
            )
        old = {"enabled": row.enabled, "priority": row.priority}
        row.enabled = enabled
        row.priority = priority
        await audit_record(
            self.session,
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_ROUTE_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=source,
                detail={
                    "actor_name": actor_name,
                    "capability": capability.value,
                    "old": old,
                    "new": {"enabled": enabled, "priority": priority},
                },
            ),
        )
        await self.session.commit()
        view = _capability_view(row)
        assert view is not None
        return view


class SessionSourceCatalog:
    """每次调用开一个短事务的源目录（路由器常驻持有，不能绑死单个 session）。

    `RouteSelector` 的 5 秒顺序缓存把 DB 往返压到「每个能力每 5 秒最多一次」，
    所以这里不做进程内缓存——管理端改完优先级/启用开关能立刻生效。
    """

    async def sources(self) -> list[SourceView]:
        async with session_scope() as session:
            return await SqlSourceCatalog(session).sources()

    async def source_order(self, capability: DataCapability) -> list[str]:
        async with session_scope() as session:
            return await SqlSourceCatalog(session).source_order(capability)

    async def endpoint_options(self, capability: DataCapability) -> list[str]:
        async with session_scope() as session:
            return await SqlSourceCatalog(session).endpoint_options(capability)

