"""承诺后台核验（item 622 / 审计 P0-1）：不靠用户打开列表也能发现未兑现并通知 owner。

纯内存替身：验证
- 过执行窗的 missed / failed / unproven 会发布 `agent.commitment_unfulfilled` 并写审计；
- 走 `wake_agents=False`（不唤醒、不耗预算）；
- 同一 occurrence + 同状态重复扫描不重发（dedupe），状态变化才再通知一次；
- 已核验完成 / 自称完成 / 取消 / 尚未到截止不发通知。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.agent.application.commitments import VerifyCommitments
from app.agent.domain.commitment import (
    DECLARATION_AGENDA_DONE,
    ArtifactEvidence,
    Cadence,
    Commitment,
    CommitmentScope,
    Declaration,
    RunEvidence,
    ToolEvidence,
    ToolPhase,
)
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus
from app.shared.audit.actions import AUDIT_ACTION_LABELS
from app.shared.audit.store import AuditRecord
from app.shared.events.domain.catalog import COMMITMENT_UNFULFILLED_TYPE, EVENT_SEVERITY
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.test_schedule_events import FakeEventStore

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")
AGENT = agent_uuid(1)
SCOPE = CommitmentScope(owner_user_id=OWNER, agent_id=AGENT, room_id=None)
DUE = datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)  # 周一交易日
AFTER_DEADLINE = DUE + timedelta(hours=1, minutes=1)


def _commitment(
    *,
    commitment_id: str = "cmt-1",
    tools: tuple[str, ...] = ("market_sentiment",),
    artifacts: tuple[str, ...] = ("note",),
    execution_window: timedelta = timedelta(hours=1),
    cadence: Cadence = Cadence.ONCE,
    canceled_at: datetime | None = None,
    superseded_by: str | None = None,
) -> Commitment:
    return Commitment(
        commitment_id=commitment_id,
        scope=SCOPE,
        due_at=DUE,
        execution_window=execution_window,
        cadence=cadence,
        required_tools=tools,
        required_artifacts=artifacts,
        title="盘前看市场情绪并写盘前笔记",
        canceled_at=canceled_at,
        superseded_by=superseded_by,
    )


def _agenda(
    *,
    row_id: int = 1,
    commitment_id: str | None = "cmt-1",
    status: AgendaStatus = AgendaStatus.DUE,
    trigger_event_id: int | None = 9,
) -> AgendaItem:
    return AgendaItem(
        id=row_id,
        agent_id=AGENT,
        kind=AgendaKind.PLAN,
        question="盘前看市场情绪并写盘前笔记",
        due_at=DUE,
        priority=2,
        status=status,
        created_by="commitment:cmt-1" if commitment_id else "agent",
        created_at=DUE - timedelta(hours=1),
        commitment_id=commitment_id,
        trigger_event_id=trigger_event_id,
        dispatched_at=DUE,
    )


class FakeAgents:
    def __init__(
        self,
        commitments: list[Commitment] | None = None,
        rows: list[AgendaItem] | None = None,
        grants: list[str] | None = None,
    ) -> None:
        self.commitments = {c.commitment_id: c for c in (commitments or [])}
        self.rows = list(rows or [])
        self.grants = list(grants if grants is not None else ["market_sentiment"])
        self.commits = 0
        self.queries: list[dict] = []

    async def unfulfilled_commitment_agenda(self, *, now, lookback_start, limit=200):
        self.queries.append(
            {"now": now, "lookback_start": lookback_start, "limit": limit}
        )
        return [
            row
            for row in self.rows
            if row.commitment_id in self.commitments
            and row.due_at + self.commitments[row.commitment_id].execution_window <= now
            and row.due_at + self.commitments[row.commitment_id].execution_window
            >= lookback_start
        ][:limit]

    async def get_commitment(self, commitment_id: str) -> Commitment | None:
        return self.commitments.get(commitment_id)

    async def list_readonly_tool_names(self, agent_id: UUID) -> list[str]:
        return list(self.grants)

    async def commit(self) -> None:
        self.commits += 1


class FakeEvidence:
    def __init__(
        self,
        *,
        agenda: list[AgendaItem] | None = None,
        runs: list[RunEvidence] | None = None,
        tools: list[ToolEvidence] | None = None,
        artifacts: list[ArtifactEvidence] | None = None,
        complete: dict[int, bool] | None = None,
        artifact_trace: bool = True,
        delivered: dict[int, datetime] | None = None,
        declarations: list[Declaration] | None = None,
        last_seen: datetime | None = None,
    ) -> None:
        self.agenda = list(agenda or [])
        self.runs = list(runs or [])
        self.tools = list(tools or [])
        self.artifacts = list(artifacts or [])
        self.complete = dict(complete or {})
        self.artifact_trace = artifact_trace
        self.delivered = dict(delivered or {})
        self.declarations = list(declarations or [])
        self.last_seen = last_seen

    async def list_commitment_agenda(self, commitment_id):
        return [row for row in self.agenda if row.commitment_id == commitment_id]

    async def runs_for_triggers(self, *, agent_id, trigger_event_ids, scope, room_id=None):
        return [run for run in self.runs if run.trigger_event_id in trigger_event_ids]

    async def tool_evidence_for_runs(self, *, agent_id, run_ids, self_built_tools=()):
        return [t for t in self.tools if t.run_id in run_ids], self.complete

    async def artifacts_for_runs(self, *, agent_id, run_ids):
        return (
            [a for a in self.artifacts if a.run_id in run_ids],
            self.artifact_trace,
        )

    async def wake_delivered_at(self, *, event_ids):
        return {key: value for key, value in self.delivered.items() if key in event_ids}

    async def listener_last_seen(self, agent_id):
        return self.last_seen

    async def declarations_for(self, *, commitment, agenda_ids, runs):
        return list(self.declarations)


def _store() -> FakeEventStore:
    return FakeEventStore()


@pytest.fixture(autouse=True)
def _no_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.shared.events.application import publish

    monkeypatch.setattr(publish, "_event_hooks", [])


async def _run(
    agents: FakeAgents,
    evidence: FakeEvidence,
    store: FakeEventStore,
    *,
    now: datetime = AFTER_DEADLINE,
    audit_log: list[AuditRecord] | None = None,
) -> dict:
    audit_log = audit_log if audit_log is not None else []

    async def _audit(record: AuditRecord) -> None:
        audit_log.append(record)

    return await VerifyCommitments(
        agents, evidence, store, audit=_audit  # type: ignore[arg-type]
    ).execute(now=now)


async def test_missed_ordinary_commitment_notifies_owner_once_and_is_audited() -> None:
    commitment = _commitment(tools=(), artifacts=())  # 无工具/产物：只可能自称完成
    row = _agenda(status=AgendaStatus.DONE)
    agents = FakeAgents([commitment], [row])
    evidence = FakeEvidence(agenda=[row])
    store, audit_log = _store(), []

    result = await _run(agents, evidence, store, audit_log=audit_log)

    assert result == {"scanned": 1, "notified": 1, "skipped": 0}
    assert len(store.events) == 1
    event = store.events[0]
    assert event.type == COMMITMENT_UNFULFILLED_TYPE == "agent.commitment_unfulfilled"
    assert event.severity == EVENT_SEVERITY[COMMITMENT_UNFULFILLED_TYPE] == 1
    assert event.origin == "scheduler"
    assert event.subject_type == "agent_commitment"
    assert event.subject_id == "cmt-1"
    assert event.dedupe_key == (
        f"commitment_verify:cmt-1:{DUE.isoformat()}:missed"
    )
    payload = event.payload
    assert payload["agent_id"] == str(AGENT)
    assert payload["commitment_id"] == "cmt-1"
    assert payload["agenda_id"] == 1
    assert payload["title"] == "盘前看市场情绪并写盘前笔记"
    assert payload["status"] == "missed"
    assert payload["status_text"] == "已错过"
    assert payload["verified"] is False
    assert payload["occurrence_at"] == "2026-11-23T15:30:00+08:00"
    assert payload["deadline"] == "2026-11-23T16:30:00+08:00"
    assert "commitment.expired" in payload["reasons"]
    assert payload["reason_text"]
    assert payload["claims"] == []
    # 不唤醒 agent、不消耗唤醒预算：没有 wake 队列行
    assert store.wakes == []
    # 后台作业有审计
    assert len(audit_log) == 1
    record = audit_log[0]
    assert record.actor_type == "system" and record.actor_id == "commitment-verify"
    assert record.action == "commitment.verify"
    assert record.subject_type == "agent_commitment"
    assert record.subject_id == "cmt-1"
    assert record.detail["status"] == "missed"
    assert record.detail["notified"] is True
    assert record.detail["event_id"] == event.id
    assert "commitment.verify" in AUDIT_ACTION_LABELS
    assert agents.commits == 1
    assert agents.queries[0]["now"] == AFTER_DEADLINE

    # 同一 occurrence/状态再扫（重启/每小时）：dedupe 命中，不重复通知也不重复审计
    again = await _run(agents, evidence, store, now=AFTER_DEADLINE + timedelta(minutes=5))
    assert again == {"scanned": 1, "notified": 0, "skipped": 1}
    assert len(store.events) == 1
    assert len(audit_log) == 1


async def test_ordinary_agenda_done_declaration_is_not_verified_success() -> None:
    """only-declared：窗内 agenda_done 自述只算 declared_done，不当核验成功。"""
    commitment = _commitment(tools=(), artifacts=())
    row = _agenda(status=AgendaStatus.DONE)
    agents = FakeAgents([commitment], [row])
    evidence = FakeEvidence(
        agenda=[row],
        declarations=[Declaration(DECLARATION_AGENDA_DONE, DUE + timedelta(minutes=5))],
    )
    store, audit_log = _store(), []

    result = await _run(agents, evidence, store, audit_log=audit_log)

    # declared_done 不在 attention 集合里：不推送「未核验」；也不能被当成 FULFILLED。
    assert result == {"scanned": 1, "notified": 0, "skipped": 1}
    assert store.events == []
    assert audit_log == []


async def test_unproven_then_failed_notifies_on_state_change_with_new_dedupe() -> None:
    commitment = _commitment()
    row = _agenda()
    agents = FakeAgents([commitment], [row])
    store, audit_log = _store(), []

    # 1) 监听端离线：无 run 证据 → UNPROVEN（不是 MISSED，也不伪造成功）
    offline = FakeEvidence(agenda=[row], last_seen=None)
    first = await _run(agents, offline, store, audit_log=audit_log)
    assert first["notified"] == 1
    assert store.events[0].payload["status"] == "unproven"
    assert "commitment.listener_offline" in store.events[0].payload["reasons"]
    assert store.events[0].dedupe_key.endswith(":unproven")

    # 2) listener 恢复在线但本轮 run 失败 → FAILED：状态变化 → 再通知一次（新 dedupe）
    failed_run = RunEvidence(
        run_id=7,
        scope=SCOPE,
        state="failed",
        trigger_event_id=9,
        started_at=DUE + timedelta(seconds=30),
        ended_at=DUE + timedelta(seconds=90),
    )
    failed = FakeEvidence(
        agenda=[row], runs=[failed_run], last_seen=AFTER_DEADLINE - timedelta(seconds=5)
    )
    second = await _run(agents, failed, store, now=AFTER_DEADLINE, audit_log=audit_log)
    assert second["notified"] == 1
    assert len(store.events) == 2
    assert store.events[1].payload["status"] == "failed"
    assert store.events[1].payload["run_ids"] == [7]
    assert store.events[1].dedupe_key.endswith(":failed")
    assert "commitment.run_failed" in store.events[1].payload["reasons"]

    # 3) 再扫同一状态：dedupe 命中不重复
    third = await _run(agents, failed, store, now=AFTER_DEADLINE, audit_log=audit_log)
    assert third["notified"] == 0 and third["skipped"] == 1
    assert len(store.events) == 2


async def test_verified_fulfilled_commitment_is_not_notified() -> None:
    commitment = _commitment()
    row = _agenda()
    agents = FakeAgents([commitment], [row])
    run = RunEvidence(
        run_id=7,
        scope=SCOPE,
        state="ok",
        outcome="acted",
        trigger_event_id=9,
        started_at=DUE + timedelta(seconds=30),
        ended_at=DUE + timedelta(seconds=180),
    )
    tools = [
        ToolEvidence("c1", 7, "market_sentiment", ToolPhase.CALL, DUE + timedelta(seconds=40)),
        ToolEvidence(
            "c1",
            7,
            "market_sentiment",
            ToolPhase.RESULT,
            DUE + timedelta(seconds=60),
            ok=True,
        ),
    ]
    artifacts = [ArtifactEvidence("a1", "note", 7, DUE + timedelta(seconds=120))]
    evidence = FakeEvidence(
        agenda=[row],
        runs=[run],
        tools=tools,
        artifacts=artifacts,
        last_seen=AFTER_DEADLINE,
    )
    store, audit_log = _store(), []

    result = await _run(agents, evidence, store, audit_log=audit_log)

    assert result == {"scanned": 1, "notified": 0, "skipped": 1}
    assert store.events == []
    assert audit_log == []


async def test_canceled_superseded_and_not_due_yet_are_skipped() -> None:
    row = _agenda()
    canceled = _commitment(commitment_id="cmt-1", canceled_at=AFTER_DEADLINE)
    agents = FakeAgents([canceled], [row])
    evidence = FakeEvidence(agenda=[row])
    store = _store()
    result = await _run(agents, evidence, store)
    assert result == {"scanned": 1, "notified": 0, "skipped": 1}
    assert store.events == []

    # 尚未过 deadline（调度窗口刚过但执行窗未到）：不通知
    live = _commitment(commitment_id="cmt-1", execution_window=timedelta(hours=3))
    agents = FakeAgents([live], [row])
    result = await _run(agents, FakeEvidence(agenda=[row]), store)
    assert result == {"scanned": 0, "notified": 0, "skipped": 0}
    assert store.events == []


def test_commitment_unfulfilled_catalog_and_notification_template() -> None:
    from app.notification.domain.models import NotificationKind
    from app.notification.infrastructure.templates import (
        NOTIFY_EVENT_TYPES,
        render,
    )

    assert NOTIFY_EVENT_TYPES[COMMITMENT_UNFULFILLED_TYPE] is NotificationKind.COMMITMENT
    title, body = render(
        NotificationKind.COMMITMENT.value,
        {
            "agent_name": "一号",
            "title": "盘前看市场情绪并写盘前笔记",
            "commitment_id": "cmt-1",
            "occurrence_at": "2026-11-23T15:30:00+08:00",
            "deadline": "2026-11-23T16:30:00+08:00",
            "status_text": "执行失败",
            "verified": False,
            "reason_text": ["工具调用失败", "数据时点缺失"],
            "claims": ["agenda_done:acted"],
        },
    )
    assert title.startswith("[承诺核验] 一号")
    assert "盘前看市场情绪并写盘前笔记" in title
    assert "原定时间：2026-11-23T15:30:00+08:00" in body
    assert "当前状态：执行失败" in body
    assert "工具调用失败、数据时点缺失" in body
    assert "agenda_done:acted" in body
    assert "不改写历史" in body
    assert "不消耗唤醒预算" in body

