"""买入前的机械记忆检查（`docs/design/agent-proactive-memory.md` §5 流程层）。

检查习惯（`check_habit`）不是硬约束：结果与原因写入下单审计并随订单返回；
不拒绝买单。明确不满足/资料不足的硬拦截由 `no_buy_if_limit_up_within`
规则执行，二者共用同一个 `EvaluateLimitUpHistory` 评估器与同一时点口径。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from app.agent.domain.discipline import CHECK_LIMIT_UP_SEAL_WITHIN
from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.trading.domain.ports import SceneMemoryPort


async def run_buy_preparation_checks(
    scene_memory: SceneMemoryPort | None,
    *,
    agent_id: UUID | None,
    code: str,
    today: date,
    now: datetime,
    limit_up_history: LimitUpHistoryPort | None,
) -> dict[str, Any] | None:
    """执行买入场景的检查习惯；没有偏好或读不到时也给出原因，绝不改判硬约束。"""
    if agent_id is None or scene_memory is None:
        return None
    try:
        snapshot = await scene_memory.load_buy_scene(agent_id)
    except Exception as exc:  # noqa: BLE001 - 习惯读取失败不阻断买入，记录原因待查
        return {
            "scene": "buy",
            "code": code,
            "agent_id": str(agent_id),
            "as_of": today.isoformat(),
            "reminders": [],
            "suggestions": [],
            "checks": [],
            "error": {"code": "memory.load_failed", "message": str(exc)[:200]},
        }
    checks: list[dict[str, Any]] = []
    for habit in snapshot.check_habits:
        base: dict[str, Any] = {
            "item_id": habit.item_id,
            "title": habit.title,
            "check": habit.check,
            "params": dict(habit.check_params),
            "code": code,
        }
        if habit.check != CHECK_LIMIT_UP_SEAL_WITHIN:
            checks.append(
                {
                    **base,
                    "status": "unknown",
                    "gap": "memory.unsupported_check",
                    "reason": f"不支持的检查 {habit.check}",
                }
            )
            continue
        if limit_up_history is None:
            checks.append(
                {
                    **base,
                    "status": "unknown",
                    "gap": "memory.check_unavailable",
                    "reason": "涨停事实端口未配置，未能执行检查",
                }
            )
            continue
        params = habit.check_params
        try:
            result = await EvaluateLimitUpHistory(
                limit_up_history, now=lambda: now
            ).execute(
                LimitUpHistoryRequest(
                    codes=(code,),
                    as_of=today,
                    window_days=int(params.get("days", 60)),
                    min_times=int(params.get("min_times", 1)),
                )
            )
            items = (result.fact or {}).get("items") or []
            item = items[0] if items else None
        except Exception as exc:  # noqa: BLE001 - 准备检查失败只记录，不阻断买入
            checks.append(
                {
                    **base,
                    "status": "unknown",
                    "gap": "memory.check_failed",
                    "reason": f"检查失败：{str(exc)[:200]}",
                }
            )
            continue
        if not isinstance(item, dict):
            checks.append(
                {
                    **base,
                    "status": "unknown",
                    "gap": "memory.check_no_fact",
                    "reason": "评估器未返回该标的结论",
                }
            )
            continue
        checks.append(
            {
                **base,
                "status": item.get("status", "unknown"),
                "reason": item.get("reason"),
                "as_of": item.get("as_of"),
                "window": item.get("window"),
                "hit_dates": item.get("hit_dates", []),
                "unknown_days": item.get("unknown_days", []),
                "suspended_days": item.get("suspended_days", []),
                "gap": item.get("gap"),
            }
        )
    return {
        "scene": "buy",
        "code": code,
        "agent_id": str(agent_id),
        "as_of": today.isoformat(),
        "reminders": list(snapshot.reminders),
        "suggestions": list(snapshot.suggestions),
        "constraints": list(snapshot.constraints),
        "checks": checks,
    }
