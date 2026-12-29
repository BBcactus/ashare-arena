"""逾期议程提醒闭环（item 583）。

到期未 `agenda_done` 的议程（`status=due`）在宽限期后由 `RemindOverdueAgenda`
再次投递 `agent.agenda_due`：遵守间隔、上限与事件 `dedupe_key` 去重，不每 tick 风暴；
agent 关闭后不再命中；承诺取消/替代或工具撤权时直接收尾，并在需要时补下一次。
全部用注入时钟与内存替身，不连库、不发真实唤醒。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.agent.application.wake import RemindOverdueAgenda
from app.agent.application.workspace import CloseAgenda
from app.agent.domain.commitment import Cadence, Commitment, CommitmentScope
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus
from app.shared.kernel.errors import InvalidArgument
from tests.identity_fixtures import agent_uuid
from tests.test_schedule_events import DUE, NOW, FakeAgentRepo, FakeEventStore

AGENT = agent_uuid(1)


class OverdueAgentRepo(FakeAgentRepo):
    """在调度替身上补逾期查询 / 乐观计数 / 承诺读取。"""

    def __init__(self) -> None:
        super().__init__()
        self.commitments: dict[str, Commitment] = {}
        self.authorized_tools: list[str] = []
        self.ensured: list[dict] = []

    async def list_readonly_tool_names(self, agent_id: UUID) -> list[str]:
        return list(self.authorized_tools)

    async def get_commitment(self, commitment_id: str) -> Commitment | None:
        return self.commitments.get(commitment_id)

    async def overdue_agenda(
        self,
        *,
        due_before: datetime,
        last_reminded_before: datetime,
        max_reminders: int,
        limit: int = 100,
    ) -> list[AgendaItem]:
        rows = [
            item
            for item in self.agenda.values()
            if item.status is AgendaStatus.DUE
            and item.due_at <= due_before
            and item.overdue_reminder_count < max_reminders
            and (
                item.last_overdue_reminded_at is None
                or item.last_overdue_reminded_at <= last_reminded_before
            )
        ]
        rows.sort(key=lambda item: (item.due_at, item.id))
        return rows[:limit]

    async def record_overdue_reminder(
        self,
        agenda_id: int,
        *,
        expected_count: int,
        reminded_at: datetime,
    ) -> bool:
        item = self.agenda.get(agenda_id)
        if (
            item is None
            or item.status is not AgendaStatus.DUE
            or item.overdue_reminder_count != expected_count
        ):
            return False
        self.agenda[agenda_id] = replace(
            item,
            overdue_reminder_count=expected_count + 1,
            last_overdue_reminded_at=reminded_at,
        )
        return True

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
        auto_closed_at: datetime | None = None,
    ) -> None:
        item = self.agenda[agenda_id]
        self.agenda[agenda_id] = replace(
            item,
            status=AgendaStatus(status) if status is not None else item.status,
            result_note_id=item.result_note_id if result_note_id is None else result_note_id,
            auto_closed_at=(
                item.auto_closed_at if auto_closed_at is None else auto_closed_at
            ),
        )

    async def ensure_commitment_agenda(
        self,
        *,
        agent_id: UUID,
        commitment_id: str,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
    ) -> AgendaItem:
        self._seq += 1
        item = AgendaItem(
            id=self._seq,
            agent_id=agent_id,
            kind=AgendaKind(kind),
            question=question,
            due_at=due_at,
            priority=priority,
            status=AgendaStatus.PENDING,
            created_by=created_by,
            created_at=NOW,
            commitment_id=commitment_id,
        )
        self.agenda[item.id] = item
        self.ensured.append(
            {"commitment_id": commitment_id, "due_at": due_at, "created_by": created_by}
        )
        return item


def _add_due(
    repo: OverdueAgentRepo,
    *,
    agent_id: UUID = AGENT,
    due_at: datetime = DUE,
    **overrides: object,
) -> AgendaItem:
    repo._seq += 1
    fields: dict[str, object] = {
        "id": repo._seq,
        "agent_id": agent_id,
        "kind": AgendaKind.PLAN,
        "question": "每周检讨",
        "due_at": due_at,
        "priority": 2,
        "status": AgendaStatus.DUE,
        "created_by": f"agent:{agent_id}",
        "created_at": NOW,
        "trigger_event_id": 1,
        "dispatched_at": due_at,
    }
    fields.update(overrides)
    item = AgendaItem(**fields)  # type: ignore[arg-type]
    repo.agenda[item.id] = item
    return item


def _store() -> FakeEventStore:
    store = FakeEventStore()
    store.subscribe(AGENT, "agent.*")
    return store


async def _remind(
    repo: OverdueAgentRepo,
    store: FakeEventStore,
    *,
    now: datetime,
    **overrides: float,
) -> int:
    kwargs: dict[str, object] = {
        "now": now,
        "grace_seconds": 1800.0,
        "interval_seconds": 3600.0,
        "max_reminders": 2,
    }
    kwargs.update(overrides)
    return await RemindOverdueAgenda(repo, store).execute(**kwargs)


async def test_overdue_reminder_waits_grace_then_repeats_at_interval_and_caps() -> None:
    repo, store = OverdueAgentRepo(), _store()
    item = _add_due(repo)

    # 宽限期内不提醒（边界之前）
    assert await _remind(repo, store, now=DUE + timedelta(seconds=1799)) == 0
    assert store.events == []

    first_at = DUE + timedelta(seconds=1800)
    assert await _remind(repo, store, now=first_at) == 1
    assert len(store.events) == 1
    event = store.events[0]
    assert event.type == "agent.agenda_due"
    assert event.subject_type == "agenda" and event.subject_id == str(item.id)
    assert event.dedupe_key == f"agenda_due:{item.id}:overdue:1"
    assert event.payload["overdue"] is True
    assert event.payload["reminder_count"] == 1
    assert event.payload["original_due_at"] == "2026-11-23T15:30:00+08:00"
    assert event.payload["grace_seconds"] == 1800.0
    assert [wake.agent_id for wake in store.wakes] == [AGENT]
    assert repo.agenda[item.id].overdue_reminder_count == 1
    assert repo.agenda[item.id].last_overdue_reminded_at == first_at

    # 同一时刻重复 tick 不风暴（间隔未到）
    assert await _remind(repo, store, now=first_at + timedelta(seconds=60)) == 0
    assert len(store.events) == 1
    assert len(store.wakes) == 1

    second_at = first_at + timedelta(seconds=3600)
    assert await _remind(repo, store, now=second_at) == 1
    assert [e.dedupe_key for e in store.events] == [
        f"agenda_due:{item.id}:overdue:1",
        f"agenda_due:{item.id}:overdue:2",
    ]
    assert store.events[1].payload["reminder_count"] == 2
    assert store.events[1].payload["grace_seconds"] == 1800.0

    # 达到上限（2 次）后继续过期也不再多发
    assert await _remind(repo, store, now=second_at + timedelta(hours=5)) == 0
    assert len(store.events) == 2
    assert len(store.wakes) == 2


async def test_overdue_agenda_done_closes_loop_stops_further_reminders() -> None:
    repo, store = OverdueAgentRepo(), _store()
    item = _add_due(repo)
    first_at = DUE + timedelta(seconds=1800)
    assert await _remind(repo, store, now=first_at) == 1

    closed = await CloseAgenda(repo).execute(agent_id=AGENT, agenda_id=item.id, result_note_id=None)
    assert closed["changed"] is True
    assert repo.agenda[item.id].status is AgendaStatus.DONE

    assert await _remind(repo, store, now=first_at + timedelta(hours=3)) == 0
    assert len(store.events) == 1


async def test_overdue_reminder_honors_custom_grace_interval_and_limit() -> None:
    repo, store = OverdueAgentRepo(), _store()
    _add_due(repo)
    assert (
        await _remind(
            repo,
            store,
            now=DUE + timedelta(seconds=599),
            grace_seconds=600,
            interval_seconds=120,
            max_reminders=3,
        )
        == 0
    )
    assert (
        await _remind(
            repo,
            store,
            now=DUE + timedelta(seconds=600),
            grace_seconds=600,
            interval_seconds=120,
            max_reminders=3,
        )
        == 1
    )
    assert (
        await _remind(
            repo,
            store,
            now=DUE + timedelta(seconds=720),
            grace_seconds=600,
            interval_seconds=120,
            max_reminders=3,
        )
        == 1
    )
    assert (
        await _remind(
            repo,
            store,
            now=DUE + timedelta(seconds=840),
            grace_seconds=600,
            interval_seconds=120,
            max_reminders=3,
        )
        == 1
    )
    assert (
        await _remind(
            repo,
            store,
            now=DUE + timedelta(seconds=2000),
            grace_seconds=600,
            interval_seconds=120,
            max_reminders=3,
        )
        == 0
    )
    assert len(store.events) == 3


async def test_overdue_reminder_limit_zero_and_negative_args() -> None:
    repo, store = OverdueAgentRepo(), _store()
    _add_due(repo)
    assert await _remind(repo, store, now=DUE + timedelta(hours=2), max_reminders=0) == 0
    assert store.events == []
    with pytest.raises(InvalidArgument):
        await _remind(repo, store, now=DUE + timedelta(hours=2), max_reminders=-1)
    with pytest.raises(InvalidArgument):
        await _remind(repo, store, now=DUE + timedelta(hours=2), grace_seconds=-1)


async def test_muted_overdue_agenda_closes_without_event() -> None:
    repo, store = OverdueAgentRepo(), _store()
    item = _add_due(repo, created_by="owner:00000000-0000-0000-0000-000000000002;nowake")
    assert await _remind(repo, store, now=DUE + timedelta(hours=2)) == 0
    assert repo.agenda[item.id].status is AgendaStatus.DONE
    assert store.events == []


async def test_canceled_commitment_overdue_agenda_closes_silently() -> None:
    repo, store = OverdueAgentRepo(), _store()
    commitment = Commitment(
        commitment_id="cmt-canceled",
        scope=CommitmentScope(owner_user_id=None, agent_id=AGENT, room_id=None),
        due_at=DUE,
        execution_window=timedelta(minutes=30),
        cadence=Cadence.WEEKLY,
        cadence_weekday=1,
        canceled_at=NOW,
        title="每周检讨",
    )
    repo.commitments[commitment.commitment_id] = commitment
    item = _add_due(repo, commitment_id=commitment.commitment_id)
    assert await _remind(repo, store, now=DUE + timedelta(hours=2)) == 0
    assert repo.agenda[item.id].status is AgendaStatus.DONE
    assert repo.ensured == []
    assert store.events == []


async def test_revoked_tools_close_overdue_and_schedule_next_weekly_occurrence() -> None:
    repo, store = OverdueAgentRepo(), _store()
    commitment = Commitment(
        commitment_id="cmt-weekly",
        scope=CommitmentScope(owner_user_id=None, agent_id=AGENT, room_id=None),
        due_at=DUE,  # 2026-11-23 周一 15:30
        execution_window=timedelta(minutes=30),
        cadence=Cadence.WEEKLY,
        cadence_weekday=1,
        required_tools=("market_sentiment",),
        title="每周检讨",
    )
    repo.commitments[commitment.commitment_id] = commitment
    repo.authorized_tools = []  # 工具已撤权
    item = _add_due(repo, commitment_id=commitment.commitment_id)

    assert await _remind(repo, store, now=DUE + timedelta(seconds=1800)) == 0
    assert repo.agenda[item.id].status is AgendaStatus.DONE
    assert store.events == []  # 撤权不发提醒，直接收尾并补下一次
    assert len(repo.ensured) == 1
    assert repo.ensured[0]["commitment_id"] == "cmt-weekly"
    assert repo.ensured[0]["due_at"] == DUE + timedelta(days=7)

    # 工具恢复后若再有逾期（同承诺其它旧行）才正常提醒；新建下一次是 pending 不命中
    repo.authorized_tools = ["market_sentiment"]
    assert await _remind(repo, store, now=DUE + timedelta(days=1)) == 0
    assert store.events == []


async def test_bound_commitment_reminds_within_window_then_stops_at_deadline() -> None:
    """绑定承诺在 due_at + execution_window 内照旧逾期提醒，过截止后停止普通提醒。"""
    repo, store = OverdueAgentRepo(), _store()
    commitment = Commitment(
        commitment_id="cmt-window",
        scope=CommitmentScope(owner_user_id=None, agent_id=AGENT, room_id=None),
        due_at=DUE,
        execution_window=timedelta(hours=2),
        cadence=Cadence.ONCE,
        required_tools=("market_sentiment",),
        title="收盘后复盘一次",
    )
    repo.commitments[commitment.commitment_id] = commitment
    repo.authorized_tools = ["market_sentiment"]
    item = _add_due(repo, commitment_id=commitment.commitment_id)

    # 宽限期到、仍在执行窗内：正常提醒一次
    first_at = DUE + timedelta(seconds=1800)
    assert await _remind(repo, store, now=first_at) == 1
    assert len(store.events) == 1

    # 过了 deadline（due_at + 2h）：不再发普通逾期提醒，议程收尾；后续交给后台核验
    after_deadline = DUE + timedelta(hours=2, seconds=1)
    assert await _remind(repo, store, now=after_deadline) == 0
    assert repo.agenda[item.id].status is AgendaStatus.DONE
    assert len(store.events) == 1
    assert repo.ensured == []  # once 不补下一次

    # 之后继续逾期/再扫也不重发
    assert await _remind(repo, store, now=after_deadline + timedelta(hours=3)) == 0
    assert len(store.events) == 1


async def test_bound_commitment_past_deadline_closes_without_reminder_and_schedules_next() -> None:
    """执行窗短于宽限期时：到截止仍失败/未收尾，不补普通逾期提醒，周期承诺补下一次。"""
    repo, store = OverdueAgentRepo(), _store()
    commitment = Commitment(
        commitment_id="cmt-daily",
        scope=CommitmentScope(owner_user_id=None, agent_id=AGENT, room_id=None),
        due_at=DUE,
        execution_window=timedelta(minutes=10),
        cadence=Cadence.EVERY_TRADING_DAY,
        required_tools=("market_sentiment",),
        title="每日盘后复盘",
    )
    repo.commitments[commitment.commitment_id] = commitment
    repo.authorized_tools = ["market_sentiment"]
    item = _add_due(repo, commitment_id=commitment.commitment_id)

    # grace 30min > window 10min：第一次被逾期扫描命中时（DUE+31min）已过 deadline，
    # 不应再发普通逾期提醒
    after_deadline = DUE + timedelta(minutes=31)
    assert await _remind(repo, store, now=after_deadline) == 0
    assert repo.agenda[item.id].status is AgendaStatus.DONE
    assert store.events == []
    assert len(repo.ensured) == 1
    assert repo.ensured[0]["commitment_id"] == "cmt-daily"
    assert repo.ensured[0]["due_at"] == DUE + timedelta(days=1)
    assert repo.agenda[item.id].overdue_reminder_count == 0


async def test_ordinary_overdue_agenda_without_commitment_keeps_compat_reminders() -> None:
    """普通未绑定承诺的议程保持原逾期提醒语义（不因 deadline 改动被截断）。"""
    repo, store = OverdueAgentRepo(), _store()
    item = _add_due(repo)
    first_at = DUE + timedelta(seconds=1800)
    assert await _remind(repo, store, now=first_at) == 1
    second_at = first_at + timedelta(seconds=3600)
    assert await _remind(repo, store, now=second_at) == 1
    assert repo.agenda[item.id].status is AgendaStatus.DUE
    assert [e.dedupe_key for e in store.events] == [
        f"agenda_due:{item.id}:overdue:1",
        f"agenda_due:{item.id}:overdue:2",
    ]
