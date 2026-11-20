"""编排领域模型：Desk / Agenda / Note / Plan（`docs/agent-cycle-and-arena.md` §三）。

四张表就是 agent 的「外置大脑」：
- `desk`：当前立场（论点、盯什么、还有什么没想清楚、约束），**会被唤醒时先读**；
- `agenda`：惦记（到点要回答的问题），唤醒的来源之一；
- `note`：判断留痕（append-only，不写等于没判断过）；
- `plan`：待执行的意图（含触发/失效条件），状态机严格。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


class AgendaKind(StrEnum):
    PLAN = "plan"
    RISK = "risk"
    REVIEW = "review"
    RESEARCH = "research"
    OPPORTUNITY = "opportunity"


class AgendaStatus(StrEnum):
    PENDING = "pending"
    DUE = "due"
    DONE = "done"
    DROPPED = "dropped"


class PlanStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    TRIGGERED = "triggered"
    EXECUTED = "executed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"


# 计划状态机：只能沿这张图走，跳步直接拒（`agent-cycle-and-arena.md` §三）
PLAN_TRANSITIONS: dict[PlanStatus, frozenset[PlanStatus]] = {
    PlanStatus.DRAFT: frozenset({PlanStatus.ACTIVE, PlanStatus.INVALIDATED}),
    PlanStatus.ACTIVE: frozenset(
        {PlanStatus.TRIGGERED, PlanStatus.INVALIDATED, PlanStatus.EXPIRED}
    ),
    PlanStatus.TRIGGERED: frozenset(
        {PlanStatus.EXECUTED, PlanStatus.INVALIDATED, PlanStatus.EXPIRED}
    ),
    PlanStatus.EXECUTED: frozenset(),
    PlanStatus.INVALIDATED: frozenset(),
    PlanStatus.EXPIRED: frozenset(),
}

# 议程上限：防 agent 用 agenda 堆积无限唤醒（`agent-cycle-and-arena.md` §五）
MAX_PENDING_AGENDA = 50
# 笔记置信度门槛：写 note 必须带证据，confidence 落在 [0, 1]
MAX_NOTE_CHARS = 2000


@dataclass(frozen=True, slots=True)
class Desk:
    """当前立场。唤醒时第一眼读它，判断结束写回它。"""

    agent_id: int
    thesis: str
    watchlist: list[str]
    open_questions: list[str]
    constraints: dict
    last_review: date | None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AgendaItem:
    id: int
    agent_id: int
    kind: AgendaKind
    question: str
    due_at: datetime
    priority: int
    status: AgendaStatus
    created_by: str
    result_note_id: int | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Note:
    id: int
    agent_id: int
    subject: str
    claim: str
    evidence: str
    confidence: float
    as_of: datetime
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    plan_id: str
    agent_id: int
    thesis: str
    evidence: str
    triggers: dict
    sizing: dict
    stop: dict
    invalidations: list
    expiry: datetime | None
    status: PlanStatus
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def can_transition_to(self, target: PlanStatus) -> bool:
        return target in PLAN_TRANSITIONS[self.status]
