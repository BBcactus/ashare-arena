"""编排领域用例：desk / agenda / note / plan（`docs/agent-cycle-and-arena.md`）。

这些是 agent「记」和「排」的那半边循环。规则只有一条：**写出去的判断必须可被复查**
——note 要带证据和置信度，plan 要带失效条件，agenda 要带到点时间。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.agent.domain.models import (
    MAX_NOTE_CHARS,
    MAX_PENDING_AGENDA,
    AgendaKind,
    AgendaStatus,
    Desk,
    Note,
    Plan,
    PlanStatus,
)
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

# 议程最远可排 30 天（防 agent 排到天荒地老）
MAX_AGENDA_HORIZON_DAYS = 30
# 计划默认有效期 5 个交易日（按自然日粗算，节假日由 expiry 显式覆盖）
DEFAULT_PLAN_TTL_DAYS = 5


@dataclass(slots=True)
class GetDesk:
    """唤醒第一眼：读不到就返回空 desk（不报错，agent 照常开工）。"""

    repo: AgentRepositoryPort

    async def execute(self, agent_id: int) -> Desk:
        desk = await self.repo.get_desk(agent_id)
        if desk is not None:
            return desk
        return Desk(
            agent_id=agent_id,
            thesis="",
            watchlist=[],
            open_questions=[],
            constraints={},
            last_review=None,
        )


@dataclass(slots=True)
class SetDesk:
    """部分更新当前立场（只改传了的字段）。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        thesis: str | None = None,
        watchlist: list[str] | None = None,
        open_questions: list[str] | None = None,
        constraints: dict | None = None,
        last_review: date | None = None,
    ) -> Desk:
        if thesis is not None and len(thesis) > 2000:
            raise InvalidArgument("thesis 超过 2000 字")
        if watchlist is not None:
            watchlist = [str(c).strip() for c in watchlist if str(c).strip()]
            if len(watchlist) > 100:
                raise InvalidArgument("watchlist 最多 100 只")
        desk = await self.repo.upsert_desk(
            agent_id=agent_id,
            thesis=thesis,
            watchlist=watchlist,
            open_questions=open_questions,
            constraints=constraints,
            last_review=last_review,
        )
        await self.repo.commit()
        return desk


