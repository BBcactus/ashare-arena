"""agent 活动流：把「被谁唤醒、做了什么、留下什么」拼成一条时间线给 owner 看。

对话页的右边那一栏就是它——owner 不该只看到聊天气泡，还要看到 agent 在盘中被什么事件叫醒、
醒来后记了什么笔记、计划怎么变的。这里只做**读取聚合**，不产生任何副作用。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_cn

MAX_ACTIVITY_ITEMS = 200


@dataclass(slots=True)
class GetActivity:
    """按时间倒序合并：唤醒运行账 + 笔记 + 计划 + 议程。"""

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(self, agent_id: int, limit: int = 50) -> ToolResult:
        limit = max(1, min(limit, MAX_ACTIVITY_ITEMS))
        items: list[dict[str, Any]] = []

        for run in await self.events.list_runs(agent_id, limit=limit):
            items.append(
                {
                    "kind": "wake",
                    "at": (to_cn(run.started_at) if run.started_at else now_cn()).isoformat(),
                    "title": f"被唤醒 · {run.session_id}",
                    "detail": {
                        "session_id": run.session_id,
                        "state": run.state,
                        "outcome": run.outcome,
                        "origin": run.origin,
                        "access": run.access,
                        "ended_at": to_cn(run.ended_at).isoformat() if run.ended_at else None,
                    },
                }
            )

        for note in await self.agents.list_notes(agent_id=agent_id, limit=limit):
            items.append(
                {
                    "kind": "note",
                    "at": to_cn(note.created_at).isoformat(),
                    "title": f"记笔记 · {note.subject}",
                    "detail": {"claim": note.claim, "confidence": str(note.confidence)},
                }
            )

        for plan in await self.agents.list_plans(agent_id=agent_id, limit=limit):
            items.append(
                {
                    "kind": "plan",
                    "at": to_cn(plan.updated_at or plan.created_at).isoformat(),
                    "title": f"计划 {plan.plan_id} · {plan.status.value}",
                    "detail": {"thesis": plan.thesis, "triggers": plan.triggers},
                }
            )

        for agenda in await self.agents.list_agenda(
            agent_id=agent_id, status=None, limit=limit
        ):
            items.append(
                {
                    "kind": "agenda",
                    "at": to_cn(agenda.due_at).isoformat(),
                    "title": f"议程 · {agenda.question}",
                    "detail": {"status": agenda.status.value, "priority": agenda.priority},
                }
            )

        items.sort(key=lambda item: item["at"], reverse=True)
        return ok(
            {"items": items[:limit], "count": min(len(items), limit)},
            evidence="run_record + note + plan + agenda_item",
            as_of=now_cn(),
        )

