"""周度承诺（`cadence=weekly`）与既有节奏回归（item 583）。

口径：
- `cadence_weekday` 是北京时间 ISO 周几（1=周一…7=周日），时刻取 `due_at` 的北京时间墙钟；
- `due_at` 是「最早锚点」：首次触发取 `>= due_at` 的最近一个配置周几，若当天休市顺延
  到下一个交易日（如国庆）；下一次从下一周配置周几重新计算，不沿用顺延后的星期；
- `once` / `every_trading_day` 行为不变。

纯领域判定不连库；创建校验与幂等 id 用最小内存仓储。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from app.agent.application.commitments import CreateCommitment
from app.agent.domain.commitment import (
    REASON_SCHEDULING_INVALID,
    REASON_SCHEDULING_TRIGGER_MISMATCH,
    REASON_SCHEDULING_TRIGGER_NOT_TRADING,
    Cadence,
    Commitment,
    CommitmentOccurrence,
    CommitmentScope,
    PersistenceReceipt,
    ReceiptKind,
    SchedulingStatus,
    TimeWindow,
    assess_scheduling,
    evaluate_fulfillment,
    next_occurrence_at,
    occurrence_for,
    weekly_occurrence_date,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

USER = UUID("00000000-0000-0000-0000-0000000000a1")
AGENT = UUID("00000000-0000-0000-0000-0000000000b1")
SCOPE = CommitmentScope(owner_user_id=USER, agent_id=AGENT, room_id=7)
AUTHORIZED = ("market_sentiment", "index_snapshot")
WINDOW = timedelta(minutes=30)


def cn(month: int, day: int, hour: int, minute: int = 0, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=CN_TZ)


def weekly(
    *,
    due_at: datetime | None = None,
    weekday: int | None = 1,
    **overrides: object,
) -> Commitment:
    base: dict[str, object] = {
        "commitment_id": "cmt-weekly",
        "scope": SCOPE,
        "due_at": due_at or cn(3, 6, 14, 30),
        "execution_window": WINDOW,
        "cadence": Cadence.WEEKLY,
        "cadence_weekday": weekday,
        "required_tools": ("market_sentiment",),
        "title": "每周检讨",
    }
    base.update(overrides)
    return Commitment(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 下一次触发与节假日


def test_weekly_next_occurrence_rolls_to_next_weekday_same_clock() -> None:
    commitment = weekly(due_at=cn(3, 6, 14, 30), weekday=1)  # 周五锚点，每周一
    after_friday = cn(3, 6, 15, 0)
    assert next_occurrence_at(commitment, after=after_friday) == cn(3, 9, 14, 30)
    after_monday = cn(3, 9, 15, 0)
    assert next_occurrence_at(commitment, after=after_monday) == cn(3, 16, 14, 30)
    # 恰好等于下一次触发时刻时仍要求严格晚于 after
    assert next_occurrence_at(commitment, after=cn(3, 9, 14, 30)) == cn(3, 16, 14, 30)


def test_weekly_sunday_is_iso_7_and_rolls_to_monday() -> None:
    commitment = weekly(due_at=cn(3, 6, 10, 0), weekday=7)  # 周五锚点，每周日
    # 3/8 是周日（休市），顺延到 3/9 周一
    assert next_occurrence_at(commitment, after=cn(3, 6, 11, 0)) == cn(3, 9, 10, 0)
    assert weekly_occurrence_date(commitment, date(2026, 3, 8)) is None
    assert weekly_occurrence_date(commitment, date(2026, 3, 9)) == date(2026, 3, 9)


def test_weekly_holiday_rolls_to_first_trading_day_and_resets_next_week() -> None:
    # 2026-09-30 周三锚点，每周四；2026-10-01～10-08 国庆休市，10-09 周五复市
    commitment = weekly(due_at=cn(9, 30, 9, 30), weekday=4)
    after_wed = cn(9, 30, 10, 0)
    assert next_occurrence_at(commitment, after=after_wed) == cn(10, 9, 9, 30)
    # 下一次回到下一周配置的周四（10/15），不是从顺延后的周五再 +7 天
    assert next_occurrence_at(commitment, after=cn(10, 9, 10, 0)) == cn(10, 15, 9, 30)
    assert next_occurrence_at(commitment, after=cn(10, 15, 10, 0)) == cn(10, 22, 9, 30)


def test_weekly_occurrence_for_respects_configured_weekday_and_holiday() -> None:
    commitment = weekly(due_at=cn(9, 30, 9, 30), weekday=4)
    assert occurrence_for(commitment, date(2026, 10, 1)) is None  # 配置周几但休市
    assert occurrence_for(commitment, date(2026, 10, 9)) is not None
    assert occurrence_for(commitment, date(2026, 10, 8)) is None
    monday = weekly(due_at=cn(3, 6, 9, 30), weekday=1)
    assert occurrence_for(monday, date(2026, 3, 9)).occurrence_at == cn(3, 9, 9, 30)
    assert occurrence_for(monday, date(2026, 3, 10)) is None
    # 锚点之前的配置周几不算生效期
    later = weekly(due_at=cn(3, 11, 9, 30), weekday=1)  # 周三锚点
    assert occurrence_for(later, date(2026, 3, 9)) is None
    assert occurrence_for(later, date(2026, 3, 16)) is not None


def test_weekly_timezone_uses_beijing_wall_clock() -> None:
    # UTC 2026-03-06 01:30 = 北京时间 09:30 周五；周度取北京墙钟 09:30
    utc_due = datetime(2026, 3, 6, 1, 30, tzinfo=UTC)
    commitment = weekly(due_at=utc_due, weekday=1)
    assert next_occurrence_at(commitment, after=cn(3, 6, 10, 0)) == cn(3, 9, 9, 30)
    occ = occurrence_for(commitment, date(2026, 3, 9))
    assert occ is not None and occ.occurrence_at == cn(3, 9, 9, 30)
    # UTC 前一日 16:30 已是北京时间次日 00:30：跨日按北京日期取周几
    crossing = weekly(due_at=datetime(2026, 3, 5, 16, 30, tzinfo=UTC), weekday=1)
    assert next_occurrence_at(crossing, after=cn(3, 6, 1, 0)) == cn(3, 9, 0, 30)


# ---------------------------------------------------------------- 既有节奏回归


def test_once_and_every_trading_day_unchanged() -> None:
    once = Commitment(
        commitment_id="cmt-once",
        scope=SCOPE,
        due_at=cn(3, 6, 9, 30),
        execution_window=WINDOW,
        cadence=Cadence.ONCE,
    )
    assert next_occurrence_at(once, after=cn(3, 5, 10, 0)) == cn(3, 6, 9, 30)
    assert next_occurrence_at(once, after=cn(3, 6, 9, 30)) is None

    daily = Commitment(
        commitment_id="cmt-daily",
        scope=SCOPE,
        due_at=cn(3, 6, 9, 30),  # 周五
        execution_window=WINDOW,
        cadence=Cadence.EVERY_TRADING_DAY,
    )
    assert next_occurrence_at(daily, after=cn(3, 6, 10, 0)) == cn(3, 9, 9, 30)
    holiday_daily = replace(daily, due_at=cn(9, 30, 14, 30))
    assert next_occurrence_at(holiday_daily, after=cn(9, 30, 15, 0)) == cn(10, 9, 14, 30)
    assert occurrence_for(daily, date(2026, 3, 7)) is None  # 周六
    assert occurrence_for(daily, date(2026, 3, 9)).occurrence_at == cn(3, 9, 9, 30)


# ---------------------------------------------------------------- assess_scheduling


def _receipt(commitment: Commitment, stored: datetime) -> PersistenceReceipt:
    return PersistenceReceipt(
        kind=ReceiptKind.AGENDA_ITEM,
        agenda_id=1,
        stored_due_at=stored,
        cadence=commitment.cadence,
        next_trigger_at=stored,
    )


def test_assess_weekly_scheduled_with_pending_agenda() -> None:
    commitment = weekly(due_at=cn(3, 6, 9, 30), weekday=1)
    verdict = assess_scheduling(
        commitment,
        _receipt(commitment, cn(3, 9, 9, 30)),
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is True
    assert verdict.status is SchedulingStatus.SCHEDULED
    assert verdict.next_trigger_at == cn(3, 9, 9, 30)

    # 国庆顺延后的触发行也算已安排
    holiday = weekly(due_at=cn(9, 30, 9, 30), weekday=4)
    verdict = assess_scheduling(
        holiday,
        _receipt(holiday, cn(10, 9, 9, 30)),
        now=cn(9, 28, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert verdict.scheduled is True


def test_assess_weekly_rejects_bad_definition_and_bad_trigger() -> None:
    missing_weekday = weekly(weekday=None)
    missing_verdict = assess_scheduling(
        missing_weekday,
        _receipt(missing_weekday, cn(3, 9, 14, 30)),
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert missing_verdict.status is SchedulingStatus.INVALID
    assert REASON_SCHEDULING_INVALID in missing_verdict.reasons

    nonweekly_with_weekday = replace(weekly(), cadence=Cadence.ONCE, cadence_weekday=1)
    bad_verdict = assess_scheduling(
        nonweekly_with_weekday,
        _receipt(nonweekly_with_weekday, cn(3, 6, 14, 30)),
        now=cn(3, 5, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert bad_verdict.status is SchedulingStatus.INVALID

    commitment = weekly(due_at=cn(9, 30, 9, 30), weekday=4)
    holiday_trigger = assess_scheduling(
        commitment,
        _receipt(commitment, cn(10, 1, 9, 30)),
        now=cn(9, 28, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert holiday_trigger.status is SchedulingStatus.NOT_SCHEDULED
    assert REASON_SCHEDULING_TRIGGER_NOT_TRADING in holiday_trigger.reasons

    wrong_weekday = weekly(due_at=cn(3, 6, 9, 30), weekday=1)
    wrong_verdict = assess_scheduling(
        wrong_weekday,
        _receipt(wrong_weekday, cn(3, 10, 9, 30)),
        now=cn(3, 6, 10, 0),
        authorized_read_only_tools=AUTHORIZED,
    )
    assert wrong_verdict.status is SchedulingStatus.NOT_SCHEDULED
    assert REASON_SCHEDULING_TRIGGER_MISMATCH in wrong_verdict.reasons


def test_weekly_occurrence_mismatch_rejects_wrong_day() -> None:
    commitment = weekly(due_at=cn(3, 6, 9, 30), weekday=1)
    good = CommitmentOccurrence(
        commitment_id=commitment.commitment_id,
        occurrence_at=cn(3, 9, 9, 30),
        deadline=cn(3, 9, 10, 0),
    )
    bad = replace(good, occurrence_at=cn(3, 10, 9, 30), deadline=cn(3, 10, 10, 0))
    verdict = evaluate_fulfillment(
        commitment,
        bad,
        now=cn(3, 10, 10, 5),
        declarations=(),
    )
    assert verdict.status.value == "invalid"


# ---------------------------------------------------------------- 创建校验与首次触发


class _CommitmentRepo:
    def __init__(self) -> None:
        self.commitments: dict[str, Commitment] = {}
        self.created: list[dict] = []
        self.ensured: list[dict] = []
        self._agenda_seq = 0

    async def list_readonly_tool_names(self, agent_id: UUID) -> list[str]:
        return ["market_sentiment"]

    async def get_commitment(self, commitment_id: str) -> Commitment | None:
        return self.commitments.get(commitment_id)

    async def create_commitment(self, **kwargs) -> Commitment:
        self.created.append(kwargs)
        commitment = Commitment(
            commitment_id=kwargs["commitment_id"],
            scope=CommitmentScope(
                owner_user_id=kwargs["owner_user_id"],
                agent_id=kwargs["agent_id"],
                room_id=kwargs["room_id"],
            ),
            due_at=kwargs["due_at"],
            execution_window=timedelta(seconds=kwargs["execution_window_seconds"]),
            cadence=kwargs["cadence"],
            cadence_weekday=kwargs["cadence_weekday"],
            required_tools=kwargs["required_tools"],
            required_artifacts=kwargs["required_artifacts"],
            data_window=(
                TimeWindow(kwargs["data_window_start"], kwargs["data_window_end"])
                if kwargs["data_window_start"] is not None
                else None
            ),
            source_message_id=kwargs["source_message_id"],
            reply_message_id=kwargs["reply_message_id"],
            title=kwargs["title"],
            created_by=kwargs["created_by"],
        )
        self.commitments[commitment.commitment_id] = commitment
        return commitment

    async def ensure_commitment_agenda(
        self,
        *,
        agent_id: UUID,
        commitment_id: str,
        kind,
        question: str,
        due_at: datetime,
        priority: int,
        created_by: str,
    ):
        from app.agent.domain.models import AgendaItem, AgendaStatus

        self._agenda_seq += 1
        item = AgendaItem(
            id=self._agenda_seq,
            agent_id=agent_id,
            kind=kind,
            question=question,
            due_at=due_at,
            priority=priority,
            status=AgendaStatus.PENDING,
            created_by=created_by,
            commitment_id=commitment_id,
        )
        self.ensured.append({"commitment_id": commitment_id, "due_at": due_at})
        return item

    async def commit(self) -> None:
        return None


async def _create(repo: _CommitmentRepo, **overrides):
    kwargs = {
        "agent_id": AGENT,
        "owner_user_id": USER,
        "room_id": 7,
        "title": "每周检讨持仓",
        "due_at": cn(3, 6, 9, 30),
        "cadence": Cadence.WEEKLY,
        "cadence_weekday": 1,
        "now": cn(3, 2, 10, 0),
    }
    kwargs.update(overrides)
    return await CreateCommitment(repo).execute(**kwargs)


async def test_create_weekly_validates_weekday() -> None:
    repo = _CommitmentRepo()
    with pytest.raises(InvalidArgument) as missing:
        await _create(repo, cadence_weekday=None)
    assert missing.value.code == "commitment.invalid_cadence_weekday"
    for bad in (0, 8, True):
        with pytest.raises(InvalidArgument) as exc:
            await _create(repo, cadence_weekday=bad)
        assert exc.value.code == "commitment.invalid_cadence_weekday"
    with pytest.raises(InvalidArgument) as extra:
        await _create(repo, cadence=Cadence.EVERY_TRADING_DAY, cadence_weekday=1)
    assert extra.value.code == "commitment.invalid_cadence_weekday"
    with pytest.raises(InvalidArgument, match="cadence"):
        await _create(repo, cadence="monthly")
    assert repo.created == [] and repo.ensured == []


async def test_create_weekly_persists_weekday_and_schedules_first_occurrence() -> None:
    repo = _CommitmentRepo()
    fact = await _create(repo, due_at=cn(3, 6, 9, 30), cadence_weekday=1)
    assert repo.created[0]["cadence_weekday"] == 1
    # 首次触发落在下一个配置周几 3/9 周一 09:30
    assert repo.ensured[0]["due_at"] == cn(3, 9, 9, 30)
    assert fact["commitment"]["cadence_weekday"] == 1
    assert fact["commitment"]["cadence"] == "weekly"
    assert fact["next_trigger_at"] == "2026-03-09T09:30:00+08:00"
    assert fact["scheduled"] is True


async def test_weekly_id_stability_includes_weekday() -> None:
    repo_a, repo_b, repo_c = _CommitmentRepo(), _CommitmentRepo(), _CommitmentRepo()
    a = await _create(repo_a, cadence_weekday=1)
    b = await _create(repo_b, cadence_weekday=1)
    c = await _create(repo_c, cadence_weekday=2)
    assert a["commitment"]["commitment_id"] == b["commitment"]["commitment_id"]
    assert a["commitment"]["commitment_id"] != c["commitment"]["commitment_id"]
    assert a["agenda_id"] != 0


async def test_create_weekly_holiday_first_trigger_shifts_to_reopen() -> None:
    repo = _CommitmentRepo()
    # 2026-09-28 周一创建；锚点 09-30 周三，每周四 → 10-01 国庆休市顺延到 10-09 复市
    fact = await _create(
        repo,
        due_at=cn(9, 30, 9, 30),
        cadence_weekday=4,
        now=cn(9, 28, 10, 0),
    )
    assert repo.ensured[0]["due_at"] == cn(10, 9, 9, 30)
    assert fact["next_trigger_at"] == "2026-10-09T09:30:00+08:00"
    assert fact["scheduled"] is True
