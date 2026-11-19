"""system 域 REST：调度状态与手动补跑。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.shared.kernel.envelope import api_ok

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/schedule")
async def get_schedule(request: Request):
    """行情采集调度状态（任务表、今日已跑、在跑）。"""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        return api_ok({"enabled": False, "jobs": [], "done": {}, "running": []})
    return api_ok(scheduler.status())


@router.post("/schedule/run")
async def run_schedule(request: Request):
    """手动触发一轮（只跑到点且今天没跑过的任务）。"""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        return api_ok({"started": []})
    return api_ok({"started": await scheduler.tick()})
