"""「我的 agent」历史数据读用例：把运行账与相关事件合成一条倒序时间线。

只做**读取聚合**，不产生副作用；口径见 `app/agent/domain/history.py`。
分页语义与全局内核一致：`page` 从 1 起，`page_size` 收敛到 1..200，越界页收敛到最后一页。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.agent.application.activity import ActivityCategory, category_of, event_item, related
from app.agent.domain.history import (
    AgentHistoryPort,
    HistoryEntry,
    HistoryKind,
    HistorySummary,
)
from app.shared.events.domain.render import TITLE_MAX, clip, render_wake
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, attach_pagination, clamp
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_cn

EVIDENCE = "run_record + event(subject=agent ∪ wake_queue)"


def _wake_id(session_id: str) -> int | None:
    """`run_record.session_id` 形如 `wake:123`，能解出唤醒 id 就带上（前端可直接跳事件）。"""
    prefix, _, raw = (session_id or "").partition(":")
    if prefix != "wake" or not raw.isdigit():
        return None
    return int(raw)


def run_item(entry: HistoryEntry) -> dict[str, Any]:
    """一条运行记录：什么时候被什么事件叫醒、跑了多久、结果如何。"""
    run = entry.run
    if run is None:  # 仓储契约：kind=run 必带 run；真出现就是 bug，不静默造数
        raise ValueError("history entry kind=run 缺少 run 记录")
    trigger = entry.trigger
    trigger_item = event_item(trigger) if trigger is not None else None
    # 标题不能只写「执行 · acted」：那一轮的**原因**才是 owner 要看的（item 125）
    reason_title = (
        trigger_item["title"]
        if trigger_item is not None
        else render_wake(origin=run.origin, state=run.state, outcome=run.outcome)[0]
    )
    duration_ms = (
        max(0, int((run.ended_at - run.started_at).total_seconds() * 1000))
        if run.ended_at is not None
        else None
    )
    return {
        "kind": HistoryKind.RUN.value,
        "category": (
            str(category_of(trigger.type)) if trigger is not None else ActivityCategory.SYSTEM.value
        ),
        "at": to_cn(run.started_at).isoformat(),
        "title": clip(f"执行 · {reason_title}", TITLE_MAX),
        "detail": {
            "run_id": run.id,
            "wake_id": _wake_id(run.session_id),
            "session_id": run.session_id,
            "state": run.state,
            "outcome": run.outcome,
            "origin": run.origin,
            "access": run.access,
            "token_used": run.token_used,
            # 进行中的累计 token（item 111 / S3）：run 未收尾时 token_used 还是 0，
            # 页面靠它显示「这一轮已经烧了多少」。
            "token_live": run.token_live,
            "started_at": to_cn(run.started_at).isoformat(),
            "ended_at": to_cn(run.ended_at).isoformat() if run.ended_at else None,
            "duration_ms": duration_ms,
            "trigger": trigger.type if trigger is not None else None,
            "trigger_title": trigger_item["title"] if trigger_item is not None else None,
        },
        "event_id": trigger.id if trigger is not None else None,
        "trace_id": (trigger.trace_id or None) if trigger is not None else None,
        "severity": trigger.severity if trigger is not None else None,
        "event_type": trigger.type if trigger is not None else None,
        "subject": (
            {"type": trigger.subject_type, "id": trigger.subject_id}
            if trigger is not None
            else {"type": "agent", "id": str(run.agent_id)}
        ),
        "related": related(trigger.payload) if trigger is not None else [],
    }


@dataclass(slots=True)
class ListAgentHistory:
    """`GET /my/agents/{id}/history` 的用例：分页 + 时间倒序。"""

    history: AgentHistoryPort

    async def execute(
        self, agent_id: UUID, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        entries, total = await self.history.page(
            agent_id, offset=(safe_page - 1) * safe_size, limit=safe_size
        )
        items = [
            run_item(entry) if entry.kind == HistoryKind.RUN else event_item(entry.event)
            for entry in entries
            if entry.kind == HistoryKind.RUN or entry.event is not None
        ]
        fact = attach_pagination(
            {"items": items, "count": total},
            key="items",
            page=safe_page,
            page_size=safe_size,
            total=total,
        )
        return ok(fact, evidence=EVIDENCE, as_of=now_cn())


@dataclass(slots=True)
class GetAgentHistorySummary:
    """详情页头部：历史总条数 + 最近一条时间。"""

    history: AgentHistoryPort

    async def execute(self, agent_id: UUID) -> HistorySummary:
        return await self.history.summary(agent_id)
