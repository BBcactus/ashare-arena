"""选股/买入前的机械记忆检查（`docs/design/agent-proactive-memory.md` §5 流程层）。

检查习惯（`check_habit`）不是硬约束：结果与原因写入选股/下单审计并随响应返回；
不拒绝选股/买单。明确满足必要条件才放行的硬拦截由 `require_limit_up_within`
规则执行，二者共用同一个 `EvaluateLimitUpHistory` 评估器与同一时点口径。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from app.agent.domain.discipline import CHECK_LIMIT_UP_SEAL_WITHIN
from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.shared.kernel.time import to_cn
from app.trading.domain.ports import SceneMemoryPort

SCENE_BUY = "buy"
SCENE_SCREEN = "screen"


async def run_buy_preparation_checks(
    scene_memory: SceneMemoryPort | None,
    *,
    agent_id: UUID | None,
    code: str,
    today: date,
    now: datetime,
    limit_up_history: LimitUpHistoryPort | None,
    scope: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """执行买入场景的检查习惯；没有偏好或读不到时也给出原因，绝不改判硬约束。"""
    if agent_id is None or scene_memory is None:
        return None
    try:
        snapshot = await scene_memory.load_buy_scene(agent_id, today, scope=scope)
    except Exception as exc:  # noqa: BLE001 - 习惯读取失败不阻断买入，记录原因待查
        return {
            "scene": "buy",
            "code": code,
            "agent_id": str(agent_id),
            "as_of": today.isoformat(),
            "reminders": [],
            "reminders_detail": [],
            "suggestions": [],
            "suggestions_detail": [],
            "item_ids": [],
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
        "reminders_detail": [dict(r) for r in snapshot.reminders_detail],
        "suggestions": list(snapshot.suggestions),
        "suggestions_detail": [dict(r) for r in snapshot.suggestions_detail],
        "item_ids": list(snapshot.item_ids),
        "constraints": list(snapshot.constraints),
        "checks": checks,
    }


async def run_screen_preparation_checks(
    scene_memory: SceneMemoryPort | None,
    *,
    agent_id: UUID,
    codes: Sequence[str],
    today: date,
    now: datetime,
    limit_up_history: LimitUpHistoryPort | None,
    scope: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """选股命中后自动带出适用提醒并批量执行检查习惯（结果只作提示，不改变入选）。

    每次调用只做一次批量评估（不为每个候选单独查库）；读取失败降级为带错误的空快照，
    不让记忆层故障打断选股。
    """
    if scene_memory is None:
        return None
    normalized = list(dict.fromkeys(str(c).strip().upper() for c in codes if str(c).strip()))
    try:
        snapshot = await scene_memory.load_screen_scene(agent_id, today, scope=scope)
    except Exception as exc:  # noqa: BLE001 - 场景读取失败不阻断选股，记录原因待查
        return {
            "scene": SCENE_SCREEN,
            "agent_id": str(agent_id),
            "as_of": today.isoformat(),
            "evaluated_at": to_cn(now).isoformat(),
            "codes": normalized,
            "reminders": [],
            "reminders_detail": [],
            "suggestions": [],
            "suggestions_detail": [],
            "item_ids": [],
            "constraints": [],
            "checks": [],
            "error": {"code": "memory.load_failed", "message": str(exc)[:200]},
        }
    checks: list[dict[str, Any]] = []
    for habit in snapshot.check_habits:
        entry: dict[str, Any] = {
            "item_id": habit.item_id,
            "title": habit.title,
            "check": habit.check,
            "params": dict(habit.check_params),
            "results": [],
        }
        if habit.check != CHECK_LIMIT_UP_SEAL_WITHIN:
            entry["gap"] = "memory.unsupported_check"
            entry["reason"] = f"不支持的检查 {habit.check}"
        elif not normalized:
            entry["gap"] = "codes.empty"
            entry["reason"] = "本次选股没有入选标的，未执行检查"
        elif limit_up_history is None:
            entry["gap"] = "memory.check_unavailable"
            entry["reason"] = "涨停事实端口未配置，未能执行检查"
            entry["results"] = [
                {"code": code, "status": "unknown", "gap": "memory.check_unavailable"}
                for code in normalized
            ]
        else:
            params = habit.check_params
            try:
                result = await EvaluateLimitUpHistory(
                    limit_up_history, now=lambda: now
                ).execute(
                    LimitUpHistoryRequest(
                        codes=tuple(normalized),
                        as_of=today,
                        window_days=int(params.get("days", 60)),
                        min_times=int(params.get("min_times", 1)),
                    )
                )
                for item in (result.fact or {}).get("items") or []:
                    entry["results"].append(
                        {
                            "code": item.get("code"),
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
                if result.gap:
                    entry["gap"] = result.gap
            except Exception as exc:  # noqa: BLE001 - 检查失败只记录，不阻断选股
                entry["gap"] = "memory.check_failed"
                entry["reason"] = f"检查失败：{str(exc)[:200]}"
                entry["results"] = [
                    {"code": code, "status": "unknown", "gap": "memory.check_failed"}
                    for code in normalized
                ]
        checks.append(entry)
    return {
        "scene": SCENE_SCREEN,
        "agent_id": str(agent_id),
        "as_of": today.isoformat(),
        "evaluated_at": to_cn(now).isoformat(),
        "codes": normalized,
        "reminders": list(snapshot.reminders),
        "reminders_detail": [dict(r) for r in snapshot.reminders_detail],
        "suggestions": list(snapshot.suggestions),
        "suggestions_detail": [dict(r) for r in snapshot.suggestions_detail],
        "item_ids": list(snapshot.item_ids),
        "constraints": list(snapshot.constraints),
        "checks": checks,
    }


def scene_audit_detail(
    preparation: dict[str, Any],
    *,
    agent_id: UUID,
    scene: str,
    automatic: bool,
    trigger: str | None = None,
) -> dict[str, Any]:
    """把场景准备结果压成 `memory.scene_prepare` 审计 detail（供最近复核结果聚合）。"""
    summary = []
    for check in preparation.get("checks") or []:
        if "results" in check:
            results = [
                {
                    "code": r.get("code"),
                    "status": r.get("status"),
                    "reason": r.get("reason"),
                    "gap": r.get("gap"),
                    "hit_dates": r.get("hit_dates") or [],
                }
                for r in check.get("results") or []
            ]
            statuses = {str(r["code"]): r["status"] for r in results if r.get("code")}
        else:
            results = [
                {
                    "code": check.get("code"),
                    "status": check.get("status"),
                    "reason": check.get("reason"),
                    "gap": check.get("gap"),
                    "hit_dates": check.get("hit_dates") or [],
                }
            ]
            statuses = (
                {str(check["code"]): check.get("status")} if check.get("code") else {}
            )
        summary.append(
            {
                "item_id": check["item_id"],
                "check": check["check"],
                "params": check["params"],
                "statuses": statuses,
                "results": results,
                "gap": check.get("gap"),
            }
        )
    return {
        "agent_id": str(agent_id),
        "scene": scene,
        "automatic": automatic,
        "trigger": trigger or ("automatic" if automatic else "manual"),
        "codes": list(preparation.get("codes") or ()),
        "reminder_count": len(preparation.get("reminders") or ()),
        "item_ids": list(
            dict.fromkeys(
                str(item_id)
                for item_id in (
                    preparation.get("item_ids")
                    or [
                        *(
                            r.get("item_id")
                            for r in preparation.get("reminders_detail") or []
                        ),
                        *(
                            c.get("item_id")
                            for c in preparation.get("checks") or []
                            if c.get("item_id")
                        ),
                    ]
                )
                if item_id
            )
        ),
        "checks": summary,
        "error": preparation.get("error"),
    }
