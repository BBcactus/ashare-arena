"""管理后台：配置中心（`docs/admin-console.md` §3.3 / §四 配置 API）。

只管 ④类可调参数（`config` 表）。②③类写死规则不出现在可编辑列表，由前端只读说明。
写操作强制 `X-Admin-Request` 头 + 权限点；每次变更落 `audit_log`（`action=config.update`），
历史 / 回滚都从这条 append-only 链上取版本。
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.system.application.config import (
    DEFAULT_HISTORY_LIMIT,
    MAX_HISTORY_LIMIT,
    ConfigHistory,
    ListConfig,
    RollbackConfig,
    SetConfig,
)
from app.system.domain.config import (
    MAX_DESCRIPTION_LENGTH,
    MAX_REASON_LENGTH,
    READ_PERMISSION,
    ROLLBACK_PERMISSION,
    SCOPE_GLOBAL,
    WRITE_PERMISSION,
)
from app.system.infrastructure.config_repository import SqlConfigRepository

router = APIRouter(
    prefix="/api/v1/admin/config", tags=["admin-config"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]
_RollbackDep = Annotated[AdminPrincipal, Depends(require_admin(ROLLBACK_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


class ConfigUpdateBody(BaseModel):
    """编辑一行配置。`old_value` 是编辑者看到的旧值（`None` = 当时不存在），做乐观锁。

    值不允许为空，所以 `None` 无歧义；不传 `old_value` 直接 422，避免绕过并发校验。
    """

    value: Any
    value_type: str = Field(max_length=16)
    old_value: Any
    scope: str = Field(default=SCOPE_GLOBAL, max_length=64)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


class ConfigRollbackBody(BaseModel):
    """回滚到某个历史版本；`reason` 必填（危险操作留痕）。"""

    version: int = Field(ge=1)
    old_value: Any
    scope: str = Field(default=SCOPE_GLOBAL, max_length=64)
    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)


def _repo(session: AsyncSession) -> SqlConfigRepository:
    return SqlConfigRepository(session)


def _actor_name(admin: AdminPrincipal) -> str:
    return f"admin:{admin.user.username}"


@router.get("")
async def admin_list_config(
    _admin: _ReadDep,
    session: _SessionDep,
    group: str | None = None,
):
    """配置列表（可按 group 前缀过滤）+ 分组 + ②③类只读说明。"""
    data = await ListConfig(_repo(session)).execute(group=group)
    return api_ok(data)


@router.put("/{key}")
async def admin_update_config(
    key: str,
    body: ConfigUpdateBody,
    admin: _WriteDep,
    session: _SessionDep,
):
    """编辑一行配置。`old_value` 不一致 → 409；保留键（如 kill_switch）→ 403。"""
    data = await SetConfig(_repo(session)).execute(
        key,
        scope=body.scope,
        value=body.value,
        value_type=body.value_type,
        description=body.description,
        old_value=body.old_value,
        reason=body.reason,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)


@router.get("/{key}/history")
async def admin_config_history(
    key: str,
    _admin: _ReadDep,
    session: _SessionDep,
    scope: str = SCOPE_GLOBAL,
    limit: Annotated[int, Query(ge=1, le=MAX_HISTORY_LIMIT)] = DEFAULT_HISTORY_LIMIT,
):
    """版本历史（新的在前）。版本号即 `audit_log` 行 id，可用于回滚。"""
    data = await ConfigHistory(_repo(session)).execute(
        key, scope=scope, limit=limit
    )
    return api_ok(data)


@router.post("/{key}/rollback")
async def admin_rollback_config(
    key: str,
    body: ConfigRollbackBody,
    admin: _RollbackDep,
    session: _SessionDep,
):
    """回滚到指定版本。回滚本身也写一条新审计（不删历史）。"""
    data = await RollbackConfig(_repo(session)).execute(
        key,
        scope=body.scope,
        version_id=body.version,
        old_value=body.old_value,
        reason=body.reason,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)