@dataclass(slots=True)
class AddAgenda:
    """排一件「惦记的事」：到点自动转 due 并投 `agent.agenda_due`。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        if not question.strip():
            raise InvalidArgument("agenda question 必填")
        if due_at <= now:
            raise InvalidArgument("due_at 必须晚于当前时间")
        if due_at > now + timedelta(days=MAX_AGENDA_HORIZON_DAYS):
            raise InvalidArgument(f"due_at 最远 {MAX_AGENDA_HORIZON_DAYS} 天")
        if not 0 <= priority <= 2:
            raise InvalidArgument("priority 只能是 0/1/2")
        pending = await self.repo.count_pending_agenda(agent_id)
        if pending >= MAX_PENDING_AGENDA:
            raise Conflict(
                f"议程已满 {MAX_PENDING_AGENDA} 条，先处理或丢弃旧的",
                detail={"pending": pending},
            )
        item = await self.repo.create_agenda(
            agent_id=agent_id,
            kind=kind,
            question=question.strip(),
            due_at=due_at,
            priority=priority,
            created_by=created_by,
        )
        await self.repo.commit()
        return {
            "agenda_id": item.id,
            "kind": item.kind.value,
            "question": item.question,
            "due_at": to_beijing_iso(item.due_at),
            "priority": item.priority,
            "status": item.status.value,
        }


@dataclass(slots=True)
class ListAgenda:
    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: int, status: AgendaStatus | str | None = None, limit: int = 50
    ) -> list[dict]:
        items = await self.repo.list_agenda(agent_id=agent_id, status=status, limit=limit)
        return [
            {
                "agenda_id": i.id,
                "kind": i.kind.value,
                "question": i.question,
                "due_at": to_beijing_iso(i.due_at),
                "priority": i.priority,
                "status": i.status.value,
                "result_note_id": i.result_note_id,
            }
            for i in items
        ]


@dataclass(slots=True)
class CloseAgenda:
    """议程收尾：把一件惦记的事标成 `done`，可以附一条自己写过的结论 note。

    - **归属**：别人的议程一律 `NotFound`（不用 Forbidden，不泄露存在性）。
    - **幂等**：已经 `done` 的重复调用返回 `{"changed": False}`，不覆盖原结论；
      客户端重试、agent 连调两次都不会把已写的 `result_note_id` 洗掉。
    - **流转**：只允许 `pending` / `due` → `done`。`dropped` 是「决定不做」，
      语义不同（不需要结论），走 `DropAgenda`。
    - **结论**：`result_note_id` 必须是**同一个 agent** 写过的 note——收尾要挂可复查的判断，
      挂别人的 note 等于伪造记忆。

    派发口径（有意为之）：`agent.agenda_due` 的 dedupe_key 是 `agenda_due:{agenda_id}`
    （`app/agent/application/wake.py`），所以同一条议程一辈子只会派发一次唤醒。
    收尾后不该再被同一条议程叫醒；没做的也只叫一次，剩下的靠 agent 自己记在 desk/agenda 里。
    """

    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: int, agenda_id: int, result_note_id: int | None = None
    ) -> dict:
        item = await self.repo.get_agenda(agenda_id)
        if item is None or item.agent_id != agent_id:
            raise NotFound("议程不存在", detail={"agenda_id": agenda_id})
        if item.status == AgendaStatus.DONE:
            return {
                "agenda_id": agenda_id,
                "status": AgendaStatus.DONE.value,
                "result_note_id": item.result_note_id,
                "changed": False,
            }
        if item.status not in (AgendaStatus.PENDING, AgendaStatus.DUE):
            raise Conflict(
                f"议程当前是 {item.status.value}，不能收尾",
                detail={"agenda_id": agenda_id, "status": item.status.value},
            )
        if result_note_id is not None:
            note = await self.repo.get_note(result_note_id)
            if note is None or note.agent_id != agent_id:
                raise NotFound("笔记不存在", detail={"note_id": result_note_id})
        await self.repo.update_agenda(
            agenda_id, status=AgendaStatus.DONE, result_note_id=result_note_id
        )
        await self.repo.commit()
        return {
            "agenda_id": agenda_id,
            "status": AgendaStatus.DONE.value,
            "result_note_id": result_note_id,
            "changed": True,
        }


@dataclass(slots=True)
class DropAgenda:
    """议程丢弃：决定不做（`dropped`），不需要结论，和 `done` 分开记。

    保留在 `/agenda/{id}/close` 的 `status=dropped` 分支上；MCP 面没暴露这个动作，
    agent 想「不做了」时可以先写一条 note 说明原因再收尾为 done。
    """

    repo: AgentRepositoryPort

    async def execute(self, *, agent_id: int, agenda_id: int) -> dict:
        item = await self.repo.get_agenda(agenda_id)
        if item is None or item.agent_id != agent_id:
            raise NotFound("议程不存在", detail={"agenda_id": agenda_id})
        if item.status == AgendaStatus.DROPPED:
            return {
                "agenda_id": agenda_id,
                "status": AgendaStatus.DROPPED.value,
                "changed": False,
            }
        if item.status not in (AgendaStatus.PENDING, AgendaStatus.DUE):
            raise Conflict(
                f"议程当前是 {item.status.value}，不能丢弃",
                detail={"agenda_id": agenda_id, "status": item.status.value},
            )
        await self.repo.update_agenda(agenda_id, status=AgendaStatus.DROPPED)
        await self.repo.commit()
        return {
            "agenda_id": agenda_id,
            "status": AgendaStatus.DROPPED.value,
            "changed": True,
        }


@dataclass(slots=True)
class WriteNote:
    """写判断：subject + claim + evidence + confidence，append-only。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        subject: str,
        claim: str,
        evidence: str,
        confidence: float,
        as_of: datetime | None = None,
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        if not subject.strip():
            raise InvalidArgument("subject 必填")
        if not claim.strip():
            raise InvalidArgument("claim 必填（你判断了什么）")
        if not evidence.strip():
            raise InvalidArgument("evidence 必填（凭什么）")
        if not 0.0 <= float(confidence) <= 1.0:
            raise InvalidArgument("confidence 必须落在 [0, 1]")
        if len(claim) > MAX_NOTE_CHARS:
            raise InvalidArgument(f"claim 超过 {MAX_NOTE_CHARS} 字")
        note = await self.repo.create_note(
            agent_id=agent_id,
            subject=subject.strip(),
            claim=claim.strip(),
            evidence=evidence.strip(),
            confidence=float(confidence),
            as_of=as_of or now,
        )
        await self.repo.commit()
        return {
            "note_id": note.id,
            "subject": note.subject,
            "confidence": note.confidence,
            "as_of": to_beijing_iso(note.as_of),
        }


