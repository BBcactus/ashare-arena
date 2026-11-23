"""管理后台：风控闸门操作面（`docs/admin-console.md` §3.7 / §四）。

后台在风控上只做两件事：**看**当前闸门状态，**动手**停手或解除。判断留在 agent，
数字留在工具，后台不参与撮合、不改 mandate。

- `kill_switch`：平台级事故开关（`config` 一行），置位后一切新委托被拒，人工解除；
- `breakers`：账户 × 交易日 × 种类的事故记录。`daily_loss` 由风控自动置位，
  `anomaly_pause` 由异常下单行为自动置位；解除都走同一个「人工签字」入口
  （`clear_breaker` 留 `cleared_by/cleared_at`，不删行）。
- `checks`：运维自检（数据库 / 事件流 / 采集链路 / 撮合 / 调度器），只读，
  只是沿用本页路径与 `risk:param:write` 权限，**不是风控功能**。

权限沿用 `docs/admin-console.md` §四 契约：读 `risk:param:write`、写 `risk:killswitch:write`。
risk 域没有独立 `*:read` 权限点，这里**不新增权限点**——新增就等于新增迁移。
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.api.binding_routes import _container
from app.trading.application import breaker as breaker_uc
from app.trading.application import kill_switch as kill_switch_uc
from app.trading.application.selfcheck import RunSelfCheck
from app.trading.domain.anomaly import DEFAULT_THRESHOLDS
from app.trading.domain.breaker import BreakerStatus

router = APIRouter(
    prefix="/api/v1/admin/risk", tags=["admin-risk"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

RISK_READ_PERMISSION = "risk:param:write"
RISK_WRITE_PERMISSION = "risk:killswitch:write"

_RiskReadDep = Annotated[AdminPrincipal, Depends(require_admin(RISK_READ_PERMISSION))]
_RiskWriteDep = Annotated[AdminPrincipal, Depends(require_admin(RISK_WRITE_PERMISSION))]


class AdminKillSwitchBody(BaseModel):
    enabled: bool
    reason: str = Field(default="", max_length=200)


class AdminClearBreakerBody(BaseModel):
    note: str = Field(default="", max_length=200)


@router.get("/status")
async def admin_risk_status(
    request: Request,
    admin: _RiskReadDep,
    status: Literal["active", "cleared", "all"] = "active",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """一次拿全后台风控页要的东西：kill_switch 当前值 + 熔断列表 + 异常规则阈值。"""
    container = _container(request)
    wanted = None if status == "all" else BreakerStatus(status)
    today = trade_date_of(now_cn())
    async with container.repo_scope() as repo:
        switch = await kill_switch_uc.read_switch(repo)
        breakers = await repo.list_breakers(status=wanted, limit=limit)
    return api_ok(
        {
            "as_of": now_cn().isoformat(),
            "today": today.isoformat(),
            "kill_switch": switch.to_payload(),
            "breakers": [
                {**breaker.to_payload(), "active": breaker.is_active(today)}
                for breaker in breakers
            ],
            "anomaly_thresholds": DEFAULT_THRESHOLDS.to_payload(),
        }
    )


@router.get("/checks")
async def admin_risk_checks(request: Request, _admin: _RiskReadDep):
    """运维自检：数据库 / 事件流 / 采集链路 / 撮合 / 调度器一次跑完。

    挂在 `/admin/risk` 下只是历史命名，**不是风控**：平台不做实时限额风控
    （`docs/risk-control.md` §四）。探针只读，不写审计、不动死信。
    """
    runner: RunSelfCheck = request.app.state.selfcheck
    report = await runner.execute()
    return api_ok(report.to_payload())


@router.post("/kill-switch")
async def admin_set_kill_switch(
    request: Request, body: AdminKillSwitchBody, admin: _RiskWriteDep
):
    """置位 / 解除全局紧急停止。二次确认在前端做，这里只落审计 + 投 P0 事件。"""
    container = _container(request)
    actor = f"admin:{admin.user.username}"
    async with container.repo_scope() as repo:
        switch, changed = await kill_switch_uc.set_switch(
            repo, enabled=body.enabled, by=actor, reason=body.reason
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.risk.kill_switch",
                subject_type="system",
                subject_id="kill_switch",
                result="success",
                detail={
                    "enabled": switch.enabled,
                    "reason": switch.reason,
                    "changed": changed,
                    "by": actor,
                },
            ),
        )
        await repo.commit()
    return api_ok({**switch.to_payload(), "changed": changed})


@router.post("/breakers/{breaker_id}/clear")
async def admin_clear_breaker(
    request: Request,
    breaker_id: int,
    body: AdminClearBreakerBody,
    admin: _RiskWriteDep,
):
    """人工解除熔断 / 异常暂停（`docs/risk-control.md` §五：事故态必须人签字）。"""
    container = _container(request)
    actor = f"admin:{admin.user.username}"
    async with container.repo_scope() as repo:
        breaker = await breaker_uc.clear_breaker(
            repo, breaker_id, by=actor, note=body.note
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.risk.breaker.clear",
                subject_type="breaker",
                subject_id=str(breaker_id),
                result="success",
                detail={
                    "account_id": breaker.account_id,
                    "kind": str(breaker.kind),
                    "by": actor,
                    "note": body.note,
                },
            ),
        )
        await repo.commit()
    return api_ok(breaker.to_payload())
