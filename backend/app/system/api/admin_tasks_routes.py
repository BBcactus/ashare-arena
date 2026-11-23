"""管理后台：任务管理（`docs/admin-console.md` §3.8 前半 / §四 任务 API）。

任务清单不在路由里另抄一份：`ListTasks` 读 `DataScheduler.status()` 的运行时注册表
（daily + interval）与 `TradingContainer.matcher`（3s 撮合）。这里只做鉴权、取依赖、包响应。

写操作都强制 `X-Admin-Request` 头（`require_admin` 负责），并落 `audit_log`：
`task.run` / `task.pause` / `task.resume`。暂停落配置 `task.<slug>.enabled`（复用配置中心）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.query import reject_unknown_query_params
from app.system.application.config import ConfigRepositoryPort
from app.system.application.tasks import (
    ListTaskHistory,
    ListTasks,
    MatcherTaskPort,
    PauseTask,
    ResumeTask,
    RunTask,
    TaskSchedulerPort,
    TaskSwitch,
)
from app.system.domain.config import MAX_REASON_LENGTH
from app.system.domain.task import (
    PAUSE_PERMISSION,
    READ_PERMISSION,
    RUN_PERMISSION,
)
from app.system.infrastructure.config_repository import SqlConfigRepository
from app.system.infrastructure.task_run_repository import SqlTaskRunStore

router = APIRouter(
    prefix="/api/v1/admin/tasks", tags=["admin-tasks"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

logger = logging.getLogger(__name__)

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_RunDep = Annotated[AdminPrincipal, Depends(require_admin(RUN_PERMISSION))]
_PauseDep = Annotated[AdminPrincipal, Depends(require_admin(PAUSE_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


class TaskToggleBody(BaseModel):
    """暂停/恢复的可选原因（进审计，便于排查「谁停了采集」）。"""

    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


def _repo(session: AsyncSession) -> ConfigRepositoryPort:
    return SqlConfigRepository(session)


def _actor_name(admin: AdminPrincipal) -> str:
    return f"admin:{admin.user.username}"


def _scheduler(request: Request) -> TaskSchedulerPort:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise DataUnavailable("调度器未启动，无法管理任务")
    return scheduler


def _matcher(request: Request) -> MatcherTaskPort:
    trading = getattr(request.app.state, "trading", None)
    matcher = getattr(trading, "matcher", None)
    if matcher is None:
        raise DataUnavailable("交易容器未启动，无法管理撮合任务")
    return matcher


def _switch(request: Request) -> TaskSwitch:
    switch = getattr(request.app.state, "task_switch", None)
    if switch is None:
        raise DataUnavailable("任务开关未初始化，无法暂停/恢复任务")
    return switch


async def _trading_day_predicate(request: Request) -> Callable[[date], bool] | None:
    """daily 任务的 next_run 要跳过周末/节假日；日历读不到就退回「每天」（显示为尽力值）。"""
    calendar = getattr(getattr(request.app.state, "marketdata", None), "calendar", None)
    if calendar is None:
        return None
    try:
        return (await calendar.get_calendar()).is_trading_day
    except Exception:
        logger.warning("交易日历不可用，任务下次执行按日历日估算", exc_info=True)
        return None


@router.get("")
async def admin_list_tasks(_admin: _ReadDep, request: Request):
    """任务全集：kind / schedule / enabled / next_run / running / 最近一次结果。"""
    scheduler = _scheduler(request)
    data = ListTasks(
        scheduler,
        _matcher(request),
        is_trading_day=await _trading_day_predicate(request),
    ).execute()
    return api_ok(data)


@router.get("/history")
async def admin_task_history(
    _admin: _ReadDep,
    session: _SessionDep,
    name: str | None = Query(default=None, description="任务名，省略=全部"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    """执行历史（`task_run`）：按任务筛选 + 服务端分页，`started_at desc`。"""
    data = await ListTaskHistory(SqlTaskRunStore(session)).execute(
        name=name, page=page, page_size=page_size
    )
    return api_ok(data)


@router.post("/{name}/run")
async def admin_run_task(
    name: str,
    admin: _RunDep,
    session: _SessionDep,
    request: Request,
):
    """立即执行一次。未注册 → 404；正在跑 → 409（两者的语义与 `run_now` 一致）。"""
    data = await RunTask(
        _repo(session), _scheduler(request), _matcher(request)
    ).execute(
        name,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
    )
    return api_ok(data)


@router.post("/{name}/pause")
async def admin_pause_task(
    name: str,
    admin: _PauseDep,
    session: _SessionDep,
    request: Request,
    body: TaskToggleBody | None = None,
):
    """暂停：写 `task.<slug>.enabled=false` 并即时生效；在跑的一轮跑完，只停后续轮。"""
    data = await PauseTask(
        _repo(session), _scheduler(request), _matcher(request), _switch(request)
    ).execute(
        name,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
        reason=body.reason if body else None,
    )
    return api_ok(data)


@router.post("/{name}/resume")
async def admin_resume_task(
    name: str,
    admin: _PauseDep,
    session: _SessionDep,
    request: Request,
    body: TaskToggleBody | None = None,
):
    """恢复：写 `task.<slug>.enabled=true`；节律任务从此刻重新冷却一个完整间隔，daily 回到时点。"""
    data = await ResumeTask(
        _repo(session), _scheduler(request), _matcher(request), _switch(request)
    ).execute(
        name,
        actor_id=admin.user.id,
        actor_name=_actor_name(admin),
        reason=body.reason if body else None,
    )
    return api_ok(data)
