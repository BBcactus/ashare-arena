"""Calendar projections retain source content without per-entry detail requests."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.agent.application.calendar import entry_item
from app.agent.domain.models import PlanStatusChange
from app.agent.infrastructure.calendar_repository import SqlCalendarRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository

START = datetime(2026, 11, 27, tzinfo=UTC)
END = START + timedelta(days=2)


class Session:
    def __init__(self, *batches):
        self.batches = iter(batches)
        self.queries = []

    async def execute(self, statement):
        self.queries.append(str(statement.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(all=lambda: next(self.batches))


@pytest.mark.parametrize("status,reason", [("invalidated", "逻辑破坏"), ("expired", None)])
async def test_plan_creation_and_expiry_keep_full_content_and_current_reason(monkeypatch, status, reason):
    thesis = "完整计划论点" * 100
    row = SimpleNamespace(
        plan_id="p1", agent_id=1, thesis=thesis, status=status, created_at=START,
        expiry=START + timedelta(days=1), evidence="完整依据", triggers={"price": 10},
        sizing={"shares": 100}, stop={"price": 9}, invalidations=["跌破支撑"],
    )
    history = AsyncMock(return_value=[PlanStatusChange("p1", "active", status, START, reason)])
    monkeypatch.setattr(SqlAgentRepository, "list_plan_status_changes", history)
    entries = await SqlCalendarRepository(Session([row]))._plans([1], START, END, {1: "A"})
    assert len(entries) == 2
    assert entries[1].title != thesis
    for entry in entries:
        payload = entry_item(entry)
        assert payload["body"] == thesis
        assert payload["raw_status"] == status
        assert payload["details"] == {
            "reason": reason, "evidence": "完整依据", "triggers": {"price": 10},
            "sizing": {"shares": 100}, "stop": {"price": 9}, "invalidations": ["跌破支撑"],
        }
    history.assert_awaited_once_with(["p1"])


async def test_note_and_agenda_include_full_body_and_result():
    claim = "日记正文" * 100
    session = Session(
        [SimpleNamespace(id=1, agent_id=1, subject="日记", claim=claim, evidence="事实", created_at=START)],
        [SimpleNamespace(id=2, agent_id=1, question="事项", due_at=START, status="done",
                         created_by="owner:7", body="事项正文", result=claim)],
    )
    repo = SqlCalendarRepository(session)
    note = (await repo._notes([1], START, END, {}))[0]
    agenda = (await repo._agenda([1], START, END, {}))[0]
    assert note.body == claim
    assert note.details["evidence"] == "事实"
    assert agenda.body == "事项正文"
    assert agenda.details["result"] == claim
    assert "note.agent_id = agenda_item.agent_id" in session.queries[-1]


async def test_plan_does_not_attribute_an_old_status_reason_to_current_status(monkeypatch):
    row = SimpleNamespace(
        plan_id="p1", agent_id=1, thesis="计划", status="expired", created_at=START,
        expiry=None, evidence="", triggers={}, sizing={}, stop={}, invalidations=["条件失效"],
    )
    monkeypatch.setattr(
        SqlAgentRepository, "list_plan_status_changes",
        AsyncMock(return_value=[PlanStatusChange("p1", "draft", "active", START, "已确认")]),
    )
    entry = (await SqlCalendarRepository(Session([row]))._plans([1], START, END, {}))[0]
    assert entry.details["reason"] is None
    assert entry.details["invalidations"] == ["条件失效"]


async def test_wake_batches_event_lookup_and_preserves_outcome_origin_and_failure():
    session = Session(
        [SimpleNamespace(id=1, agent_id=1, state="failed", outcome="blocked", origin="scheduler",
                         started_at=START, session_id="wake:9", failure_reason="行情不可用"),
         SimpleNamespace(id=2, agent_id=1, state="ok", outcome="noop", origin="human:7",
                         started_at=START, session_id="chat:2", failure_reason=None)],
        [SimpleNamespace(id=9, type="agent.agenda_due", payload={"question": "检查行情"})],
    )
    entries = await SqlCalendarRepository(session)._wakes([1], START, END, {})
    assert len(session.queries) == 2
    assert entries[0].details["outcome"] == "blocked"
    assert entries[0].details["origin"] == "scheduler"
    assert entries[0].details["reason"] == "行情不可用"
    assert entries[0].details["event_type"] == "agent.agenda_due"
    assert entries[1].details["outcome"] == "noop"
    assert "event_type" not in entries[1].details
