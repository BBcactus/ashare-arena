"""管理后台：数据健康看板（`docs/admin-console.md` 数据健康一节）。

只读诊断：表新鲜度 / 完整性 / 孤儿引用。清理是另一件事，这里不写任何表。
权限复用 `config:param:read`（见 `system/domain/data_health.py` 的说明）。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DataUnavailable
from app.system.application.data_health import CalendarPort, GetDataHealth
from app.system.domain.data_health import READ_PERMISSION
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository

router = APIRouter(prefix="/api/v1/admin/data-health", tags=["admin-data-health"])

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _calendar(request: Request) -> CalendarPort | None:
    return getattr(getattr(request.app.state, "marketdata", None), "calendar", None)


async def _report(session: AsyncSession, request: Request):
    calendar = _calendar(request)
    if calendar is None:
        raise DataUnavailable("交易日历不可用，无法判断数据新鲜度")
    return await GetDataHealth(
        SqlDataHealthRepository(session), calendar
    ).execute()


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
