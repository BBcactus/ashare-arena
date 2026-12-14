"""PR #318 评审修复轮的真库回归（F1/F2/F3/F5）。

- F1：日历未覆盖 `end_date` 时不得把 `expected` 静默降级成最近可用日；
  `end_date` 早于日历起点用 `calendar_not_covering_end_date` + reason，不混进不可用。
- F2：`only_archived_entries` 崩溃重放不得因日历取不到/不覆盖而 409。
- F3：全员提前淘汰（含「部分归档 + 其余全淘汰」）必须能收口，不能永久 409。
- F5：日历 IO 必须在赛事行锁之外（另开连接 `FOR UPDATE NOWAIT` 可拿到锁）。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.competition.application.contests import UpdateContest
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.trading_days import (
    is_trading_day as offline_is_trading_day,
)
from app.marketdata.domain.trading_days import (
    previous_trading_day,
)
from app.marketdata.infrastructure.eastmoney import EastmoneyCalendarAdapter
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import CN_TZ, now_cn
from tests.calendar_fixtures import (
    BlockingCalendarPort,
    FakeCalendarPort,
    UnavailableCalendarPort,
)
from tests.test_competition_audit_p2b2_db import (
    _archive_contest_accounts,
    _cleanup,
    _create_contest,
    _end_contest,
    _insert_entries_accounts,
    _prize_ledger,
    _records,
    _seed_agents,
    _settled_at,
    _write_snapshot,
)
from tests.test_contest_final_day_guard_db import (
    _seed_two_active,
    _set_end_date,
    _settle,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _prev_trading_day(day: date) -> date:
    return previous_trading_day(day)


def _prev_non_trading_day(day: date) -> date:
    """`day` 之前最近的休市日（周末/节假日，离线休市表可判定）。"""
    cursor = day - timedelta(days=1)
    while offline_is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


async def _force_entries_status(contest_id: int, status: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest_entry SET status = :s WHERE contest_id = :cid"),
            {"s": status, "cid": contest_id},
        )
        await session.commit()


async def _archive_one(contest_id: int, agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE capital_account SET archived_at = now(), cash = 0, "
                "initial_capital = 0 WHERE contest_id = :cid AND owner_agent_id = :aid"
            ),
            {"cid": contest_id, "aid": agent_id},
        )
        await session.commit()


class _FakeIndexKline:
    """`EastmoneyCalendarAdapter` 的 kline port：只返回给定交易日。"""

    def __init__(self, days: list[date]) -> None:
        self._days = days

    async def get_index_kline(self, code: str, count: int = 2000):
        return [SimpleNamespace(trade_date=day) for day in self._days]


def _real_calendar(days: list[date]) -> EastmoneyCalendarAdapter:
    clock_day = days[-1] + timedelta(days=1)
    clock = datetime(
        clock_day.year, clock_day.month, clock_day.day, 10, 0, tzinfo=CN_TZ
    )
    return EastmoneyCalendarAdapter(_FakeIndexKline(days), clock=lambda: clock)


# ---------------------------------------------------------------- F1 覆盖性


async def test_real_calendar_missing_end_date_fails_as_not_covering() -> None:
    """真实 `TradingCalendar`（指数日线缺 end_date）→ 未覆盖，而不是「非交易日」。

    这条打的是 adapter 级路径：离线休市表说 end_date 是交易日，日历里却没有它，
    守卫必须 fail closed 成 `calendar_not_covering_end_date`，不能回退到更早日期。
    """
    tag = f"i114f1ad-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        prev = end - timedelta(days=1)
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        adapter = _real_calendar([prev])

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, adapter)

        assert caught.value.code == "settlement.calendar_not_covering_end_date"
        assert caught.value.detail["calendar_last"] == prev.isoformat()
        assert caught.value.detail["reason"] == "end_date_missing_from_calendar"
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_lagging_calendar_cannot_revalidate_stale_final_day() -> None:
    """日历只到前一交易日时，旧日快照不得被当成「已覆盖」而发奖（评审攻击面 1）。"""
    tag = f"i114f1lag-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, FakeCalendarPort([stale]))

        assert caught.value.code == "settlement.calendar_not_covering_end_date"
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- F2 重放解耦


@pytest.mark.parametrize(
    "calendar",
    [UnavailableCalendarPort(), FakeCalendarPort()],
    ids=["port-raises", "empty-calendar"],
)
async def test_archived_replay_completes_when_calendar_unavailable(calendar) -> None:
    """崩溃重放不因日历取不到而 409：补 gap 后照常收口，二次重放幂等。"""
    tag = f"i114f2-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = now_cn().date() - timedelta(days=1)
        stale = end - timedelta(days=1)
        contest_id, seeded = await _seed_two_active(tag, prize_pool="1000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _archive_contest_accounts(contest_id)

        receipt = await _settle(contest_id, calendar)

        assert receipt["already_settled"] is False
        assert "settlement.only_archived_entries" in receipt["gaps"]
        assert "settlement.calendar_unavailable" in receipt["gaps"]
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}

        replay = await _settle(contest_id, calendar)
        assert replay["already_settled"] is True
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_archived_replay_completes_when_calendar_not_covering() -> None:
    """日历不覆盖 end_date 也只记 gap，不阻断重放收口。"""
    tag = f"i114f2cov-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag, prize_pool="1000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _archive_contest_accounts(contest_id)

        receipt = await _settle(contest_id, FakeCalendarPort([stale]))

        assert receipt["already_settled"] is False
        assert "settlement.only_archived_entries" in receipt["gaps"]
        assert "settlement.calendar_not_covering_end_date" in receipt["gaps"]
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_archived_replay_flags_calendar_behind_end_date() -> None:
    """`final_date > expected`（非交易日快照）在重放里必须落 gap，不再只是算过的 note。"""
    tag = f"i114f2behind-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_non_trading_day(now_cn().date())
        expected = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag, prize_pool="1000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _archive_contest_accounts(contest_id)

        receipt = await _settle(contest_id, FakeCalendarPort([expected]))

        assert receipt["already_settled"] is False
        assert "settlement.only_archived_entries" in receipt["gaps"]
        assert "settlement.calendar_behind_end_date" in receipt["gaps"]
        assert await _settled_at(contest_id) is not None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- F3 全员提前淘汰


async def test_all_eliminated_before_final_day_settles_with_gap() -> None:
    """全员在末日之前淘汰 → 末日快照结构性不存在，按无竞争报名收口而不是永久 409。"""
    tag = f"i114f3all-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag, prize_pool="4000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="-0.950000",
                equity="5000.0000",
            )
        await _force_entries_status(contest_id, "eliminated")

        receipt = await _settle(contest_id, FakeCalendarPort([stale, end]))

        assert receipt["already_settled"] is False
        assert "settlement.no_active_entries_final_day" in receipt["gaps"]
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_mixed_archived_and_eliminated_settles_without_409() -> None:
    """部分归档 + 其余全淘汰：同样按无竞争报名收口（评审 F3 混合形态）。"""
    tag = f"i114f3mix-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag, prize_pool="4000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _archive_one(contest_id, seeded[0]["agent_id"])
        await _force_entries_status(contest_id, "eliminated")

        receipt = await _settle(contest_id, FakeCalendarPort([stale, end]))

        assert receipt["already_settled"] is False
        assert "settlement.no_active_entries_final_day" in receipt["gaps"]
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- F5 锁窗口


async def test_calendar_fetch_happens_before_contest_row_lock() -> None:
    """日历取数期间赛事行可被另一条连接 `FOR UPDATE NOWAIT` 拿到。"""
    tag = f"i114f5-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    task: asyncio.Task | None = None
    calendar = None
    try:
        end = _prev_trading_day(now_cn().date())
        contest_id, seeded = await _seed_two_active(tag, prize_pool="4000.00")
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        calendar = BlockingCalendarPort([end])
        task = asyncio.create_task(_settle(contest_id, calendar))
        await asyncio.wait_for(calendar.started.wait(), timeout=5)

        async with session_scope() as probe:
            locked = (
                await probe.execute(
                    text("SELECT id FROM contest WHERE id = :cid FOR UPDATE NOWAIT"),
                    {"cid": contest_id},
                )
            ).scalar_one()
        assert locked == contest_id

        calendar.release.set()
        receipt = await asyncio.wait_for(task, timeout=10)
        assert receipt["already_settled"] is False
        assert await _settled_at(contest_id) is not None
    finally:
        if calendar is not None:
            calendar.release.set()
        if task is not None and not task.done():
            task.cancel()
            with pytest.raises((asyncio.CancelledError, Exception)):
                await task
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- G1 非交易日覆盖性


async def _set_entry_status(
    contest_id: int, agent_id: uuid.UUID, status: str
) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE contest_entry SET status = :s "
                "WHERE contest_id = :cid AND agent_id = :aid"
            ),
            {"s": status, "cid": contest_id, "aid": agent_id},
        )
        await session.commit()


async def _finished_event_payload(contest_id: int) -> dict:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT payload FROM event WHERE type='contest.finished' "
                    "AND subject_id = :sid ORDER BY id DESC LIMIT 1"
                ),
                {"sid": str(contest_id)},
            )
        ).scalar_one_or_none()
    return row or {}


async def test_non_trading_end_date_with_lagging_calendar_fails_closed() -> None:
    """周日 end_date + 日历只到周四：expected 必须是周五，缺周五 → 409，不得按周四发奖。"""
    tag = f"i114g1-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_non_trading_day(now_cn().date())
        expected = previous_trading_day(end)
        stale = previous_trading_day(expected)
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, FakeCalendarPort([stale]))

        assert caught.value.code == "settlement.calendar_not_covering_end_date"
        assert caught.value.detail["end_date"] == end.isoformat()
        assert caught.value.detail["expected"] == expected.isoformat()
        assert caught.value.detail["calendar_last"] == stale.isoformat()
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []

        # 补齐日历（含周五）与周五快照后，按真正的末日正常发奖。
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=expected,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        receipt = await _settle(contest_id, FakeCalendarPort([stale, expected]))

        assert receipt["already_settled"] is False
        paid = {agent_id: amount for agent_id, amount in await _prize_ledger(contest_id)}
        assert paid[seeded[0]["agent_id"]] == Decimal("2000.00")
        assert paid[seeded[1]["agent_id"]] == Decimal("1200.00")
        assert await _settled_at(contest_id) is not None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- G2 豁免覆盖日历故障


async def test_waiver_covers_calendar_unavailable() -> None:
    """日历端口故障时，统一豁免仍能放行收口并记 calendar_unknown_waived。"""
    tag = f"i114g2un-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        reason = "日历源故障人工确认"

        receipt = await _settle(
            contest_id,
            UnavailableCalendarPort(),
            accept_final_day_anomaly=True,
            reason=reason,
        )

        assert receipt["already_settled"] is False
        assert "settlement.calendar_unknown_waived" in receipt["gaps"]
        assert receipt["calendar_unknown_waived"] is True
        assert receipt["waiver_reason"] == reason
        # N1：日历坏了也要看得见「按哪一天发奖」与机器判定码。
        assert receipt["expected_trade_date"] == end.isoformat()
        assert receipt["final_date"] == stale.isoformat()
        assert receipt["calendar_code"] == "settlement.calendar_unavailable"
        assert "expected_unavailable_reason" not in receipt
        assert await _settled_at(contest_id) is not None
        paid = {agent_id: amount for agent_id, amount in await _prize_ledger(contest_id)}
        assert paid[seeded[0]["agent_id"]] == Decimal("2000.00")
        assert paid[seeded[1]["agent_id"]] == Decimal("1200.00")
        payload = await _finished_event_payload(contest_id)
        assert payload["calendar_unknown_waived"] is True
        assert payload["reason"] == reason
        assert payload["end_date"] == end.isoformat()
        assert payload["expected_trade_date"] == end.isoformat()
        assert payload["final_date"] == stale.isoformat()
        assert payload["calendar_code"] == "settlement.calendar_unavailable"
        assert payload["entries"] == 2
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_waiver_covers_calendar_not_covering_end_date() -> None:
    """日历未覆盖 end_date 时同样可被统一豁免放行，不再 409。"""
    tag = f"i114g2cov-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        reason = "日历滞后人工确认"

        receipt = await _settle(
            contest_id,
            FakeCalendarPort([stale]),
            accept_final_day_anomaly=True,
            reason=reason,
        )

        assert receipt["already_settled"] is False
        assert "settlement.calendar_unknown_waived" in receipt["gaps"]
        assert receipt["calendar_unknown_waived"] is True
        assert receipt["waiver_reason"] == reason
        # N1：日历未覆盖时同样带 expected/final 与未覆盖判定码。
        assert receipt["expected_trade_date"] == end.isoformat()
        assert receipt["final_date"] == stale.isoformat()
        assert (
            receipt["calendar_code"]
            == "settlement.calendar_not_covering_end_date"
        )
        assert await _settled_at(contest_id) is not None
        payload = await _finished_event_payload(contest_id)
        assert payload["calendar_unknown_waived"] is True
        assert payload["reason"] == reason
        assert payload["end_date"] == end.isoformat()
        assert payload["expected_trade_date"] == end.isoformat()
        assert payload["final_date"] == stale.isoformat()
        assert (
            payload["calendar_code"]
            == "settlement.calendar_not_covering_end_date"
        )
        assert payload["entries"] == 2
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- G3 ACTIVE 缺末日快照


async def test_active_entry_missing_final_snapshot_is_rejected_then_waived() -> None:
    """A ACTIVE 只有 D-1、B 已淘汰有 D：必须 409，不能静默让 A 失去名次/奖金。"""
    tag = f"i114g3-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        stale = _prev_trading_day(end)
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("4000.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        await _set_end_date(contest_id, end)
        active_missing, eliminated, healthy = seeded
        await _write_snapshot(
            contest_id,
            active_missing["agent_id"],
            trade_date=stale,
            rank=1,
            return_pct="0.100000",
            equity="110000.0000",
        )
        await _write_snapshot(
            contest_id,
            eliminated["agent_id"],
            trade_date=end,
            rank=2,
            return_pct="-0.900000",
            equity="10000.0000",
        )
        await _write_snapshot(
            contest_id,
            healthy["agent_id"],
            trade_date=end,
            rank=1,
            return_pct="0.200000",
            equity="120000.0000",
        )
        await _set_entry_status(contest_id, eliminated["agent_id"], "eliminated")

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, FakeCalendarPort([stale, end]))

        assert caught.value.code == "settlement.active_snapshot_missing"
        assert caught.value.detail["expected_trade_date"] == end.isoformat()
        assert caught.value.detail["entries"] == 1
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []

        receipt = await _settle(
            contest_id,
            FakeCalendarPort([stale, end]),
            accept_final_day_anomaly=True,
            reason="A快照漏采人工确认",
        )

        assert receipt["already_settled"] is False
        assert "settlement.active_snapshot_waived" in receipt["gaps"]
        assert receipt["active_snapshot_waived"] == 1
        assert receipt["waiver_reason"] == "A快照漏采人工确认"
        assert await _settled_at(contest_id) is not None
        paid = {agent_id: amount for agent_id, amount in await _prize_ledger(contest_id)}
        assert paid == {healthy["agent_id"]: Decimal("2000.00")}
        records = await _records(contest_id)
        assert active_missing["agent_id"] not in records
        assert eliminated["agent_id"] in records
        assert healthy["agent_id"] in records
        payload = await _finished_event_payload(contest_id)
        assert payload["active_snapshot_waived"] == 1
        assert payload["expected_trade_date"] == end.isoformat()
        assert payload["final_date"] == end.isoformat()
        assert payload["entries"] == 1
        assert payload["reason"] == "A快照漏采人工确认"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- G9 UpdateContest 行锁


class _StaleSettledRepo(SqlContestRepository):
    """模拟锁外读到的旧行：`settled_at` 被读成 None，整行写回会抹掉幂等锚点。"""

    async def get_contest(self, contest_id: int):
        contest = await super().get_contest(contest_id)
        if contest is not None:
            contest.settled_at = None
        return contest


async def test_update_contest_does_not_revert_settled_at() -> None:
    """结算提交后 UpdateContest 必须走行锁重读，不能把 settled_at 整行写回 None。"""
    tag = f"i114g9-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        end = _prev_trading_day(now_cn().date())
        contest_id, seeded = await _seed_two_active(tag)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _settle(contest_id, FakeCalendarPort([end]))
        settled_before = await _settled_at(contest_id)
        assert settled_before is not None

        async with session_scope() as session:
            with pytest.raises(Conflict) as caught:
                await UpdateContest(_StaleSettledRepo(session)).execute(
                    contest_id=contest_id, name="已结算后改名"
                )

        assert caught.value.code == "contest.settled"
        assert await _settled_at(contest_id) == settled_before
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])