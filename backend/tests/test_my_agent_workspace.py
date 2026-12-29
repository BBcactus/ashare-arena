"""「我的 agent」管理 / 事件 / 行动 / 日记 / 记忆：归属隔离 + 分页 + 不伪造。

守住五条口径（`docs/my-agent.md` §3、§7）：
1. **越权写操作 404**：A 改 B 的 agent 状态 → `agent.not_owned`，不是 403，不回显存在性；
2. **未登录 401**：`/my/*` 一律 `auth.missing_token`；
3. **列表只出自己**：分页、事件、行动、日记、记忆都按 owner 过滤后的 agent 取数；
4. **启停用只放 active ↔ paused**：`disabled` 归删除接口，状态用例直接拒；
5. **分页是真 total**：`fact.pagination` 来自后端计数，不做窗口内自欺。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from starlette.requests import Request

from app.agent.application.feed import (
    GetAgentMemory,
    ListAgentActions,
    ListAgentEvents,
    ListAgentNotes,
)
from app.agent.domain.feed import ActionEntry, SkipEntry
from app.agent.domain.models import (
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    Desk,
    Note,
    Plan,
    PlanStatus,
)
from app.identity.api.deps import require_user
from app.identity.application.users import SetMyAgentStatus
from app.identity.domain.models import Agent, AgentStatus, AutoLevel, Mandate
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.kernel.errors import InvalidArgument, NotFound, Unauthorized

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _agent(agent_id: int, owner: int, status: AgentStatus = AgentStatus.ACTIVE) -> Agent:
    return Agent(
        id=agent_id,
        principal_id=100 + agent_id,
        name=f"a{agent_id}",
        role="稳健打板手",
        mandate=Mandate(
            max_position_pct=0.2,  # type: ignore[arg-type]
            max_gross_pct=1.0,  # type: ignore[arg-type]
            max_daily_loss_pct=0.03,  # type: ignore[arg-type]
            max_trades_per_day=5,
        ),
        status=status,
        auto_level=AutoLevel.L2,
        autoexec_enabled=False,
        memory_namespace=f"agent.a{agent_id}",
        owner_user_id=owner,
    )


class FakeIdentityRepo:
    """只实现管理用例用到的方法：按 owner 取 / 按 id 取 / 改状态 / 记账提交。"""

    def __init__(self, agents: list[Agent]) -> None:
        self.agents = agents
        self.committed = False
        self.emitted = []

    async def get_agent_by_owner(
        self, owner_user_id: int, agent_id: int, *, include_deleted: bool = False
    ) -> Agent | None:
        for agent in self.agents:
            if agent.id == agent_id and agent.owner_user_id == owner_user_id:
                if not include_deleted and agent.deleted_at is not None:
                    return None
                return agent
        return None

    async def get_agent(self, agent_id: int) -> Agent | None:
        for agent in self.agents:
            if agent.id == agent_id:
                return agent
        return None

    async def get_agent_for_update(self, agent_id: int) -> Agent | None:
        # 假仓储没有行锁：与 get_agent 同一份数据（真并发用例走真库）。
        return await self.get_agent(agent_id)

    async def set_agent_status(self, agent_id: int, status: str) -> Agent | None:
        agent = await self.get_agent(agent_id)
        if agent is None:
            return None
        updated = _agent(agent.id, agent.owner_user_id or 0, AgentStatus(status))
        self.agents = [updated if item.id == agent_id else item for item in self.agents]
        return updated

    async def emit(self, event) -> bool:
        """派发口径的桩（item 288 片2）：真实现走 `PublishEvent`，这里只记录。"""
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        self.committed = True


# ---------------------------------------------------------------- 管理（写）


async def test_pause_emits_status_event_and_commits():
    repo = FakeIdentityRepo([_agent(1, 1)])
    agent = await SetMyAgentStatus(repo).execute(1, 1, "paused")

    assert agent.status is AgentStatus.PAUSED
    assert repo.committed is True
    assert len(repo.emitted) == 1
    event = repo.emitted[0]
    assert event.type == "agent.status_changed"
    assert event.subject_type == "agent"
    assert event.subject_id == "1"
    assert event.payload["from"] == "active"
    assert event.payload["to"] == "paused"
    assert event.dedupe_key.startswith("agent.status_changed:1:")


async def test_pause_is_idempotent_and_silent():
    repo = FakeIdentityRepo([_agent(1, 1, AgentStatus.PAUSED)])
    agent = await SetMyAgentStatus(repo).execute(1, 1, "paused")

    assert agent.status is AgentStatus.PAUSED
    assert repo.emitted == []  # 重复点「暂停」不重复记账
    assert repo.committed is False


async def test_resume_from_paused():
    repo = FakeIdentityRepo([_agent(1, 1, AgentStatus.PAUSED)])
    agent = await SetMyAgentStatus(repo).execute(1, 1, AgentStatus.ACTIVE)

    assert agent.status is AgentStatus.ACTIVE
    assert repo.emitted[0].payload == {"agent_id": 1, "from": "paused", "to": "active", "target_agent_id": 1}


async def test_disabled_is_rejected_not_implemented_as_pause():
    repo = FakeIdentityRepo([_agent(1, 1)])
    with pytest.raises(InvalidArgument) as exc:
        await SetMyAgentStatus(repo).execute(1, 1, "disabled")
    assert "停用不是删除" in exc.value.message
    assert repo.committed is False


async def test_other_owners_agent_cannot_be_paused():
    """A 对 B 的 agent 做写操作 → 404 `agent.not_owned`（不是 403、不是静默成功）。"""
    repo = FakeIdentityRepo([_agent(1, 1), _agent(2, 2)])
    with pytest.raises(NotFound) as exc:
        await SetMyAgentStatus(repo).execute(1, 2, "paused")
    assert exc.value.code == "agent.not_owned"
    assert exc.value.http_status == 404
    assert repo.committed is False
    assert all(agent.status is AgentStatus.ACTIVE for agent in repo.agents)


async def test_pause_unknown_agent_is_404():
    with pytest.raises(NotFound):
        await SetMyAgentStatus(FakeIdentityRepo([_agent(1, 1)])).execute(1, 99, "paused")


async def test_require_user_without_token_is_401():
    request = Request(
        {"type": "http", "headers": [], "method": "POST", "path": "/api/v1/my/agents/1/status"}
    )
    with pytest.raises(Unauthorized) as exc:
        await require_user(request)
    assert exc.value.code == "auth.missing_token"
    assert exc.value.http_status == 401


# ---------------------------------------------------------------- 事件（读）


def _event(event_id: int, event_type: str, minutes: int) -> EventRecord:
    at = NOW + timedelta(minutes=minutes)
    return EventRecord(
        id=event_id,
        type=event_type,
        severity=1,
        subject_type="agent",
        subject_id="1",
        payload={"code": "600519"},
        dedupe_key=f"k{event_id}",
        origin="event",
        trace_id=f"trace-{event_id}",
        as_of=at,
        created_at=at,
    )


class FakeEventPort:
    def __init__(self, events: list[EventRecord]) -> None:
        self.events = events
        self.calls: list[dict] = []

    async def page_events(
        self,
        agent_id: int,
        *,
        offset: int,
        limit: int,
        type_prefixes=None,
        exclude_prefixes=None,
    ):
        self.calls.append(
            {"type_prefixes": type_prefixes, "exclude_prefixes": exclude_prefixes}
        )
        return self.events[offset : offset + limit], len(self.events)


async def test_events_page_uses_real_total_and_category_prefixes():
    port = FakeEventPort(
        [
            _event(3, "trading.order_filled", 3),
            _event(2, "risk.stop_loss", 2),
            _event(1, "market.limit_up", 1),
        ]
    )
    result = await ListAgentEvents(port).execute(1, page=1, page_size=2, category="trade")

    assert [item["event_id"] for item in result.fact["items"]] == [3, 2]
    assert result.fact["pagination"] == {
        "page": 1,
        "page_size": 2,
        "total": 3,
        "total_pages": 2,
    }
    assert port.calls[0]["type_prefixes"] == ("trading.",)
    assert port.calls[0]["exclude_prefixes"] is None
    assert result.fact["items"][0]["category"] == "trade"
    # 标题落到具体标的（item 125）：这是哪只票的成交，一眼能看出来
    assert result.fact["items"][0]["title"] == "600519 成交"


async def test_events_system_category_excludes_known_prefixes():
    port = FakeEventPort([_event(1, "system.kill_switch", 0)])
    await ListAgentEvents(port).execute(1, category="system")

    assert port.calls[0]["type_prefixes"] is None
    assert "trading." in port.calls[0]["exclude_prefixes"]


async def test_events_unknown_category_is_rejected():
    with pytest.raises(InvalidArgument):
        await ListAgentEvents(FakeEventPort([])).execute(1, category="nonsense")


async def test_events_empty_is_an_empty_page():
    result = await ListAgentEvents(FakeEventPort([])).execute(1)
    assert result.fact["items"] == []
    assert result.fact["pagination"]["total"] == 0


# ---------------------------------------------------------------- 行动（读）


def _run(run_id: int, minutes: int, *, ended: bool = True) -> RunRecord:
    started = NOW + timedelta(minutes=minutes)
    return RunRecord(
        id=run_id,
        agent_id=1,
        session_id=f"wake:{run_id}",
        state="ok",
        outcome="acted",
        token_used=2048,
        started_at=started,
        ended_at=started + timedelta(seconds=8) if ended else None,
        origin="event",
        access="held",
    )


class FakeActionPort:
    def __init__(self, entries: list[ActionEntry], skips: list[SkipEntry] | None = None) -> None:
        self.entries = entries
        self.skips = skips or []

    async def page_actions(self, agent_id: int, *, offset: int, limit: int):
        return self.entries[offset : offset + limit], len(self.entries)

    async def page_skips(self, agent_id: int, *, limit: int):
        return self.skips[:limit]


async def test_actions_carry_trigger_and_outputs():
    trigger = _event(5, "risk.stop_loss", 0)
    entry = ActionEntry(
        run=_run(1, 0),
        trigger=trigger,
        outputs=(
            {"kind": "note", "id": 7, "title": "笔记 · 主线切换", "at": NOW + timedelta(seconds=3)},
        ),
    )
    result = await ListAgentActions(FakeActionPort([entry])).execute(1)

    item = result.fact["items"][0]
    assert item["detail"]["run_id"] == 1
    assert item["detail"]["duration_ms"] == 8000
    assert item["detail"]["trigger"] == "risk.stop_loss"
    assert item["category"] == "risk"
    assert item["output_count"] == 1
    assert item["outputs"][0] == {
        "kind": "note",
        "id": 7,
        "title": "笔记 · 主线切换",
        "at": item["outputs"][0]["at"],
    }
    assert result.fact["pagination"]["total"] == 1


async def test_actions_without_outputs_are_not_padded():
    result = await ListAgentActions(FakeActionPort([ActionEntry(run=_run(1, 0))])).execute(1)
    assert result.fact["items"][0]["outputs"] == []
    assert result.fact["items"][0]["output_count"] == 0


async def test_actions_page_with_real_total():
    entries = [ActionEntry(run=_run(i, -i)) for i in range(5)]
    result = await ListAgentActions(FakeActionPort(entries)).execute(1, page=2, page_size=2)
    assert len(result.fact["items"]) == 2
    assert result.fact["pagination"] == {
        "page": 2,
        "page_size": 2,
        "total": 5,
        "total_pages": 3,
    }


# ------------------------------------------------------- 日记 / 记忆（读）


def _note(note_id: int) -> Note:
    return Note(
        id=note_id,
        agent_id=1,
        subject=f"subject-{note_id}",
        claim="claim",
        evidence="evidence",
        confidence=0.7,
        as_of=NOW,
        created_at=NOW,
    )


def _plan(plan_id: str, status: PlanStatus) -> Plan:
    return Plan(
        plan_id=plan_id,
        agent_id=1,
        thesis=f"thesis-{plan_id}",
        evidence="evidence",
        triggers={"price": 10},
        sizing={"max_pct": 0.2},
        stop={"price": 9},
        invalidations=["跌破支撑"],
        expiry=None,
        status=status,
        created_at=NOW,
        updated_at=NOW,
    )


def _agenda(
    agenda_id: int,
    status: AgendaStatus,
    *,
    result_note_id: int | None = None,
) -> AgendaItem:
    return AgendaItem(
        id=agenda_id,
        agent_id=1,
        kind=AgendaKind.REVIEW,
        question=f"q-{agenda_id}",
        due_at=NOW,
        priority=1,
        status=status,
        created_by="agent",
        result_note_id=result_note_id,
        created_at=NOW,
    )


class FakeWorkspace:
    """只实现日记 / 记忆用到的方法。"""

    def __init__(
        self,
        *,
        notes: list[Note] | None = None,
        plans: list[Plan] | None = None,
        agenda: list[AgendaItem] | None = None,
        desk: Desk | None = None,
    ) -> None:
        self.notes = notes or []
        self.plans = plans or []
        self.agenda = agenda or []
        # 没传就是「这个 agent 还没写过 desk」——真实仓储返回 None，别在假对象里偷偷造一个
        self.desk = desk

    async def page_notes(self, agent_id: int, *, offset: int, limit: int):
        return self.notes[offset : offset + limit], len(self.notes)

    async def count_notes(self, agent_id: int) -> int:
        return len(self.notes)

    async def get_desk(self, agent_id: int) -> Desk | None:
        return self.desk

    async def list_plans(self, *, agent_id: int, status=None, limit: int = 50) -> list[Plan]:
        return self.plans[:limit]

    async def list_agenda(self, *, agent_id: int, status=None, limit: int = 50):
        rows = self.agenda
        if status is not None:
            rows = [item for item in rows if item.status.value == str(status)]
        return rows[:limit]

    async def count_agenda(self, *, agent_id: int, status=None) -> int:
        if status is None:
            return len(self.agenda)
        return sum(1 for item in self.agenda if item.status.value == str(status))

    async def count_pending_agenda(self, agent_id: int) -> int:
        return sum(
            1
            for item in self.agenda
            if item.status in (AgendaStatus.PENDING, AgendaStatus.DUE)
        )

    async def get_note(self, note_id: int):
        return next((note for note in self.notes if note.id == note_id), None)

    async def list_plan_status_changes(self, plan_ids, *, limit_per_plan: int = 50):
        return []


async def test_notes_paginate_newest_first_with_total():
    workspace = FakeWorkspace(notes=[_note(i) for i in range(1, 6)])
    result = await ListAgentNotes(workspace).execute(1, page=2, page_size=2)

    assert [item["note_id"] for item in result.fact["items"]] == [3, 4]
    assert result.fact["pagination"]["total"] == 5
    first = result.fact["items"][0]
    assert first["subject"] == "subject-3"
    assert first["claim"] == "claim"
    assert first["confidence"] == 0.7


async def test_memory_orders_open_agenda_first_then_recent_done_with_result():
    workspace = FakeWorkspace(
        notes=[_note(1), _note(2)],
        plans=[
            _plan("p1", PlanStatus.ACTIVE),
            _plan("p2", PlanStatus.EXECUTED),
            _plan("p3", PlanStatus.TRIGGERED),
        ],
        agenda=[
            _agenda(1, AgendaStatus.PENDING),
            _agenda(2, AgendaStatus.DONE, result_note_id=2),
            _agenda(3, AgendaStatus.DUE),
            _agenda(4, AgendaStatus.DROPPED),
        ],
        desk=Desk(
            agent_id=1,
            thesis="只做主线首板",
            watchlist=["600519"],
            open_questions=["缩量是否延续"],
            constraints={"max_position_pct": 0.2},
            last_review=date(2026, 11, 19),
            updated_at=NOW,
        ),
    )
    result = await GetAgentMemory(workspace).execute(1)
    fact = result.fact

    assert fact["desk"]["thesis"] == "只做主线首板"
    assert fact["desk"]["last_review"] == "2026-11-19"
    assert [plan["plan_id"] for plan in fact["plans"]] == ["p1", "p3"]
    for plan in fact["plans"]:
        assert plan["evidence"] == "evidence"
        assert plan["sizing"] == {"max_pct": 0.2}
        assert plan["stop"] == {"price": 9}
        assert plan["invalidations"] == ["跌破支撑"]
    # due 在前、pending 次之、done 收尾；dropped 是历史，不进记忆快照
    assert [item["agenda_id"] for item in fact["agenda"]] == [3, 1, 2]
    closed = fact["agenda"][2]
    assert closed["status"] == "done"
    assert closed["result_note_id"] == 2
    assert closed["result"]["note_id"] == 2
    assert closed["result"]["claim"] == "claim"
    assert closed["completed_at"] is not None
    assert fact["notes"] == {"count": 2}
    # 计数是独立 count(*)：open = pending+due（dropped 不算），closed 只数 done
    assert fact["agenda_totals"] == {"open": 2, "closed": 1}
    assert result.evidence == "desk + plan + agenda_item + note"


async def test_memory_done_agenda_without_note_has_no_completion_time():
    workspace = FakeWorkspace(agenda=[_agenda(1, AgendaStatus.DONE)])
    fact = (await GetAgentMemory(workspace).execute(1)).fact

    assert fact["agenda"][0]["result"] is None
    assert fact["agenda"][0]["completed_at"] is None


async def test_memory_of_empty_agent_is_empty_not_fake():
    result = await GetAgentMemory(FakeWorkspace()).execute(1)
    assert result.fact["desk"]["thesis"] == ""
    assert result.fact["desk"]["updated_at"] is None
    assert result.fact["plans"] == []
    assert result.fact["agenda"] == []
    assert result.fact["notes"] == {"count": 0}


async def test_actions_carry_skipped_events_only_on_the_first_page():
    skip = SkipEntry(event=_event(9, "market.limit_up", 1), reason="wake_cooldown")
    port = FakeActionPort([ActionEntry(run=_run(1, 0))], [skip])

    first = await ListAgentActions(port).execute(1)
    assert first.fact["skips"] == [
        {
            "event_id": 9,
            "type": "market.limit_up",
            "title": first.fact["skips"][0]["title"],
            "severity": 1,
            "subject": {"type": "agent", "id": "1"},
            "as_of": first.fact["skips"][0]["as_of"],
            "reason": "wake_cooldown",
        }
    ]

    second = await ListAgentActions(port).execute(1, page=2, page_size=1)
    assert second.fact["skips"] == []
