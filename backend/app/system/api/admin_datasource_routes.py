"""管理后台：数据接口管理（`docs/admin-console.md` §3.5 / §四 数据接口 API）。

端点清单是**代码注册表**（`app.system.domain.datasource`），这里只做：
列表 + 改可调参数（走配置中心 `SetConfig`，自带乐观锁与 `audit_log`）
+ 健康快照 + 单端点探活 + 手动触发一次采集。
写请求强制 `X-Admin-Request` 头（`require_admin` 负责）；探活/触发也落审计。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.marketdata.infrastructure.source_catalog_repo import SqlSourceCatalog
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict, DataUnavailable
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.system.application.config import SetConfig
from app.system.application.datasources import (
    CollectionSwitch,
    GetDatasourceHealth,
    ListDatasources,
    ProbeDatasource,
    RunDatasource,
    SchedulerPort,
    UpdateDatasource,
)
from app.system.application.source_catalog import (
    ListSources,
    UpdateSource,
    UpdateSourceCapability,
)
from app.system.domain.config import MAX_REASON_LENGTH
from app.system.domain.datasource import (
    READ_PERMISSION,
    RUN_PERMISSION,
    WRITE_PERMISSION,
)
from app.system.infrastructure.config_repository import SqlConfigRepository
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository
from app.system.infrastructure.datasource_probe import MarketDatasourceProber

router = APIRouter(
    prefix="/api/v1/admin/datasources", tags=["admin-datasources"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]
_RunDep = Annotated[AdminPrincipal, Depends(require_admin(RUN_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


class SourceUpdateBody(BaseModel):
    """源级开关与备注；两个字段都可空，至少给一个（应用层校验）。"""

    enabled: bool | None = None
    notes: str | None = None


class SourceCapabilityUpdateBody(BaseModel):
    """「源 × 能力」的开关与优先级；数字越小越先被路由到。"""

    enabled: bool | None = None
    priority: int | None = None


class DatasourceUpdateBody(BaseModel):
    """改可调参数。`old` 是前端看到的 `stored`（未覆盖为 null），逐参数做乐观锁。"""

    params: dict[str, Any]
    old: dict[str, Any] | None = None
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


def _repo(session: AsyncSession) -> SqlConfigRepository:
    return SqlConfigRepository(session)


def _actor_name(admin: AdminPrincipal) -> str:
    return f"admin:{admin.user.username}"


def _scheduler(request: Request) -> SchedulerPort | None:
    return getattr(request.app.state, "scheduler", None)


def _switch(request: Request) -> CollectionSwitch | None:
    return getattr(request.app.state, "datasource_switch", None)


def _health_store(request: Request):
    """容器里的源级健康内存副本（P2 起接线）；单测/裁剪部署没有容器时返回 None。"""
    marketdata = getattr(request.app.state, "marketdata", None)
    return getattr(marketdata, "health_store", None) if marketdata is not None else None


def _source_health_rows(store) -> list[dict[str, Any]]:
    """把内存健康快照摊平成管理端可直接渲染的数组。"""
    if store is None:
        return []
    return [
        {
            "source": row.source,
            "capability": str(row.capability),
            "status": row.status,
            "last_ok_at": to_beijing_iso(row.last_ok_at) if row.last_ok_at else None,
            "cooldown_until": (
                to_beijing_iso(row.cooldown_until) if row.cooldown_until else None
            ),
            "switches_24h": row.switches_24h,
            "consecutive_failures": row.consecutive_failures,
            "last_error_kind": row.last_error_kind,
        }
        for row in store.snapshot()
    ]


@router.get("")
async def admin_list_datasources(_admin: _ReadDep, session: _SessionDep, request: Request):
    """端点清单 + 生效参数（config 覆盖默认）+ 健康快照。"""
    data = await ListDatasources(
        _repo(session),
        scheduler=_scheduler(request),
        source_health=_health_store(request),
    ).execute()
    return api_ok(data)


@router.get("/health")
async def admin_datasource_health(_admin: _ReadDep, request: Request):
    """健康看板：端点最近结果 + 调度器 running/done + 源级健康（P2/P3）。"""
    data = await GetDatasourceHealth(_scheduler(request)).execute()
    data["source_health"] = _source_health_rows(_health_store(request))
    return api_ok(data)


@router.get("/gaps")
async def admin_source_gaps(
    _admin: _ReadDep,
    session: _SessionDep,
    data_point: str | None = None,
):
    """最近 7 个自然日内未解决的采集缺口（`market_data_gap`，P3）；可按数据点过滤。"""
    day = now_cn().date()
    gaps = await SqlDataHealthRepository(session).open_source_gaps(
        since=day - timedelta(days=7), until=day
    )
    rows = [gap.to_payload() for gap in gaps]
    if data_point:
        rows = [row for row in rows if row["data_point"] == data_point]
    return api_ok(
        {
            "trade_date": day.isoformat(),
            "count": len(rows),
            "as_of": now_cn().isoformat(),
            "gaps": rows,
        }
    )


# 静态路径必须排在 `/{endpoint_id}` 之前，否则 FastAPI 会把 "sources" 当成端点 id。
@router.get("/sources")
async def admin_list_sources(_admin: _ReadDep, session: _SessionDep, request: Request):
    """源 × 能力矩阵 + 每个能力的路由顺序（代码目录与 DB 物化合并后的视图）。"""
    data = await ListSources(
        SqlSourceCatalog(session), health=_health_store(request)
    ).execute()
    return api_ok(data)


@router.patch("/sources/{source}")
async def admin_update_source(
    source: str,
    body: SourceUpdateBody,
    admin: _WriteDep,
    session: _SessionDep,
):
    """改源级开关/备注；`audit_log` 记 `datasource.source_update`。"""
    data = await UpdateSource(SqlSourceCatalog(session)).execute(
        source,
        enabled=body.enabled,
        notes=body.notes,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)


@router.patch("/sources/{source}/capabilities/{capability}")
async def admin_update_source_capability(
    source: str,
    capability: str,
    body: SourceCapabilityUpdateBody,
    admin: _WriteDep,
    session: _SessionDep,
):
    """改「源 × 能力」开关/优先级；`audit_log` 记 `datasource.route_update`。"""
    data = await UpdateSourceCapability(SqlSourceCatalog(session)).execute(
        source,
        capability,
        enabled=body.enabled,
        priority=body.priority,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)


class RoutingModeBody(BaseModel):
    """切换数据源路由模式：`legacy`（主源+固定兜底链）/ `routed`（健康+优先级自动换源）。"""

    mode: str = Field(pattern="^(legacy|routed)$")
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


ROUTING_MODE_KEY = "marketdata.routing_mode"


def _routing_capabilities(request: Request) -> list[str]:
    marketdata = getattr(request.app.state, "marketdata", None)
    selector = getattr(marketdata, "route_selector", None)
    if selector is None:
        return []
    return sorted(str(cap) for cap in getattr(selector, "enabled_capabilities", ()))


@router.get("/routing")
async def admin_get_routing(_admin: _ReadDep, session: _SessionDep, request: Request):
    """当前路由模式 + 已开放自动换源的能力 + 是否可用（路由未装配时为 False）。"""
    marketdata = getattr(request.app.state, "marketdata", None)
    mode = getattr(marketdata, "routing_mode", None)
    stored = await SqlConfigRepository(session).get_entry(ROUTING_MODE_KEY, "global")
    return api_ok(
        {
            "mode": mode or "legacy",
            "stored_mode": (stored.value if stored is not None else None),
            "router_ready": getattr(marketdata, "source_router", None) is not None,
            "capabilities": _routing_capabilities(request),
            "modes": ["legacy", "routed"],
            "note": (
                "routed：按「源 × 能力」优先级 + 健康状态自动换源，后台改优先级 5 秒内生效；"
                "legacy：主源 + marketdata_fallback_sources 固定兜底链。切换即时生效，无需重启。"
            ),
        }
    )


@router.put("/routing")
async def admin_set_routing(
    body: RoutingModeBody,
    admin: _WriteDep,
    session: _SessionDep,
    request: Request,
):
    """切换路由模式：先落 config（重启后仍是管理员选的值），再改进程内开关。"""
    marketdata = getattr(request.app.state, "marketdata", None)
    if marketdata is None or getattr(marketdata, "source_router", None) is None:
        raise DataUnavailable(
            "路由器未装配，无法切换模式（检查源目录与 SOURCE_ROUTED_CAPABILITIES）",
            code="datasource.router_unavailable",
        )
    repo = SqlConfigRepository(session)
    current = await repo.get_entry(ROUTING_MODE_KEY, "global")
    await SetConfig(repo).execute(
        ROUTING_MODE_KEY,
        scope="global",
        value=body.mode,
        value_type="string",
        description="数据源路由模式（legacy / routed），后台切换即时生效",
        old_value=current.value if current is not None else None,
        reason=body.reason,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    marketdata.set_routing_mode(body.mode)
    return api_ok(
        {
            "mode": marketdata.routing_mode,
            "capabilities": _routing_capabilities(request),
            "as_of": now_cn().isoformat(),
        }
    )


@router.put("/{endpoint_id}")
async def admin_update_datasource(
    endpoint_id: str,
    body: DatasourceUpdateBody,
    admin: _WriteDep,
    session: _SessionDep,
    request: Request,
):
    """改可调参数（enabled / interval / timeout / retries / degradation）。

    频率低于源限流下限 → 422 并给可读原因；端点身份与时点不可改；`old` 不一致 → 409。
    """
    data = await UpdateDatasource(
        _repo(session), switch=_switch(request), scheduler=_scheduler(request)
    ).execute(
        endpoint_id,
        params=body.params,
        old=body.old,
        reason=body.reason,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)


@router.post("/{endpoint_id}/probe")
async def admin_probe_datasource(
    endpoint_id: str,
    admin: _RunDep,
    session: _SessionDep,
    request: Request,
):
    """单端点探活：调一次适配器，返回延迟 + ok/错误样例。**不落库**。"""
    market = getattr(request.app.state, "marketdata", None)
    if market is None:
        raise DataUnavailable("行情容器未启动，无法探活")
    data = await ProbeDatasource(
        _repo(session), MarketDatasourceProber(market)
    ).execute(endpoint_id, actor_id=admin.user.id, actor_name=_actor_name(admin))
    return api_ok(data)


@router.post("/{endpoint_id}/run")
async def admin_run_datasource(
    endpoint_id: str,
    admin: _RunDep,
    session: _SessionDep,
    request: Request,
):
    """手动触发一次该端点采集（复用调度器同名任务）。未到时点 → 409 可读提示。"""
    scheduler = _scheduler(request)
    if scheduler is None:
        raise Conflict("调度器未启动，无法手动触发", code="datasource.scheduler_down")
    data = await RunDatasource(_repo(session), scheduler).execute(
        endpoint_id, actor_id=admin.user.id, actor_name=_actor_name(admin)
    )
    return api_ok(data)
