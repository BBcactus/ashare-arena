"""「我的 agent」四个只读视图的用例：事件 / 行动 / 日记 / 记忆（`docs/my-agent.md` §3、§7）。

一个 owner 想看的四件事，拆成四个视角而不是一条大杂烩：

| 视角 | 回答 | 数据来源 |
|---|---|---|
| 事件 | 它被什么**打扰**（下单成交、风控拦截、比赛状态、owner 指令） | `event` |
| 行动 | 它每一轮**干了什么**（为什么醒、跑了多久、这一轮留下什么判断） | `run_record` + `note/plan/agenda` |
| 日记 | 它**写下的判断**（可翻页的笔记） | `note` |
| 记忆 | 它**现在记得什么**（立场 + 看板 + 未结议程 + 活着的计划） | `desk/agenda_item/plan/note` |

全部只读：这里不产生副作用，不补默认值，拿不到就是空列表（`gap` 由路由层决定是否给）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.agent.application.activity import category_filter, event_item
from app.agent.application.history import EVIDENCE as HISTORY_EVIDENCE
from app.agent.application.history import run_item
from app.agent.application.plan_history import load_plan_history
from app.agent.application.workspace import GetDesk
from app.agent.domain.feed import ActionEntry, AgentActionPort, AgentEventPort, SkipEntry
from app.agent.domain.history import HistoryEntry, HistoryKind
from app.agent.domain.models import AgendaStatus, PlanStatus
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, attach_pagination, clamp
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_beijing_iso, to_cn

EVIDENCE_ACTION = "run_record + note/plan/agenda（按运行时间窗归属）"
EVIDENCE_NOTE = "note（时间倒序）"
EVIDENCE_MEMORY = "desk + plan + agenda_item + note"

#: 「记忆」快照里各段的条数上限：这是一屏速览，不是全量列表（全量走 events/notes/plan 工具）
MEMORY_PLAN_LIMIT = 10
MEMORY_AGENDA_LIMIT = 10

#: 还算「活着」的计划：已执行/已失效/已过期的不算记忆，是历史
OPEN_PLAN_STATUSES = (PlanStatus.DRAFT, PlanStatus.ACTIVE, PlanStatus.TRIGGERED)

#: 动态流里「未叫醒」段最多带多少条：一屏流水的补片，不是完整订阅历史
SKIP_LIMIT = 20


def skip_item(entry: SkipEntry) -> dict[str, Any]:
    """一行「未叫醒」：事件事实 + 落表原因。措辞与事件中心同一套（`delivery.gate.reason`）。"""
    item = event_item(entry.event)
    return {
        "event_id": entry.event.id,
        "type": entry.event.type,
        "title": item["title"],
        "severity": entry.event.severity,
        "subject": {"type": entry.event.subject_type, "id": entry.event.subject_id},
        "as_of": to_beijing_iso(entry.event.as_of),
        "reason": entry.reason,
    }


def action_item(entry: ActionEntry) -> dict[str, Any]:
    """一轮行动：基础字段与历史时间线里的 run 条目同构，额外带上这一轮的产出。"""
    item = run_item(
        HistoryEntry(
            kind=HistoryKind.RUN,
            at=entry.run.started_at,
            run=entry.run,
            trigger=entry.trigger,
        )
    )
    item["outputs"] = [
        {
            "kind": output["kind"],
            "id": output["id"],
            "title": output["title"],
            "at": to_cn(output["at"]).isoformat(),
        }
        for output in entry.outputs
    ]
    item["output_count"] = len(item["outputs"])
    return item


@dataclass(slots=True)
class ListAgentEvents:
    """`GET /my/agents/{id}/events`：只要事件，可按 `category` 过滤。"""

    events: AgentEventPort

    async def execute(
        self,
        agent_id: UUID,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str | None = None,
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        include, exclude = category_filter(category)
        records, total = await self.events.page_events(
            agent_id,
            offset=(safe_page - 1) * safe_size,
            limit=safe_size,
            type_prefixes=include,
            exclude_prefixes=exclude,
        )
        fact = attach_pagination(
            {
                "items": [event_item(record) for record in records],
                "count": total,
                "category": category or None,
            },
            key="items",
            page=safe_page,
            page_size=safe_size,
            total=total,
        )
        return ok(fact, evidence=HISTORY_EVIDENCE, as_of=now_cn())


@dataclass(slots=True)
class ListAgentActions:
    """`GET /my/agents/{id}/actions`：每轮唤醒的原因、耗时、产出。"""

    actions: AgentActionPort

    async def execute(
        self, agent_id: UUID, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        entries, total = await self.actions.page_actions(
            agent_id, offset=(safe_page - 1) * safe_size, limit=safe_size
        )
        # 未叫醒段只跟着首页走：翻历史时它没有「页」的概念，重挂一遍会重复
        skips = (
            await self.actions.page_skips(agent_id, limit=SKIP_LIMIT)
            if safe_page == 1
            else []
        )
        fact = attach_pagination(
            {
                "items": [action_item(entry) for entry in entries],
                "count": total,
                "skips": [skip_item(entry) for entry in skips],
            },
            key="items",
            page=safe_page,
            page_size=safe_size,
            total=total,
        )
        return ok(fact, evidence=EVIDENCE_ACTION, as_of=now_cn())


def note_item(note) -> dict[str, Any]:
    """一条笔记 = 一条日记。字段与 `ListNotes` 工具保持一致，前端只认一份形态。"""
    return {
        "note_id": note.id,
        "subject": note.subject,
        "claim": note.claim,
        "evidence": note.evidence,
        "confidence": note.confidence,
        "as_of": to_cn(note.as_of).isoformat(),
        "created_at": to_cn(note.created_at).isoformat(),
    }


@dataclass(slots=True)
class ListAgentNotes:
    """`GET /my/agents/{id}/notes`：日记（笔记）分页，时间倒序。"""

    agents: AgentRepositoryPort

    async def execute(
        self, agent_id: UUID, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        notes, total = await self.agents.page_notes(
            agent_id, offset=(safe_page - 1) * safe_size, limit=safe_size
        )
        fact = attach_pagination(
            {"items": [note_item(note) for note in notes], "count": total},
            key="items",
            page=safe_page,
            page_size=safe_size,
            total=total,
        )
        return ok(fact, evidence=EVIDENCE_NOTE, as_of=now_cn())


@dataclass(slots=True)
class GetAgentMemory:
    """`GET /my/agents/{id}/memory`：它现在「记得」什么——不是历史，是当前快照。

    未结议程（`due` 先、`pending` 后）排在最前，**最近收尾的议程**用 `done` 收在最后：
    owner 要看的是闭环——一件惦记的事做完了、结论是什么，而不是只剩「计划」没有「结果」。
    已执行/已失效的计划仍然是历史，不进快照。

    完成时间说明：`agenda_item` 没有 `done_at` 列（本片不加迁移），所以 `completed_at`
    取收尾时挂的结论 note 的 `created_at`；没写结论的 done 议程 `completed_at` 为 `None`。

    计数说明：`agenda` 列表按 `MEMORY_AGENDA_LIMIT` 截断（done 由仓储按收尾时间倒排），
    `agenda_totals` 是独立 `count(*)` 的全量数——前端「已收尾」用它，不要拿列表长度当总数。
    """

    agents: AgentRepositoryPort
    #: 有 events 才把状态变更关联到唤醒轮次（执行过程）；没有只给 session_id
    events: EventStorePort | None = None

    async def execute(self, agent_id: UUID) -> ToolResult:
        # 没建过 desk 的 agent 也要能看（复用 GetDesk 的空 desk 口径，不在这里再定一份）
        desk = await GetDesk(self.agents).execute(agent_id)
        plans = await self.agents.list_plans(
            agent_id=agent_id, limit=MEMORY_PLAN_LIMIT * 5
        )
        open_plans = [plan for plan in plans if plan.status in OPEN_PLAN_STATUSES][
            :MEMORY_PLAN_LIMIT
        ]
        due_agenda = await self.agents.list_agenda(
            agent_id=agent_id, status=AgendaStatus.DUE, limit=MEMORY_AGENDA_LIMIT
        )
        pending_agenda = await self.agents.list_agenda(
            agent_id=agent_id, status=AgendaStatus.PENDING, limit=MEMORY_AGENDA_LIMIT
        )
        done_agenda = await self.agents.list_agenda(
            agent_id=agent_id, status=AgendaStatus.DONE, limit=MEMORY_AGENDA_LIMIT
        )
        # 计数走独立 count(*)：列表被 MEMORY_AGENDA_LIMIT 截断，长度不是总数
        open_total = await self.agents.count_pending_agenda(agent_id)
        closed_total = await self.agents.count_agenda(
            agent_id=agent_id, status=AgendaStatus.DONE
        )
        agenda_notes: dict[int, Any] = {}
        for item in done_agenda:
            note_id = item.result_note_id
            if note_id is not None and note_id not in agenda_notes:
                agenda_notes[note_id] = await self.agents.get_note(note_id)
        note_count = await self.agents.count_notes(agent_id)
        history = await load_plan_history(
            self.agents,
            agent_id=agent_id,
            plan_ids=[plan.plan_id for plan in open_plans],
            events=self.events,
        )

        def agenda_entry(item, note) -> dict[str, Any]:
            created_at = (
                to_cn(note.created_at).isoformat()
                if note is not None and note.created_at
                else None
            )
            return {
                "agenda_id": item.id,
                "kind": item.kind,
                "question": item.question,
                "due_at": to_cn(item.due_at).isoformat() if item.due_at else None,
                "status": item.status,
                "result_note_id": item.result_note_id,
                "result": (
                    None
                    if note is None
                    else {
                        "note_id": note.id,
                        "claim": note.claim,
                        "created_at": created_at,
                    }
                ),
                "completed_at": created_at,
            }

        def done_sort_key(item) -> str:
            # 有结论按结论时间，没结论按到期时间；拿不到就排最后。用 ISO 串比较，
            # 避免 SQL 取回的 naive 时间与带时区的 note 时间直接相减报错。
            note = agenda_notes.get(item.result_note_id)
            at = note.created_at if note is not None else item.due_at
            return to_beijing_iso(at) if at is not None else ""

        agenda = [
            agenda_entry(item, None) for item in due_agenda
        ] + [
            agenda_entry(item, None) for item in pending_agenda
        ] + [
            agenda_entry(item, agenda_notes.get(item.result_note_id))
            for item in sorted(done_agenda, key=done_sort_key, reverse=True)
        ]

        fact = {
            "desk": {
                "thesis": desk.thesis,
                "watchlist": list(desk.watchlist or []),
                "open_questions": list(desk.open_questions or []),
                "constraints": dict(desk.constraints or {}),
                "last_review": desk.last_review.isoformat() if desk.last_review else None,  # date：date 列没有时区概念
                "updated_at": to_cn(desk.updated_at).isoformat() if desk.updated_at else None,
            },
            "plans": [
                {
                    "plan_id": plan.plan_id,
                    "thesis": plan.thesis,
                    "evidence": plan.evidence,
                    "sizing": plan.sizing,
                    "stop": plan.stop,
                    "invalidations": plan.invalidations,
                    "status": plan.status,
                    "expiry": to_beijing_iso(plan.expiry) if plan.expiry else None,
                    "triggers": plan.triggers,
                    "history": history.get(plan.plan_id, []),
                }
                for plan in open_plans
            ],
            "agenda": agenda,
            "agenda_totals": {"open": open_total, "closed": closed_total},
            "notes": {"count": note_count},
        }
        return ok(fact, evidence=EVIDENCE_MEMORY, as_of=now_cn())
