"""system 域 REST：调度状态与手动补跑（运维通道：owner key / 服务间 token）。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.identity.api.deps import OwnerOrServiceDep
from app.shared.kernel.envelope import api_ok

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/schedule")
async def get_schedule(request: Request, _actor: OwnerOrServiceDep):
    """行情采集调度状态（任务表、今日已跑、在跑）。运维通道（owner / service）。"""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        return api_ok({"enabled": False, "jobs": [], "done": {}, "running": []})
    return api_ok(scheduler.status())


@router.post("/schedule/run")
async def run_schedule(request: Request, _actor: OwnerOrServiceDep):
    """手动触发一轮（只跑到点且今天没跑过的任务）。运维通道（owner / service）。"""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        return api_ok({"started": []})
    return api_ok({"started": await scheduler.tick()})


@router.post("/pulse")
async def run_pulse(request: Request, _actor: OwnerOrServiceDep, force: bool = False):
    """手动跑一轮盘中巡检（`force=true` 忽略时段闸门，联调用）。运维通道（owner / service）。

    巡检产出的是**事件**，不产生判断——agent 被唤醒后自己决定动不动手。
    """
    pulse = getattr(request.app.state, "pulse", None)
    if pulse is None:
        return api_ok({"ran": False, "skipped": "pulse 未启用", "counts": {}, "gaps": []})
    return api_ok((await pulse.execute(force=force)).to_payload())