@dataclass(slots=True)
class ListNotes:
    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: int, subject: str | None = None, limit: int = 50
    ) -> list[dict]:
        notes: list[Note] = await self.repo.list_notes(
            agent_id=agent_id, subject=subject, limit=limit
        )
        return [
            {
                "note_id": n.id,
                "subject": n.subject,
                "claim": n.claim,
                "evidence": n.evidence,
                "confidence": n.confidence,
                "as_of": to_beijing_iso(n.as_of),
                "created_at": to_beijing_iso(n.created_at) if n.created_at else None,
            }
            for n in notes
        ]


@dataclass(slots=True)
class CreatePlan:
    """建计划：五段式（thesis/triggers/sizing/stop/invalidations）缺一不可。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        plan_id: str,
        thesis: str,
        triggers: dict,
        sizing: dict,
        stop: dict,
        invalidations: list,
        evidence: str = "",
        expiry: datetime | None = None,
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        if not plan_id.strip():
            raise InvalidArgument("plan_id 必填")
        if not thesis.strip():
            raise InvalidArgument("thesis 必填")
        if not triggers:
            raise InvalidArgument("triggers 必填（什么条件下动手）")
        if not sizing:
            raise InvalidArgument("sizing 必填（买多少）")
        if not stop:
            raise InvalidArgument("stop 必填（止损在哪）")
        if not invalidations:
            raise InvalidArgument("invalidations 必填（什么情况算判断错了）")
        existing = await self.repo.get_plan(plan_id)
        if existing is not None:
            raise Conflict("plan_id 已存在", detail={"plan_id": plan_id})
        plan = await self.repo.create_plan(
            plan_id=plan_id.strip(),
            agent_id=agent_id,
            thesis=thesis.strip(),
            evidence=evidence,
            triggers=triggers,
            sizing=sizing,
            stop=stop,
            invalidations=invalidations,
            expiry=expiry or now + timedelta(days=DEFAULT_PLAN_TTL_DAYS),
            status=PlanStatus.DRAFT,
        )
        await self.repo.commit()
        return {
            "plan_id": plan.plan_id,
            "status": plan.status.value,
            "expiry": to_beijing_iso(plan.expiry) if plan.expiry else None,
        }


@dataclass(slots=True)
class UpdatePlan:
    """改计划：状态机严格，跳步直接拒（draft→active→triggered→executed）。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        plan_id: str,
        status: PlanStatus | str | None = None,
        thesis: str | None = None,
        triggers: dict | None = None,
        sizing: dict | None = None,
        stop: dict | None = None,
        invalidations: list | None = None,
        expiry: datetime | None = None,
    ) -> dict:
        plan = await self.repo.get_plan(plan_id)
        if plan is None or plan.agent_id != agent_id:
            raise NotFound("计划不存在", detail={"plan_id": plan_id})
        fields: dict = {}
        if status is not None:
            target = PlanStatus(status)
            if target != plan.status and not plan.can_transition_to(target):
                raise Conflict(
                    f"计划状态不能从 {plan.status.value} 跳到 {target.value}",
                    detail={"from": plan.status.value, "to": target.value},
                )
            fields["status"] = target.value
        for name, value in (
            ("thesis", thesis),
            ("triggers", triggers),
            ("sizing", sizing),
            ("stop", stop),
            ("invalidations", invalidations),
            ("expiry", expiry),
        ):
            if value is not None:
                fields[name] = value
        updated = await self.repo.update_plan(plan_id, fields)
        await self.repo.commit()
        return {
            "plan_id": plan_id,
            "status": updated.status.value if updated else None,
            "updated_fields": sorted(fields),
        }


@dataclass(slots=True)
class ListPlans:
    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: int, status: PlanStatus | str | None = None, limit: int = 50
    ) -> list[dict]:
        plans: list[Plan] = await self.repo.list_plans(
            agent_id=agent_id, status=status, limit=limit
        )
        return [
            {
                "plan_id": p.plan_id,
                "thesis": p.thesis,
                "status": p.status.value,
                "triggers": p.triggers,
                "sizing": p.sizing,
                "stop": p.stop,
                "invalidations": p.invalidations,
                "expiry": to_beijing_iso(p.expiry) if p.expiry else None,
            }
            for p in plans
        ]
