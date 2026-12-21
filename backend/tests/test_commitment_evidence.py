"""承诺履约判定（`app.agent.domain.commitment`）的行为测试。

全部使用固定时钟、合成消息与合成工具记录，不连数据库、不连网络、不启动 Listener、
不调用任何真实工具或交易接口。日期取自项目交易日历：2026-03-02 / 03-06 / 03-09
是交易日，2026-09-30 是交易日，2026-10-01～10-08 国庆休市，10-09 复市。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from uuid import UUID

import pytest

from app.agent.domain.commitment import (
    DECLARATION_AGENDA_DONE,
    DECLARATION_CHAT,
    DECLARATION_FILE_WRITE,
    DECLARATION_WAKE_DONE,
    REASON_AGENDA_DONE,
    REASON_AGENDA_DONE_NOT_SUFFICIENT,
    REASON_ARTIFACT_MISSING,
    REASON_ARTIFACT_NOT_IN_WINDOW,
    REASON_ARTIFACT_TRACE_UNAVAILABLE,
    REASON_CANCELED,
    REASON_CLAIM_UNVERIFIED,
    REASON_DATA_AS_OF_MISSING,
    REASON_DATA_NOT_IN_WINDOW,
    REASON_DUE,
    REASON_EXPIRED,
    REASON_FULFILLED,
    REASON_IDENTITY_MISMATCH,
    REASON_INVALID_DEFINITION,
    REASON_LISTENER_OFFLINE,
    REASON_NEAR_DEADLINE,
    REASON_NO_RUN,
    REASON_NO_WAKE,
    REASON_NOT_DUE,
    REASON_OCCURRENCE_MISMATCH,
    REASON_PARTIAL,
    REASON_RETRY_EXHAUSTED,
    REASON_RUN_BLOCKED,
    REASON_RUN_OUTSIDE_WINDOW,
    REASON_RUN_TIMEOUT,
    REASON_SCHEDULING_ALREADY_DUE,
    REASON_SCHEDULING_CADENCE_MISMATCH,
    REASON_SCHEDULING_FILE_ONLY,
    REASON_SCHEDULING_INVALID,
    REASON_SCHEDULING_MISSING_AGENDA_ID,
    REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING,
    REASON_SCHEDULING_NO_NEXT_TRIGGER,
    REASON_SCHEDULING_NOT_PERSISTED,
    REASON_SCHEDULING_TOOL_NOT_AUTHORIZED,
    REASON_SCHEDULING_TRIGGER_MISMATCH,
    REASON_SCHEDULING_TRIGGER_NOT_TRADING,
    REASON_SCHEDULING_TRIGGER_UNVERIFIED,
    REASON_SCHEDULING_VERBAL_ONLY,
    REASON_SILENT_SKIP,
    REASON_SUPERSEDED,
    REASON_TOOL_FAILED,
    REASON_TOOL_FORBIDDEN,
    REASON_TOOL_NO_DATA,
    REASON_TOOL_NOT_AUTHORIZED,
    REASON_TOOL_NOT_CALLED,
    REASON_TOOL_NOT_FOUND,
    REASON_TOOL_OFFLINE,
    REASON_TOOL_RESULT_MISSING,
    REASON_TOOL_TIMEOUT,
    REASON_TOOL_TRACE_UNAVAILABLE,
    REASON_TRIGGER_DELIVERED_LATE,
    REASON_WAKE_TRACE_UNAVAILABLE,
    ArtifactEvidence,
    Cadence,
    Commitment,
    CommitmentOccurrence,
    CommitmentScope,
    Declaration,
    EvidenceCoverage,
    FulfillmentStatus,
    PersistenceReceipt,
    ReceiptKind,
    RunEvidence,
    SchedulingStatus,
    TimeWindow,
    ToolEvidence,
    ToolPhase,
    assess_scheduling,
    evaluate_fulfillment,
    next_occurrence_at,
    occurrence_for,
    unauthorized_tool_references,
)
from app.agent.domain.commitment_tools import canonical_tool_name
from app.shared.kernel.time import CN_TZ

USER = UUID("00000000-0000-0000-0000-0000000000a1")
AGENT = UUID("00000000-0000-0000-0000-0000000000b1")
ROOM = 7
SCOPE = CommitmentScope(owner_user_id=USER, agent_id=AGENT, room_id=ROOM)

DUE = datetime(2026, 3, 2, 9, 5, tzinfo=CN_TZ)
DATA_WINDOW = TimeWindow(
    start=datetime(2026, 3, 2, 8, 0, tzinfo=CN_TZ),
    end=DUE,
)
WINDOW = timedelta(minutes=30)
AUTHORIZED = ("market_sentiment", "index_snapshot")


def cn(
    month: int, day: int, hour: int, minute: int = 0, second: int = 0, year: int = 2026
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=CN_TZ)


DEFAULT_DATA_AS_OF = cn(3, 2, 9, 4)


def make_commitment(**overrides: object) -> Commitment:
    base: dict[str, object] = {
        "commitment_id": "cmt-1",
        "scope": SCOPE,
        "due_at": DUE,
        "execution_window": WINDOW,
        "cadence": Cadence.ONCE,
        "required_tools": ("market_sentiment",),
        "required_artifacts": ("sentiment_brief",),
        "data_window": DATA_WINDOW,
        "source_message_id": 101,
    }
    base.update(overrides)
    return Commitment(**base)  # type: ignore[arg-type]


def daily_commitment(**overrides: object) -> Commitment:
    base: dict[str, object] = {
        "cadence": Cadence.EVERY_TRADING_DAY,
        "due_at": cn(3, 2, 9, 5),
        "data_window": DATA_WINDOW,
    }
    base.update(overrides)
    return make_commitment(**base)


def make_occurrence(
    commitment: Commitment | None = None,
    *,
    day: date = date(2026, 3, 2),
    trigger_event_id: int | None = 9001,
    delivered_at: datetime | None = None,
) -> CommitmentOccurrence:
    occurrence = occurrence_for(
        commitment or make_commitment(),
        day,
        trigger_event_id=trigger_event_id,
        delivered_at=delivered_at,
    )
    assert occurrence is not None
    return occurrence


def make_run(
    run_id: int = 501,
    *,
    trigger_event_id: int | None = 9001,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    state: str = "ok",
    outcome: str | None = "acted",
    scope: CommitmentScope = SCOPE,
    tool_trace_complete: bool = True,
    failure_reason: str | None = None,
    session_id: str = "sess-1",
    trigger_occurrence_at: datetime | None = None,
) -> RunEvidence:
    started = started_at or cn(3, 2, 9, 6)
    ended = ended_at if ended_at is not None else (
        None if state == "running" else cn(3, 2, 9, 10)
    )
    return RunEvidence(
        run_id=run_id,
        scope=scope,
        started_at=started,
        ended_at=ended,
        state=state,
        outcome=outcome,
        trigger_event_id=trigger_event_id,
        trigger_occurrence_at=trigger_occurrence_at,
        session_id=session_id,
        tool_trace_complete=tool_trace_complete,
        failure_reason=failure_reason,
    )


def tool_events(
    *,
    call_id: str = "c1",
    run_id: int = 501,
    name: str = "market_sentiment",
    call_at: datetime | None = None,
    result_at: datetime | None = None,
    ok: bool | None = True,
    error: str | None = None,
    data_as_of: datetime | None = DEFAULT_DATA_AS_OF,
    with_result: bool = True,
) -> list[ToolEvidence]:
    call_moment = call_at or cn(3, 2, 9, 7)
    events = [
        ToolEvidence(
            call_id=call_id,
            run_id=run_id,
            name=name,
            phase=ToolPhase.CALL,
            at=call_moment,
        )
    ]
    if with_result:
        events.append(
            ToolEvidence(
                call_id=call_id,
                run_id=run_id,
                name=name,
                phase=ToolPhase.RESULT,
                at=result_at or call_moment + timedelta(seconds=30),
                ok=ok,
                error=error,
                data_as_of=data_as_of,
            )
        )
    return events


def artifact(
    artifact_id: str = "a1",
    *,
    kind: str = "sentiment_brief",
    run_id: int = 501,
    created_at: datetime | None = None,
) -> ArtifactEvidence:
    return ArtifactEvidence(
        artifact_id=artifact_id,
        kind=kind,
        run_id=run_id,
        created_at=created_at or cn(3, 2, 9, 9),
    )


def evaluate(
    commitment: Commitment | None = None,
    occurrence: CommitmentOccurrence | None = None,
    *,
    now: datetime | None = None,
    **kwargs: object,
):
    commitment = commitment or make_commitment()
    occurrence = occurrence or make_occurrence(commitment)
    kwargs.setdefault("authorized_read_only_tools", AUTHORIZED)
    return evaluate_fulfillment(
        commitment,
        occurrence,
        now=now or cn(3, 2, 9, 20),
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 排程：写文件 / 口头答应都不等于已安排
# ---------------------------------------------------------------------------


def test_chat_statement_alone_is_not_scheduled() -> None:
    verdict = assess_scheduling(
        make_commitment(),
        PersistenceReceipt(ReceiptKind.CHAT_STATEMENT),
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.NOT_SCHEDULED
    assert verdict.scheduled is False
    assert verdict.next_trigger_at is None
    assert verdict.reasons == (REASON_SCHEDULING_VERBAL_ONLY,)


def test_file_write_alone_is_not_scheduled() -> None:
    verdict = assess_scheduling(
        make_commitment(),
        PersistenceReceipt(ReceiptKind.FILE_WRITE),
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.NOT_SCHEDULED
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_FILE_ONLY,)


def test_no_receipt_is_not_scheduled() -> None:
    verdict = assess_scheduling(
        make_commitment(),
        None,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.NOT_SCHEDULED
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_NOT_PERSISTED,)


def test_persisted_agenda_with_next_trigger_is_scheduled() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        stored_due_at=DUE,
        cadence=Cadence.ONCE,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.SCHEDULED
    assert verdict.scheduled is True
    assert verdict.next_trigger_at == DUE
    assert verdict.cadence is Cadence.ONCE


def test_persisted_agenda_requires_an_agenda_id() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=None,
        stored_due_at=DUE,
        cadence=Cadence.ONCE,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_MISSING_AGENDA_ID,)


def test_persisted_agenda_requires_the_stored_trigger() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        cadence=Cadence.ONCE,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_UNVERIFIED,)


def test_persisted_cadence_must_match_the_promise() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        stored_due_at=DUE,
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_CADENCE_MISMATCH,)


def test_stored_trigger_must_equal_the_promised_once_trigger() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        stored_due_at=cn(3, 2, 9, 10),
        cadence=Cadence.ONCE,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_MISMATCH,)


def test_once_commitment_without_future_trigger_is_stale() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        stored_due_at=DUE,
        cadence=Cadence.ONCE,
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 9, 10),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.STALE
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_NO_NEXT_TRIGGER,)


def test_explicit_past_next_trigger_is_stale() -> None:
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=11,
        stored_due_at=DUE,
        cadence=Cadence.ONCE,
        next_trigger_at=cn(3, 2, 8, 0),
    )
    verdict = assess_scheduling(
        make_commitment(),
        receipt,
        now=cn(3, 2, 9, 10),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.STALE
    assert verdict.reasons == (REASON_SCHEDULING_ALREADY_DUE,)


def test_daily_commitment_rolls_over_weekend() -> None:
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.SCHEDULED
    assert verdict.next_trigger_at == cn(3, 9, 9, 5)


def test_daily_commitment_rolls_over_national_holiday() -> None:
    commitment = daily_commitment(due_at=cn(9, 30, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(10, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(9, 30, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.SCHEDULED
    assert verdict.next_trigger_at == cn(10, 9, 9, 5)


def test_daily_commitment_rejects_non_trading_anchor() -> None:
    commitment = daily_commitment(due_at=cn(9, 30, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(10, 1, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(9, 30, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_NOT_TRADING,)


def test_consumed_daily_row_is_not_a_next_trigger() -> None:
    """今天那条已经到点/派发过，不能拿「明天再算一次」冒充已经排上明天。"""
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 6, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.STALE
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_NO_NEXT_TRIGGER,)


def test_daily_receipt_may_store_a_later_trading_day() -> None:
    """每交易日承诺的持久化行可以是下一次触发日，不必等于最初的锚点日。"""
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.SCHEDULED
    assert verdict.next_trigger_at == cn(3, 9, 9, 5)


def test_daily_receipt_cannot_skip_today_when_today_is_still_ahead() -> None:
    """今天还没到点，持久化行却只排到下周：不能算「已安排」。"""
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_MISMATCH,)


def test_daily_next_trigger_cannot_skip_a_trading_day() -> None:
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
        next_trigger_at=cn(3, 10, 9, 5),
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_MISMATCH,)


def test_daily_next_trigger_must_keep_the_daily_clock() -> None:
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
        next_trigger_at=cn(3, 9, 10, 0),
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TRIGGER_MISMATCH,)


def test_daily_next_trigger_must_be_a_trading_day() -> None:
    commitment = daily_commitment(due_at=cn(3, 6, 9, 5))
    receipt = PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=12,
        stored_due_at=cn(3, 9, 9, 5),
        cadence=Cadence.EVERY_TRADING_DAY,
        next_trigger_at=cn(3, 7, 9, 5),
    )
    verdict = assess_scheduling(
        commitment,
        receipt,
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING,)


def test_unauthorized_tool_reference_invalidates_scheduling() -> None:
    commitment = make_commitment(required_tools=("place_order",))
    assert unauthorized_tool_references(commitment, AUTHORIZED) == ("place_order",)
    verdict = assess_scheduling(
        commitment,
        PersistenceReceipt(
            kind=ReceiptKind.AGENDA_ITEM,
            agenda_id=11,
            stored_due_at=DUE,
            cadence=Cadence.ONCE,
        ),
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.INVALID
    assert verdict.scheduled is False
    assert verdict.reasons == (REASON_SCHEDULING_TOOL_NOT_AUTHORIZED,)


def test_blank_tool_name_is_an_invalid_definition() -> None:
    commitment = make_commitment(required_tools=("",))
    scheduling = assess_scheduling(
        commitment,
        PersistenceReceipt(
            kind=ReceiptKind.AGENDA_ITEM,
            agenda_id=11,
            stored_due_at=DUE,
            cadence=Cadence.ONCE,
        ),
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert scheduling.status is SchedulingStatus.INVALID
    assert scheduling.reasons == (REASON_SCHEDULING_INVALID,)

    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tool_events(name=""),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.INVALID
    assert verdict.reasons == (REASON_INVALID_DEFINITION,)


def test_chat_command_never_becomes_a_system_task() -> None:
    commitment = make_commitment(required_tools=("bash:rm -rf /",))
    verdict = assess_scheduling(
        commitment,
        PersistenceReceipt(
            kind=ReceiptKind.AGENDA_ITEM,
            agenda_id=11,
            stored_due_at=DUE,
            cadence=Cadence.ONCE,
        ),
        now=cn(3, 2, 8, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.status is SchedulingStatus.INVALID
    assert verdict.reasons == (REASON_SCHEDULING_TOOL_NOT_AUTHORIZED,)
    # 纯判定：不执行、不排程，也不产生工具调用。
    assert verdict.next_trigger_at is None


def test_next_occurrence_is_strictly_in_the_future() -> None:
    once = make_commitment()
    assert next_occurrence_at(once, after=cn(3, 2, 8, 0)) == DUE
    assert next_occurrence_at(once, after=DUE) is None
    assert next_occurrence_at(once, after=cn(3, 2, 9, 10)) is None


def test_occurrence_for_respects_cadence_and_trading_days() -> None:
    once = make_commitment()
    assert occurrence_for(once, date(2026, 3, 2)) is not None
    assert occurrence_for(once, date(2026, 3, 3)) is None

    daily = daily_commitment(due_at=cn(3, 6, 9, 5))
    assert occurrence_for(daily, date(2026, 3, 5)) is None  # 生效期之前
    assert occurrence_for(daily, date(2026, 3, 6)) is not None
    assert occurrence_for(daily, date(2026, 3, 7)) is None  # 周六
    assert occurrence_for(daily, date(2026, 10, 1)) is None  # 国庆
    assert occurrence_for(daily, date(2026, 10, 9)) is not None


def test_occurrence_deadline_comes_from_the_execution_window() -> None:
    occurrence = make_occurrence()
    assert occurrence.occurrence_at == DUE
    assert occurrence.deadline == cn(3, 2, 9, 35)


# ---------------------------------------------------------------------------
# 履约正向证据
# ---------------------------------------------------------------------------


def test_successful_tool_and_artifact_fulfill_the_occurrence() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.FULFILLED
    assert verdict.verified is True
    assert verdict.reasons == (REASON_FULFILLED,)
    assert verdict.run_ids == (501,)
    assert verdict.tool_call_ids == ("c1",)
    assert verdict.artifact_ids == ("a1",)
    assert verdict.actionable is False
    assert verdict.replay_allowed is False


def test_same_inputs_produce_the_same_verdict() -> None:
    runs = [make_run()]
    tools = tool_events()
    artifacts = [artifact()]
    first = evaluate(runs=runs, tools=tools, artifacts=artifacts)
    second = evaluate(runs=runs, tools=tools, artifacts=artifacts)
    assert first == second


def test_duplicate_run_receipts_do_not_double_evidence() -> None:
    running = make_run(state="running", outcome=None, ended_at=None)
    verdict = evaluate(runs=[make_run(), running], tools=tool_events(), artifacts=[artifact()])
    assert verdict.status is FulfillmentStatus.FULFILLED
    assert verdict.run_ids == (501,)


# ---------------------------------------------------------------------------
# 声明不是证据
# ---------------------------------------------------------------------------


def test_declarations_alone_never_fulfill() -> None:
    declarations = [
        Declaration(kind=DECLARATION_AGENDA_DONE, at=cn(3, 2, 9, 12), run_id=501),
        Declaration(
            kind=DECLARATION_WAKE_DONE,
            at=cn(3, 2, 9, 10),
            run_id=501,
            outcome="acted",
        ),
        Declaration(kind=DECLARATION_FILE_WRITE, at=cn(3, 2, 9, 11), run_id=501),
        Declaration(kind=DECLARATION_CHAT, at=cn(3, 2, 9, 13), run_id=501),
    ]
    verdict = evaluate(runs=[make_run()], declarations=declarations)
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.verified is False
    assert REASON_AGENDA_DONE_NOT_SUFFICIENT in verdict.reasons
    assert REASON_CLAIM_UNVERIFIED in verdict.reasons
    assert REASON_TOOL_NOT_CALLED in verdict.reasons
    assert REASON_ARTIFACT_MISSING in verdict.reasons
    assert set(verdict.claims) == {
        "agenda_done",
        "wake_done:acted",
        "file_write",
        "chat_message",
    }


def test_wake_success_and_acted_alone_do_not_fulfill() -> None:
    verdict = evaluate(runs=[make_run()])
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.verified is False


def test_past_same_named_tool_call_is_not_current_evidence() -> None:
    commitment = daily_commitment()
    occurrence = make_occurrence(commitment, trigger_event_id=9100)
    current_run = make_run(run_id=502, trigger_event_id=9100)
    previous_tools = tool_events(
        run_id=501,
        call_at=datetime(2026, 2, 27, 9, 7, tzinfo=CN_TZ),
        result_at=datetime(2026, 2, 27, 9, 7, 30, tzinfo=CN_TZ),
        data_as_of=datetime(2026, 2, 27, 9, 4, tzinfo=CN_TZ),
    )
    verdict = evaluate(
        commitment,
        occurrence,
        now=cn(3, 2, 9, 20),
        runs=[current_run],
        tools=previous_tools,
        artifacts=[
            artifact(
                run_id=501,
                created_at=datetime(2026, 2, 27, 9, 9, tzinfo=CN_TZ),
            )
        ],
    )
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.verified is False
    assert verdict.run_ids == (502,)
    assert verdict.tool_call_ids == ()
    assert REASON_TOOL_NOT_CALLED in verdict.reasons


def test_wrong_tool_name_does_not_fulfill_the_required_tool() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(name="index_snapshot"),
    )
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.verified is False
    assert verdict.tool_call_ids == ()
    assert REASON_TOOL_NOT_CALLED in verdict.reasons


def test_tool_call_outside_the_execution_window_is_not_current_evidence() -> None:
    """同一 run 里被重放的窗外调用：算「没调用」，不能误判成轨迹缺失。"""
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(
            call_at=cn(3, 2, 8, 55),
            result_at=cn(3, 2, 8, 55, 30),
        ),
    )
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.verified is False
    assert REASON_TOOL_NOT_CALLED in verdict.reasons
    assert REASON_TOOL_RESULT_MISSING not in verdict.reasons
    assert REASON_TOOL_TRACE_UNAVAILABLE not in verdict.reasons


# ---------------------------------------------------------------------------
# 身份、范围、触发时点与重放
# ---------------------------------------------------------------------------


def test_commitment_id_is_the_persistent_key() -> None:
    occurrence = make_occurrence()
    other = make_commitment(commitment_id="cmt-other", source_message_id=101)
    verdict = evaluate(other, occurrence)
    assert verdict.status is FulfillmentStatus.INVALID
    assert verdict.reasons == (REASON_IDENTITY_MISMATCH,)
    assert verdict.actionable is False
    assert verdict.replay_allowed is False


def test_occurrence_must_belong_to_the_commitment_window() -> None:
    commitment = make_commitment()
    wrong_window = CommitmentOccurrence(
        commitment_id=commitment.commitment_id,
        occurrence_at=DUE,
        deadline=DUE + timedelta(minutes=10),
    )
    verdict = evaluate(commitment, wrong_window)
    assert verdict.status is FulfillmentStatus.INVALID
    assert verdict.reasons == (REASON_OCCURRENCE_MISMATCH,)
    assert verdict.actionable is False
    assert verdict.replay_allowed is False


def test_scope_mismatch_is_not_evidence() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 5))
    other_scope = CommitmentScope(owner_user_id=USER, agent_id=AGENT, room_id=99)
    verdict = evaluate(
        occurrence=occurrence,
        runs=[make_run(scope=other_scope)],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.verified is False
    assert verdict.run_ids == ()
    assert verdict.status is FulfillmentStatus.DUE
    assert REASON_NO_RUN in verdict.reasons


def test_run_trigger_must_match_the_occurrence() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 5))
    verdict = evaluate(
        occurrence=occurrence,
        runs=[make_run(trigger_event_id=8888)],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.verified is False
    assert verdict.run_ids == ()
    assert verdict.status is FulfillmentStatus.DUE


def test_old_run_replayed_against_a_new_occurrence_does_not_cover_it() -> None:
    commitment = daily_commitment()
    occurrence = make_occurrence(
        commitment,
        day=date(2026, 3, 3),
        trigger_event_id=9200,
        delivered_at=cn(3, 3, 9, 5),
    )
    replay = make_run(
        run_id=501,
        trigger_event_id=9200,
        started_at=cn(3, 2, 9, 6),
        ended_at=cn(3, 2, 9, 10),
    )
    verdict = evaluate(
        commitment,
        occurrence,
        now=cn(3, 3, 9, 20),
        runs=[replay],
        tools=tool_events(run_id=501, call_at=cn(3, 2, 9, 7)),
        artifacts=[artifact(run_id=501, created_at=cn(3, 2, 9, 9))],
    )
    assert verdict.verified is False
    assert verdict.run_ids == ()
    assert verdict.status is FulfillmentStatus.DUE
    assert REASON_RUN_OUTSIDE_WINDOW in verdict.reasons


# ---------------------------------------------------------------------------
# 时间窗解释
# ---------------------------------------------------------------------------


def test_before_trigger_is_pending() -> None:
    verdict = evaluate(now=cn(3, 2, 8, 50))
    assert verdict.status is FulfillmentStatus.PENDING
    assert verdict.actionable is False
    assert verdict.reasons == (REASON_NOT_DUE,)


def test_wake_consumed_without_a_run_stays_due() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 5))
    verdict = evaluate(occurrence=occurrence, now=cn(3, 2, 9, 10))
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.actionable is True
    assert REASON_DUE in verdict.reasons
    assert REASON_NO_RUN in verdict.reasons


def test_missing_wake_is_exposed_as_due_not_completed() -> None:
    verdict = evaluate(now=cn(3, 2, 9, 10))
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.actionable is True
    assert REASON_NO_WAKE in verdict.reasons


def test_near_deadline_is_reported() -> None:
    verdict = evaluate(now=cn(3, 2, 9, 25))
    assert verdict.status is FulfillmentStatus.DUE_SOON
    assert REASON_NEAR_DEADLINE in verdict.reasons


def test_expired_occurrence_is_missed_and_not_replayed() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 5))
    verdict = evaluate(occurrence=occurrence, now=cn(3, 2, 9, 40))
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.actionable is False
    assert verdict.replay_allowed is False
    assert REASON_EXPIRED in verdict.reasons
    assert REASON_NO_RUN in verdict.reasons


def test_late_delivery_is_missed_and_explained() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 50))
    verdict = evaluate(occurrence=occurrence, now=cn(3, 2, 10, 0))
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.replay_allowed is False
    assert REASON_TRIGGER_DELIVERED_LATE in verdict.reasons


def test_silent_historical_catch_up_does_not_replay_old_actions() -> None:
    occurrence = make_occurrence(delivered_at=cn(3, 2, 9, 5))
    verdict = evaluate(occurrence=occurrence, now=cn(3, 3, 10, 0))
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.actionable is False
    assert verdict.replay_allowed is False


def test_weekend_review_keeps_friday_evidence_and_rejects_monday_run() -> None:
    """隔一个周末回看周五：周五的 run 仍是本次证据，周一的 run 不能张冠李戴。"""
    commitment = daily_commitment(
        due_at=cn(3, 6, 9, 5),
        data_window=TimeWindow(start=cn(3, 6, 8, 0), end=cn(3, 6, 9, 5)),
    )
    friday = make_occurrence(
        commitment,
        day=date(2026, 3, 6),
        trigger_event_id=9300,
        delivered_at=cn(3, 6, 9, 5),
    )
    friday_run = make_run(
        run_id=600,
        trigger_event_id=9300,
        started_at=cn(3, 6, 9, 6),
        ended_at=cn(3, 6, 9, 10),
    )
    monday_run = make_run(
        run_id=601,
        trigger_event_id=9301,
        started_at=cn(3, 9, 9, 6),
        ended_at=cn(3, 9, 9, 10),
    )
    friday_tools = tool_events(
        run_id=600,
        call_at=cn(3, 6, 9, 7),
        result_at=cn(3, 6, 9, 7, 30),
        data_as_of=cn(3, 6, 9, 4),
    )
    monday_tools = tool_events(
        run_id=601,
        call_at=cn(3, 9, 9, 7),
        result_at=cn(3, 9, 9, 7, 30),
        data_as_of=cn(3, 9, 9, 4),
    )
    verdict = evaluate(
        commitment,
        friday,
        now=cn(3, 9, 10, 0),
        runs=[friday_run, monday_run],
        tools=[*friday_tools, *monday_tools],
        artifacts=[
            artifact(run_id=600, created_at=cn(3, 6, 9, 9)),
            artifact(run_id=601, created_at=cn(3, 9, 9, 9)),
        ],
    )
    assert verdict.status is FulfillmentStatus.FULFILLED, verdict.reasons
    assert verdict.run_ids == (600,)
    assert verdict.tool_call_ids == ("c1",)
    assert verdict.artifact_ids == ("a1",)


def test_listener_offline_is_unproven_and_not_actionable() -> None:
    verdict = evaluate(
        now=cn(3, 2, 9, 10),
        coverage=EvidenceCoverage(listener_offline=True),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert verdict.actionable is False
    assert verdict.replay_allowed is False
    assert REASON_LISTENER_OFFLINE in verdict.reasons


def test_wake_trace_unavailable_is_unproven_not_missed() -> None:
    verdict = evaluate(
        now=cn(3, 2, 9, 40),
        coverage=EvidenceCoverage(wake_trace=False),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_WAKE_TRACE_UNAVAILABLE in verdict.reasons


def test_tool_trace_unavailable_is_unproven_not_missed() -> None:
    verdict = evaluate(
        now=cn(3, 2, 9, 40),
        runs=[make_run(tool_trace_complete=False, outcome=None)],
        coverage=EvidenceCoverage(tool_trace=False),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert verdict.actionable is False
    assert REASON_TOOL_TRACE_UNAVAILABLE in verdict.reasons


# ---------------------------------------------------------------------------
# 工具与数据失败分类
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("tool not found", REASON_TOOL_NOT_FOUND),
        ("no data for 2026-03-02", REASON_TOOL_NO_DATA),
        ("request timed out", REASON_TOOL_TIMEOUT),
        ("listener offline", REASON_TOOL_OFFLINE),
        ("permission denied", REASON_TOOL_FORBIDDEN),
        ("unexpected failure", REASON_TOOL_FAILED),
    ],
)
def test_tool_failure_categories(error: str, reason: str) -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(ok=False, error=error),
    )
    assert verdict.status is FulfillmentStatus.FAILED
    assert verdict.verified is False
    assert reason in verdict.reasons


def test_missing_tool_result_is_unproven() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(with_result=False),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_TOOL_RESULT_MISSING in verdict.reasons


def test_result_that_precedes_its_call_is_not_paired() -> None:
    events = tool_events()
    events[1] = replace(events[1], at=cn(3, 2, 9, 6, 30))
    verdict = evaluate(runs=[make_run()], tools=events)
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_TOOL_RESULT_MISSING in verdict.reasons


def test_result_from_another_run_does_not_pair_with_this_call() -> None:
    events = tool_events()
    events[1] = replace(events[1], run_id=502)
    verdict = evaluate(runs=[make_run()], tools=events)
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_TOOL_RESULT_MISSING in verdict.reasons


def test_replayed_result_outside_the_window_does_not_cover_the_call() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(result_at=cn(3, 2, 9, 40)),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_TOOL_RESULT_MISSING in verdict.reasons


def test_stale_data_is_failed() -> None:
    stale_at = datetime(2026, 3, 1, 15, 0, tzinfo=CN_TZ)
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(data_as_of=stale_at),
    )
    assert verdict.status is FulfillmentStatus.FAILED
    assert REASON_DATA_NOT_IN_WINDOW in verdict.reasons


def test_missing_data_as_of_is_unproven() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(data_as_of=None),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_DATA_AS_OF_MISSING in verdict.reasons


def test_future_data_as_of_is_not_accepted() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(data_as_of=cn(3, 2, 10, 0)),
    )
    assert verdict.status is FulfillmentStatus.FAILED
    assert REASON_DATA_NOT_IN_WINDOW in verdict.reasons


def test_missing_data_as_of_is_allowed_without_data_window() -> None:
    """未声明数据窗（MCP commitment_add 默认）时不强制 as_of：memory_search 这类
    没有事实时点的只读工具，只要本轮真的调用成功、结果配对、产物到位就算兑现。"""
    commitment = make_commitment(
        required_tools=("memory_search",),
        required_artifacts=("note",),
        data_window=None,
    )
    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tool_events(name="memory_search", data_as_of=None),
        artifacts=[artifact(kind="note")],
        authorized_read_only_tools=("memory_search",),
    )
    assert verdict.status is FulfillmentStatus.FULFILLED
    assert verdict.verified is True
    assert verdict.reasons == (REASON_FULFILLED,)
    assert verdict.tool_call_ids == ("c1",)
    assert verdict.artifact_ids == ("a1",)


def test_future_data_as_of_is_rejected_without_data_window() -> None:
    """未声明数据窗只免「缺时点」：带了未来时点的数据仍不能算事实。"""
    commitment = make_commitment(data_window=None)
    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tool_events(data_as_of=cn(3, 2, 10, 0)),
    )
    assert verdict.status is FulfillmentStatus.FAILED
    assert REASON_DATA_NOT_IN_WINDOW in verdict.reasons


def test_declared_data_window_still_requires_data_as_of() -> None:
    """声明了数据窗就保持原严格口径：缺 as_of 仍判 unproven。"""
    verdict = evaluate(
        make_commitment(data_window=DATA_WINDOW),
        runs=[make_run()],
        tools=tool_events(data_as_of=None),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_DATA_AS_OF_MISSING in verdict.reasons


def test_tool_trace_incomplete_without_positive_evidence_is_unproven() -> None:
    verdict = evaluate(
        runs=[make_run(tool_trace_complete=False)],
        tools=[],
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_TOOL_TRACE_UNAVAILABLE in verdict.reasons


def test_partial_failure_keeps_successful_evidence() -> None:
    commitment = make_commitment(required_tools=("market_sentiment", "index_snapshot"))
    tools = tool_events() + tool_events(
        call_id="c2",
        name="index_snapshot",
        ok=False,
        error="no data",
        data_as_of=None,
    )
    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tools,
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.PARTIAL
    assert verdict.actionable is True
    assert verdict.verified is False
    assert REASON_PARTIAL in verdict.reasons
    assert REASON_TOOL_NO_DATA in verdict.reasons


def test_missing_artifact_after_successful_tool_is_partial() -> None:
    verdict = evaluate(runs=[make_run()], tools=tool_events())
    assert verdict.status is FulfillmentStatus.PARTIAL
    assert verdict.actionable is True
    assert verdict.verified is False
    assert REASON_ARTIFACT_MISSING in verdict.reasons


def test_artifact_outside_the_window_is_not_current() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact(created_at=cn(3, 2, 9, 40))],
    )
    assert verdict.status is FulfillmentStatus.PARTIAL
    assert REASON_ARTIFACT_NOT_IN_WINDOW in verdict.reasons


def test_artifact_trace_unavailable_is_unproven() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(),
        coverage=EvidenceCoverage(artifact_trace=False),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_ARTIFACT_TRACE_UNAVAILABLE in verdict.reasons


def test_old_artifact_does_not_become_evidence_when_trace_is_unavailable() -> None:
    verdict = evaluate(
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact(created_at=cn(3, 2, 9, 40))],
        coverage=EvidenceCoverage(artifact_trace=False),
    )
    assert verdict.status is FulfillmentStatus.UNPROVEN
    assert REASON_ARTIFACT_TRACE_UNAVAILABLE in verdict.reasons
    assert REASON_ARTIFACT_NOT_IN_WINDOW not in verdict.reasons


def test_retry_exhausted_is_a_failure_and_stops_retrying() -> None:
    runs = [
        make_run(run_id=501, state="failed", outcome=None, failure_reason="timeout"),
        make_run(run_id=502, state="timeout", outcome=None, failure_reason="timeout"),
    ]
    verdict = evaluate(runs=runs)
    assert verdict.status is FulfillmentStatus.FAILED
    assert verdict.actionable is False
    assert REASON_RETRY_EXHAUSTED in verdict.reasons
    assert REASON_RUN_TIMEOUT in verdict.reasons


def test_blocked_run_is_failed_and_not_retried_immediately() -> None:
    verdict = evaluate(
        runs=[make_run(state="ok", outcome="blocked")],
    )
    assert verdict.status is FulfillmentStatus.FAILED
    assert verdict.actionable is False
    assert REASON_RUN_BLOCKED in verdict.reasons


def test_noop_run_is_exposed_as_silent_skip() -> None:
    verdict = evaluate(
        runs=[make_run(state="ok", outcome="noop")],
    )
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.actionable is True
    assert REASON_SILENT_SKIP in verdict.reasons


# ---------------------------------------------------------------------------
# 取消 / 替代先于旧任务重试
# ---------------------------------------------------------------------------


def test_canceled_commitment_is_terminal_even_with_late_evidence() -> None:
    commitment = make_commitment(canceled_at=cn(3, 2, 8, 30))
    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.CANCELED
    assert verdict.actionable is False
    assert verdict.replay_allowed is False
    assert verdict.run_ids == ()
    assert verdict.reasons == (REASON_CANCELED,)


def test_superseded_commitment_is_terminal() -> None:
    commitment = make_commitment(superseded_by="cmt-2")
    verdict = evaluate(commitment)
    assert verdict.status is FulfillmentStatus.SUPERSEDED
    assert verdict.actionable is False
    assert verdict.replay_allowed is False
    assert verdict.reasons == (REASON_SUPERSEDED,)


def test_unauthorized_tool_makes_fulfillment_invalid() -> None:
    commitment = make_commitment(required_tools=("place_order",))
    verdict = evaluate(commitment)
    assert verdict.status is FulfillmentStatus.INVALID
    assert verdict.actionable is False
    assert verdict.replay_allowed is False
    assert verdict.reasons == (REASON_TOOL_NOT_AUTHORIZED,)


# ---------------------------------------------------------------------------
# 普通议程不因执行证据规则而改变
# ---------------------------------------------------------------------------


def ordinary(**overrides: object) -> Commitment:
    return make_commitment(
        required_tools=(),
        required_artifacts=(),
        data_window=None,
        **overrides,
    )


def test_ordinary_agenda_done_is_kept_as_today() -> None:
    commitment = ordinary()
    verdict = evaluate(
        commitment,
        declarations=[
            Declaration(kind=DECLARATION_AGENDA_DONE, at=cn(3, 2, 9, 20), run_id=501)
        ],
    )
    assert verdict.status is FulfillmentStatus.DECLARED_DONE
    assert verdict.verified is False
    assert verdict.reasons == (REASON_AGENDA_DONE,)


def test_ordinary_agenda_without_done_is_due() -> None:
    verdict = evaluate(ordinary())
    assert verdict.status is FulfillmentStatus.DUE
    assert verdict.actionable is True


def test_ordinary_agenda_expires_to_missed() -> None:
    verdict = evaluate(ordinary(), now=cn(3, 2, 9, 40))
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.actionable is False


def test_ordinary_agenda_before_due_is_pending() -> None:
    verdict = evaluate(ordinary(), now=cn(3, 2, 8, 50))
    assert verdict.status is FulfillmentStatus.PENDING


def test_ordinary_agenda_done_after_deadline_does_not_revive() -> None:
    """过期后再补一个 agenda_done，不能把「错过」改写成完成。"""
    verdict = evaluate(
        ordinary(),
        now=cn(3, 2, 9, 40),
        declarations=[
            Declaration(kind=DECLARATION_AGENDA_DONE, at=cn(3, 2, 9, 36), run_id=501)
        ],
    )
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.replay_allowed is False


def test_ordinary_next_day_done_does_not_revive_yesterdays_occurrence() -> None:
    commitment = ordinary(cadence=Cadence.EVERY_TRADING_DAY, due_at=cn(3, 2, 9, 5))
    occurrence = make_occurrence(commitment, day=date(2026, 3, 2), trigger_event_id=9001)
    verdict = evaluate(
        commitment,
        occurrence,
        now=cn(3, 3, 9, 20),
        declarations=[
            Declaration(kind=DECLARATION_AGENDA_DONE, at=cn(3, 3, 9, 10), run_id=501)
        ],
    )
    assert verdict.status is FulfillmentStatus.MISSED
    assert verdict.verified is False


def test_future_declaration_is_not_a_claim_for_this_occurrence() -> None:
    verdict = evaluate(
        runs=[make_run()],
        declarations=[
            Declaration(kind=DECLARATION_CHAT, at=cn(3, 2, 9, 25), text="未来才说做过")
        ],
    )
    assert verdict.claims == ()


# ---------------------------------------------------------------------------
# 新会话 / 语义检索关闭：仍靠持久化引用
# ---------------------------------------------------------------------------


def test_persistent_reference_survives_a_new_session_without_semantic_recall() -> None:
    """换新会话、关闭语义检索时，只靠承诺 id + 范围 + 触发结合工具证据判定。"""
    original = make_commitment()
    restored = replace(original)
    occurrence = make_occurrence(restored, trigger_event_id=9001)
    new_session_run = make_run(
        session_id="brand-new-session-after-restart",
        trigger_event_id=9001,
    )
    verdict = evaluate(
        restored,
        occurrence,
        runs=[new_session_run],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.verified is True
    assert verdict.status is FulfillmentStatus.FULFILLED


def test_future_supersession_does_not_end_the_task_before_its_time() -> None:
    commitment = make_commitment(
        superseded_by="cmt-2", superseded_at=cn(3, 2, 9, 30)
    )
    verdict = evaluate(
        commitment,
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.FULFILLED

    later = evaluate(commitment, now=cn(3, 2, 9, 31))
    assert later.status is FulfillmentStatus.SUPERSEDED
    assert later.actionable is False


def test_old_memory_text_cannot_revive_a_canceled_commitment() -> None:
    commitment = make_commitment(canceled_at=cn(3, 2, 8, 30))
    verdict = evaluate(
        commitment,
        declarations=[
            Declaration(
                kind=DECLARATION_CHAT,
                at=cn(3, 2, 9, 15),
                text="我记得上次已经安排好了，也调用过市场情绪工具",
            )
        ],
        runs=[make_run()],
        tools=tool_events(),
        artifacts=[artifact()],
    )
    assert verdict.status is FulfillmentStatus.CANCELED
    assert verdict.verified is False
    assert verdict.replay_allowed is False


def test_canonical_tool_name_maps_only_authorized_self_built_scripts() -> None:
    granted = ("emotion_probe",)

    # MCP 工具按 listener 同口径去掉 server 前缀与点号。
    assert (
        canonical_tool_name("mcp__ashare-arena__emotion_get", {})
        == "emotion_get"
    )
    # 自建脚本：Bash + `python tools/<name>.py`，且 name 已由 owner 授权。
    assert (
        canonical_tool_name(
            "Bash",
            {"command": "python tools/emotion_probe.py --date 2026-12-15"},
            granted,
        )
        == "emotion_probe"
    )
    # Codex 的 argv 形状。
    assert (
        canonical_tool_name(
            "shell",
            ["bash", "-lc", "python3 tools/emotion_probe.py"],
            granted,
        )
        == "emotion_probe"
    )


def test_canonical_tool_name_refuses_unlisted_or_shell_chained_scripts() -> None:
    granted = ("emotion_probe",)

    # 未授权脚本只是普通 shell 命令，不能算调了任何工具。
    assert canonical_tool_name("Bash", {"command": "python tools/other.py"}, granted) == "Bash"
    # 授权名与内置 MCP 名冲突时，本地同名脚本不能冒名。
    assert (
        canonical_tool_name(
            "Bash",
            {"command": "python tools/emotion_get.py"},
            ("emotion_get",),
        )
        == "Bash"
    )
    # 串联/重定向等命令不当作单脚本，避免靠 `&&` 夹带。
    assert (
        canonical_tool_name(
            "Bash",
            {"command": "python tools/emotion_probe.py && rm -rf out"},
            granted,
        )
        == "Bash"
    )
    # 非 shell 工具名不受影响。
    assert canonical_tool_name("quote_get", {}, granted) == "quote_get"
