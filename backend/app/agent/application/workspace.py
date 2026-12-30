"""编排领域用例：desk / agenda / note / plan（`docs/agent-cycle-and-arena.md`）。

这些是 agent「记」和「排」的那半边循环。规则只有一条：**写出去的判断必须可被复查**
——note 要带证据和置信度，plan 要带失效条件，agenda 要带到点时间。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from app.agent.application.plan_history import load_plan_history
from app.agent.domain.agenda_origin import (
    is_owner_origin,
    owner_origin,
)
from app.agent.domain.agenda_origin import (
    owner_user_id as owner_id_of,
)
from app.agent.domain.models import (
    MAX_NOTE_CHARS,
    MAX_PENDING_AGENDA,
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    Desk,
    Note,
    Plan,
    PlanStatus,
)
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso, to_cn

# 议程最远可排 30 天（防 agent 排到天荒地老）
MAX_AGENDA_HORIZON_DAYS = 30
# 计划默认有效期 5 个交易日（按自然日粗算，节假日由 expiry 显式覆盖）
DEFAULT_PLAN_TTL_DAYS = 5


@dataclass(slots=True)
class GetDesk:
    """唤醒第一眼：读不到就返回空 desk（不报错，agent 照常开工）。"""

    repo: AgentRepositoryPort

    async def execute(self, agent_id: UUID) -> Desk:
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
        agent_id: UUID,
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
        agent_id: UUID,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        now: datetime | None = None,
    ) -> dict:
        # 兜底：REST 入口已用 `AwareDateTime` 规范化，但用例也可能被调度器/测试直接调用，
        # 不能让 naive due_at 在这里和 aware now 比较（`TypeError` → 500）。naive 一律按
        # 上海墙上时间解释（`to_cn` 的唯一 naive 约定，见 docs/time-semantics.md）。
        now = to_cn(now or now_utc())
        due_at = to_cn(due_at)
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


#: owner 留给 agent 的标题上限（一行放得下，日历格子里也塞得进）
MAX_OWNER_TITLE_CHARS = 40
#: owner 留给 agent 的正文上限（唤醒 payload 会整段带给 agent，别把事件撑爆）
MAX_OWNER_BODY_CHARS = 2000
#: owner 侧 due_at 允许的偏移：北京时间与 UTC 两种，别的偏移一律拒（避免前端猜时区）
OWNER_DUE_OFFSETS = (timedelta(0), timedelta(hours=8))


def owner_due_at(due_at: datetime, *, now: datetime) -> datetime:
    """校验 owner 留的时点：必须带时区、只认 +08:00 / UTC、必须落在未来 30 天内。

    时区是**写路径**的事：库里存 timestamptz，展示统一走 `to_beijing_iso`。放进来是为
    了在入口就把「naive 或 +09:00」挡掉——否则同一条提醒会因为调用方时区不同而在错的
    时刻叫醒 agent。
    """
    offset = due_at.utcoffset() if due_at.tzinfo is not None else None
    if offset is None:
        raise InvalidArgument(
            "due_at 必须带时区（+08:00 或 UTC）",
            detail={"due_at": due_at.isoformat(), "allowed_offsets": ["+08:00", "+00:00"]},
        )
    if offset not in OWNER_DUE_OFFSETS:
        raise InvalidArgument(
            "due_at 只接受 +08:00 或 UTC 偏移",
            detail={"offset": offset.total_seconds() // 60},
        )
    if due_at <= now:
        raise InvalidArgument("due_at 必须晚于当前时间")
    if due_at > now + timedelta(days=MAX_AGENDA_HORIZON_DAYS):
        raise InvalidArgument(f"due_at 最远 {MAX_AGENDA_HORIZON_DAYS} 天")
    return due_at


@dataclass(slots=True)
class AddOwnerAgenda:
    """owner 在日历上给 agent 留一件事：到点由调度器**真实叫醒**它。

    与 agent 自己排的议程同一张表、同一套派发（普通议程 → `agent.agenda_due`），只有
    三处不同：
    - `created_by=owner:{user_id}`（`wake=false` 再带 `;nowake`）：读侧据此标
      `kind=owner_agenda`，写侧据此判「只能删/改自己留的」；
    - 多一列 `body` 正文，到点随唤醒 payload 整段交给 agent（提示词里能看到全文）；
    - **不占** `MAX_PENDING_AGENDA` 配额：那 50 条是给 agent 自激设的上限，不该让人
      因为 agent 把议程刷满就留不下一句话。人留言的代价只是一次唤醒，可控。
    """

    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID,
        title: str,
        body: str | None = None,
        due_at: datetime,
        wake: bool = True,
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        title = (title or "").strip()
        if not title:
            raise InvalidArgument("title 必填")
        if len(title) > MAX_OWNER_TITLE_CHARS:
            raise InvalidArgument(f"title 最多 {MAX_OWNER_TITLE_CHARS} 字")
        text = (body or "").strip() or None
        if text is not None and len(text) > MAX_OWNER_BODY_CHARS:
            raise InvalidArgument(f"body 最多 {MAX_OWNER_BODY_CHARS} 字")
        due_at = owner_due_at(due_at, now=now)
        created_by = owner_origin(owner_user_id, wake=wake)

        # 幂等：同一个人对同一个 agent 留的同标题同时点，只留一条。重复提交（双击、
        # 前端重试、多个标签页）不该变成两次唤醒。
        existing = await self._find_same(agent_id, created_by, title, due_at)
        if existing is not None:
            return self._fact(existing, wake=wake, created=False)

        item = await self.repo.create_agenda(
            agent_id=agent_id,
            kind=AgendaKind.PLAN,
            question=title,
            due_at=due_at,
            priority=2,
            created_by=created_by,
            body=text,
        )
        await self.repo.commit()
        return self._fact(item, wake=wake, created=True)

    def _fact(self, item: AgendaItem, *, wake: bool, created: bool) -> dict:
        return {
            "agenda_id": item.id,
            "title": item.question,
            "body": item.body,
            "due_at": to_beijing_iso(item.due_at),
            "wake": wake,
            "created_by": item.created_by,
            "status": item.status.value,
            "created": created,
        }

    async def _find_same(
        self, agent_id: UUID, created_by: str, title: str, due_at: datetime
    ) -> AgendaItem | None:
        """同一 owner / 同一 agent / 同一时点 / 同一标题的未结事项。"""
        for item in await self.repo.list_agenda(agent_id=agent_id, limit=200):
            if (
                item.created_by == created_by
                and item.question == title
                and item.due_at == due_at
                and item.status in (AgendaStatus.PENDING, AgendaStatus.DUE)
            ):
                return item
        return None


@dataclass(slots=True)
class DeleteOwnerAgenda:
    """owner 撤掉自己在日历上留的事项。

    口径：**人只能撤人自己留的**。agent 自己排的议程是它的记忆与判断（还有它自己的
    配额），owner 能看、能收尾（`/agenda/{id}/done`），但不能替它删——那等于删掉它做过的
    决定。所以非 owner 来源一律 403（不是 404：这条确实在**你的** agent 名下，只是不归你删）。
    """

    repo: AgentRepositoryPort

    async def execute(self, *, agent_id: UUID, owner_user_id: UUID, agenda_id: int) -> dict:
        item = await self.repo.get_agenda(agenda_id)
        if item is None or item.agent_id != agent_id:
            raise NotFound("事项不存在", detail={"agenda_id": agenda_id})
        if not is_owner_origin(item.created_by):
            raise Forbidden(
                "只能删除自己在日历上留的事项",
                code="agenda.not_owner_entry",
                detail={"agenda_id": agenda_id, "created_by": item.created_by},
            )
        if owner_id_of(item.created_by) != owner_user_id:  # 防御：别人留的历史数据
            raise NotFound("事项不存在", detail={"agenda_id": agenda_id})
        await self.repo.delete_agenda(agenda_id)
        await self.repo.commit()
        return {"agenda_id": agenda_id, "title": item.question, "deleted": True}


@dataclass(slots=True)
class ListAgenda:
    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_closed: bool = True,
        compact: bool = False,
    ) -> list[dict]:
        # 未指定 status 且不需要已关闭项时，过滤掉 done/dropped 后再分页。
        # 仓储的 list_agenda 仍只按单一 status 查询，这里取上限 200 再本地过滤，避免
        # 让 agent 为看「还有没有待办」被迫把几十条已关闭记录全量拉回来。
        fetch = 200 if (status is None and not include_closed) else min(200, offset + limit)
        items = await self.repo.list_agenda(agent_id=agent_id, status=status, limit=fetch)
        if status is None and not include_closed:
            items = [i for i in items if i.status.value in ("pending", "due")]
        else:
            items = items[offset:]
        items = items[:limit]
        out: list[dict] = []
        for i in items:
            if compact:
                if i.status.value in ("done", "dropped"):
                    out.append({
                        "agenda_id": i.id,
                        "kind": i.kind.value,
                        "question": i.question[:120] + ("…" if len(i.question) > 120 else ""),
                        "due_at": to_beijing_iso(i.due_at),
                        "status": i.status.value,
                        "result_note_id": i.result_note_id,
                    })
                else:
                    out.append({
                        "agenda_id": i.id,
                        "kind": i.kind.value,
                        "question": i.question[:120] + ("…" if len(i.question) > 120 else ""),
                        "due_at": to_beijing_iso(i.due_at),
                        "priority": i.priority,
                        "status": i.status.value,
                        "overdue": bool(i.overdue_reminder_count),
                    })
                continue
            out.append({
                "agenda_id": i.id,
                "kind": i.kind.value,
                "question": i.question,
                "due_at": to_beijing_iso(i.due_at),
                "priority": i.priority,
                "status": i.status.value,
                "result_note_id": i.result_note_id,
                "overdue_reminder_count": i.overdue_reminder_count,
                "last_overdue_reminded_at": (
                    to_beijing_iso(i.last_overdue_reminded_at)
                    if i.last_overdue_reminded_at is not None
                    else None
                ),
            })
        return out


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

    派发口径：首轮 `agent.agenda_due` 的 dedupe_key 是 `agenda_due:{agenda_id}`，每条议程只
    首派一次；到点未收尾时由 `RemindOverdueAgenda` 按宽限/间隔/上限补发逾期提醒（同样
    `agent.agenda_due`，payload 带 `overdue=true`，dedupe 按提醒序号）。收尾后 status 不再是
    `due`，扫描不再命中，也就不会再被同一条议程叫醒。
    """

    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: UUID, agenda_id: int, result_note_id: int | None = None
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

    async def execute(self, *, agent_id: UUID, agenda_id: int) -> dict:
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
        agent_id: UUID,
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
        self, *, agent_id: UUID, subject: str | None = None, limit: int = 50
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
        agent_id: UUID,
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
        agent_id: UUID,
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
        previous_status = plan.status.value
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
            # 路由据此判断这次调用是否真的改了状态，只有真变更才落一条历史
            "previous_status": previous_status,
            "updated_fields": sorted(fields),
        }


@dataclass(slots=True)
class ListPlans:
    repo: AgentRepositoryPort
    #: 不给 events 就只返回当前字段（老调用/单测口径不变）；给了才回查 run 拼执行过程
    events: EventStorePort | None = None

    async def execute(
        self, *, agent_id: UUID, status: PlanStatus | str | None = None, limit: int = 50
    ) -> list[dict]:
        plans: list[Plan] = await self.repo.list_plans(
            agent_id=agent_id, status=status, limit=limit
        )
        history = await load_plan_history(
            self.repo,
            agent_id=agent_id,
            plan_ids=[p.plan_id for p in plans],
            events=self.events,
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
                "history": history.get(p.plan_id, []),
            }
            for p in plans
        ]
