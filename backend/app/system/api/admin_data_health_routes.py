"""管理后台：数据健康看板（`docs/admin-console.md` 数据健康一节）。

只读诊断 + 闭环修复：
- `GET ""` / `GET /tables` 是只读体检（表新鲜度 / 完整性 / 孤儿引用），
  权限复用 `config:param:read`（见 `system/domain/data_health.py` 的说明）；
- `POST /repair` 才是写操作，用写权限 `config:param:write`，默认 `dry_run`
  只算计划，`apply` 才真正采集/重算，并且每跑完一个 `--what` 落一条审计。

修复能力本身在 `system/application/data_repair.py`；能修不能修由
`domain/data_health.py` 的 `REPAIR_BY_TABLE` / `UNREPAIRABLE_REASON` 决定，
这里只做参数校验与权限。
"""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.query import reject_unknown_query_params
from app.system.application.data_health import CalendarPort, GetDataHealth
from app.system.application.data_repair import RepairAllDataHealth, RepairDataHealth
from app.system.application.orphan_account_archive import (
    ArchiveOrphanAccount,
    audit_with,
)
from app.system.domain.config import WRITE_PERMISSION
from app.system.domain.data_health import READ_PERMISSION
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository

router = APIRouter(
    prefix="/api/v1/admin/data-health", tags=["admin-data-health"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


class RepairBody(BaseModel):
    """要修哪些表、是演练还是真跑。"""

    tables: list[str] = Field(
        default_factory=list, description="要修复的表名（`TABLE_SPECS` 里的一批）"
    )
    mode: Literal["dry_run", "apply"] = Field(
        default="dry_run", description="dry_run 只算计划；apply 才真正采集"
    )


class RepairAllBody(BaseModel):
    """一键修复：表由服务端重新体检后挑，前端不传。"""

    mode: Literal["dry_run", "apply"] = Field(
        default="dry_run", description="dry_run 只算计划；apply 才真正采集"
    )


class ArchiveAccountBody(BaseModel):
    """归档孤儿账户。默认 `dry_run`：只回预览，不动库。"""

    dry_run: bool = Field(
        default=True, description="true 只预览；false 才置 archived_at（只归档不删行）"
    )


def _calendar(request: Request) -> CalendarPort | None:
    return getattr(getattr(request.app.state, "marketdata", None), "calendar", None)


def _container(request: Request):
    return getattr(request.app.state, "marketdata", None)


def _health_report(session: AsyncSession, request: Request) -> GetDataHealth:
    """构造体检用例：时点检查的时点/开关跟随后台数据接口配置。"""
    calendar = _calendar(request)
    if calendar is None:
        raise DataUnavailable("交易日历不可用，无法判断数据新鲜度")
    switch = getattr(request.app.state, "datasource_switch", None)
    task_switch = getattr(request.app.state, "task_switch", None)
    return GetDataHealth(
        SqlDataHealthRepository(session),
        calendar,
        schedule_at=switch.job_at if switch is not None else None,
        schedule_enabled=(
            lambda name: (
                (switch is None or switch.job_enabled(name))
                and (task_switch is None or task_switch.enabled(name))
            )
        ),
    )


async def _report(session: AsyncSession, request: Request):
    return await _health_report(session, request).execute()


@router.get("")
async def admin_data_health(
    _admin: _ReadDep, session: _SessionDep, request: Request
):
    """完整看板：汇总 + 每张表 + 孤儿计数 + 人话异常。"""
    report = await _report(session, request)
    return api_ok(report.to_payload())


@router.get("/tables")
async def admin_data_health_tables(
    _admin: _ReadDep, session: _SessionDep, request: Request
):
    """只要表新鲜度数组（前端表格用，省一次解析）。"""
    report = await _report(session, request)
    return api_ok([table.to_payload() for table in report.tables])


@router.post("/repair")
async def admin_data_health_repair(
    body: RepairBody,
    _admin: _WriteDep,
    session: _SessionDep,
    request: Request,
):
    """补采 / 重算一批表。空列表、未知表名 → 422；不可回补的表返回原因而非报错。"""
    calendar = _calendar(request)
    if calendar is None:
        raise DataUnavailable("交易日历不可用，无法判断数据新鲜度")
    outcomes = await RepairDataHealth(
        SqlDataHealthRepository(session),
        _container(request),
        calendar,
    ).execute(body.tables, mode=body.mode)
    return api_ok(
        {
            "outcomes": [outcome.to_payload() for outcome in outcomes],
            "mode": body.mode,
        }
    )


@router.post("/repair-all")
async def admin_data_health_repair_all(
    body: RepairAllBody,
    _admin: _WriteDep,
    session: _SessionDep,
    request: Request,
):
    """一键修复：只修「能自动修」的表，其余异常原样列进 `skipped` 交给人决定。"""
    calendar = _calendar(request)
    if calendar is None:
        raise DataUnavailable("交易日历不可用，无法判断数据新鲜度")
    store = SqlDataHealthRepository(session)
    result = await RepairAllDataHealth(
        _health_report(session, request),
        RepairDataHealth(store, _container(request), calendar),
    ).execute(mode=body.mode)
    return api_ok(result.to_payload())


@router.post("/orphan-accounts/{account_id}/archive")
async def admin_archive_orphan_account(
    account_id: UUID,
    body: ArchiveAccountBody,
    admin: _WriteDep,
    session: _SessionDep,
):
    """归档一个孤儿账户：`dry_run`（默认）只回预览，`apply` 才写 `archived_at`。

    只归档、绝不删行；有未平仓持仓或冻结资金一律拒绝并说明原因。
    """
    outcome = await ArchiveOrphanAccount(
        SqlDataHealthRepository(session)
    ).execute(
        account_id,
        dry_run=body.dry_run,
        audit=audit_with(session),
        actor_id=str(admin.user.id),
        actor_name=f"admin:{admin.user.username}",
    )
    if outcome.applied:
        await session.commit()
    return api_ok(outcome.to_payload())
