"""结算前置校验：赛末最后一个交易日必须有冻结快照（roadmap #21 / Orca 跟踪项 114）。

为什么必须真库：这条闸门直接决定「发不发钱、按哪一天发」。结算只读
`leaderboard_snapshot` 里 `trade_date <= end_date` 的最后一条快照——15:10 收盘作业
漏掉 end_date 前最后一个交易日、但更早有快照时，旧实现会按更早的冻结日**静默发奖**，
名次与奖金双偏却不报错。这里用真仓储 + 真适配器复现五种形态：

1. 末日缺失（主形态）→ `settlement.final_day_snapshot_missing`，settled_at 未写、
   无奖金/战绩落库；
2. 末日齐全 → 正常结算，名次/奖金与既有冻结口径一致；
3. `end_date` 非交易日（周末/节假日）→ expected 取此前最近交易日：该日有快照则成功，
   只有更早则同一错误码拒绝；
4. `only_archived_entries` 崩溃重放 → 完成收口 + 回执 gaps 报同一码，不重复发奖；
5. 日历不可用（空日历 / 端口抛错）→ `settlement.calendar_unavailable`，fail closed。
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contests import SettleContest
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.trading_days import (
    is_trading_day as offline_is_trading_day,
)
from app.marketdata.domain.trading_days import (
    previous_trading_day,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import now_cn
from tests.calendar_fixtures import FakeCalendarPort, UnavailableCalendarPort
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
from tests.test_contest_entry_fee_pool import _trading

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _settle(contest_id: int, calendar, **kwargs) -> dict:
    async with session_scope() as session:
        return await SettleContest(
            SqlContestRepository(session),
            SqlAgentDirectory(),
            _trading(),
            calendar,
        ).execute(contest_id=contest_id, **kwargs)


async def _set_end_date(contest_id: int, end: date) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest SET end_date = :end WHERE id = :cid"),
            {"end": end, "cid": contest_id},
        )
        await session.commit()


def _prev_non_trading_day(day: date) -> date:
    """`day` 之前最近的休市日（周末/节假日，离线休市表可判定）。"""
    cursor = day - timedelta(days=1)
    while offline_is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


async def _seed_two_active(tag: str, *, prize_pool: str = "4000.00") -> tuple[int, list[dict]]:
    seeded = await _seed_agents(tag, 2)
    contest_id = await _create_contest(tag, prize_pool=Decimal(prize_pool))
    await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
    await _end_contest(contest_id)
    return contest_id, seeded


# ---------------------------------------------------------------- 1. 末日缺失（主形态）


async def test_settlement_refuses_when_final_trading_day_snapshot_missing() -> None:
    """end_date=D 是交易日，快照只到 D 的前一日 → 拒绝，且不写任何钱路径事实。"""
    tag = f"i114miss-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag)
        final_day = previous_trading_day(now_cn().date())
        stale_day = final_day - timedelta(days=1)
        await _set_end_date(contest_id, final_day)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale_day,
                rank=row["idx"],
                return_pct="0.1000",
                equity="110000.00",
            )
        # 交易日历：stale_day 与 final_day 都是交易日 → expected=final_day
        calendar = FakeCalendarPort([stale_day, final_day])

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, calendar)

        assert caught.value.code == "settlement.final_day_snapshot_missing"
        assert caught.value.detail == {
            "contest_id": contest_id,
            "end_date": final_day.isoformat(),
            "expected_trade_date": final_day.isoformat(),
            "final_date": stale_day.isoformat(),
            "entries": 2,
        }
        # 拒结算发生在 settled_at 写入之前：幂等锚点不被污染，钱与战绩都没动。
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 2. 末日齐全


async def test_settlement_pays_when_final_trading_day_snapshot_present() -> None:
    """D 有合格快照 → 正常结算，名次与奖金按冻结口径（与既有用例断言对齐）。"""
    tag = f"i114ok-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=final_day,
            rank=1,
            return_pct="0.300000",
            equity="130000.0000",
        )
        await _write_snapshot(
            contest_id,
            seeded[1]["agent_id"],
            trade_date=final_day,
            rank=2,
            return_pct="0.100000",
            equity="110000.0000",
        )

        receipt = await _settle(contest_id, FakeCalendarPort([final_day]))

        assert receipt["already_settled"] is False
        assert await _settled_at(contest_id) is not None
        paid = {agent_id: amount for agent_id, amount in await _prize_ledger(contest_id)}
        assert paid[seeded[0]["agent_id"]] == Decimal("2000.00")  # 第 1 名 50%
        assert paid[seeded[1]["agent_id"]] == Decimal("1200.00")  # 第 2 名 30%
        records = await _records(contest_id)
        assert records[seeded[0]["agent_id"]][1] == 1
        assert records[seeded[1]["agent_id"]][1] == 2
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 3. end_date 非交易日


async def test_settlement_accepts_snapshot_on_previous_trade_day_for_non_trading_end() -> None:
    """end_date 落在非交易日：expected 取之前最近的交易日，该日有快照即成功。"""
    tag = f"i114wknd-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag)
        # 真正落在周末/节假日的 end_date：expected 由离线休市表决定为之前最近交易日。
        end = _prev_non_trading_day(now_cn().date())
        expected = previous_trading_day(end)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=expected,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )

        receipt = await _settle(contest_id, FakeCalendarPort([expected]))

        assert receipt["already_settled"] is False
        assert await _settled_at(contest_id) is not None
        paid = {agent_id: amount for agent_id, amount in await _prize_ledger(contest_id)}
        assert paid[seeded[0]["agent_id"]] == Decimal("2000.00")
        assert paid[seeded[1]["agent_id"]] == Decimal("1200.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settlement_refuses_only_earlier_snapshot_for_non_trading_end() -> None:
    """end_date 非交易日且只有 expected 之前的快照 → 同一新错误码拒绝。"""
    tag = f"i114wkndm-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag)
        end = _prev_non_trading_day(now_cn().date())
        expected = previous_trading_day(end)
        stale_day = previous_trading_day(expected)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale_day,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, FakeCalendarPort([stale_day, expected]))

        assert caught.value.code == "settlement.final_day_snapshot_missing"
        assert caught.value.detail["expected_trade_date"] == expected.isoformat()
        assert caught.value.detail["final_date"] == stale_day.isoformat()
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 4. only_archived 重放


async def test_archived_replay_completes_with_final_day_gap_and_no_double_pay() -> None:
    """全员归档重放：末日缺失也要能完成收口（否则永久卡死），但必须把缺口写进回执。"""
    tag = f"i114replay-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag, prize_pool="1000.00")
        final_day = previous_trading_day(now_cn().date())
        stale_day = final_day - timedelta(days=1)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale_day,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        # 上次结算已在收口提交、末次 commit 前崩溃：账户已归档、settled_at 未写。
        await _archive_contest_accounts(contest_id)
        calendar = FakeCalendarPort([stale_day, final_day])

        receipt = await _settle(contest_id, calendar)

        assert receipt["already_settled"] is False
        assert "settlement.only_archived_entries" in receipt["gaps"]
        assert "settlement.final_day_snapshot_missing" in receipt["gaps"]
        # 收口完成，但归档异常者不发奖、不写战绩（既有的 only_archived 口径）。
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}

        # 重放幂等：already_settled 短路，不重复发奖、不再追加钱流水
        replay = await _settle(contest_id, calendar)
        assert replay["already_settled"] is True
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 5. 日历不可用


@pytest.mark.parametrize(
    "calendar",
    [FakeCalendarPort(), UnavailableCalendarPort()],
    ids=["empty-calendar", "port-raises"],
)
async def test_settlement_fails_closed_when_calendar_unavailable(calendar) -> None:
    """日历取不到 → fail closed（不写 settled_at），绝不「拿不到就跳过校验」。"""
    tag = f"i114cal-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag)
        final_day = previous_trading_day(now_cn().date())
        await _set_end_date(contest_id, final_day)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, calendar)

        assert caught.value.code == "settlement.calendar_unavailable"
        assert caught.value.detail["contest_id"] == contest_id
        assert caught.value.detail["end_date"] == final_day.isoformat()
        assert caught.value.detail["reason"]
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])

# ---------------------------------------------------------------- 6. 离线休市表故障 F-A11


async def _archive_status(contest_id: int, end: date) -> None:
    """置为「已归档未结算」并让 end_date 落在今天之后。

    `end_date >= today` 是关键：`_load_calendar` 在这种情况下直接返回预取日历、
    不再自己算 expected，于是离线休市表的异常会裸露到调用方——评审 F-A11 报的
    「裸 ValueError → 500」正是这条形态（存量归档补偿场次的典型日期形状）。
    """
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest SET status = 'archived', end_date = :end WHERE id = :cid"),
            {"end": end, "cid": contest_id},
        )
        await session.commit()


def _break_offline_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟离线休市表损坏/覆盖越界：回溯上一交易日时抛 ValueError。

    `is_trading_day` 返回 False 才会真正走到 `previous_trading_day`（表损坏时抛错）。
    这两个名字在 `contests` 模块里只被 `_expected_final_date` 使用（全仓 grep 核对），
    所以 monkeypatch 只影响赛末日推算，不会波及结算流程的其它判定。
    """

    def _boom(day: date) -> date:
        raise ValueError(f"从 {day.isoformat()} 往前 30 天内找不到交易日：休市表可能已损坏")

    monkeypatch.setattr(
        "app.competition.application.contests.offline_is_trading_day", lambda d: False
    )
    monkeypatch.setattr(
        "app.competition.application.contests.offline_previous_trading_day", _boom
    )


async def test_offline_table_failure_returns_409_not_500(monkeypatch) -> None:
    """主结算路径算不出赛末日 → 结构化 409，且钱路径一点没动（F-A11）。"""
    _break_offline_table(monkeypatch)
    tag = f"i114offtbl-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag, prize_pool="2000.00")
        final_day = previous_trading_day(now_cn().date())
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        await _archive_status(contest_id, now_cn().date() + timedelta(days=3))

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id, FakeCalendarPort([final_day]))

        assert caught.value.code == "settlement.expected_date_unavailable"
        assert "ValueError" in caught.value.detail["reason"]
        # 409 之前不能有任何资金/事实写入：奖金、战绩、settled_at 全部保持空。
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_offline_table_failure_archived_replay_gap(monkeypatch) -> None:
    """归档重放算不出赛末日 → 记 gap 继续收口，绝不 500（重放不能被日历断掉，F-A11）。"""
    _break_offline_table(monkeypatch)
    tag = f"i114offrp-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_two_active(tag, prize_pool="1000.00")
        final_day = previous_trading_day(now_cn().date())
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        # 上次结算在收口提交前崩溃：账户已归档、settled_at 未写 → 归档重放形态。
        await _archive_contest_accounts(contest_id)
        await _archive_status(contest_id, now_cn().date() + timedelta(days=3))

        receipt = await _settle(contest_id, FakeCalendarPort([final_day]))

        assert receipt["already_settled"] is False
        assert "settlement.only_archived_entries" in receipt["gaps"]
        assert "settlement.expected_date_unavailable" in receipt["gaps"]
        # 收口照常完成（否则该场次永久卡死），但归档异常者照旧不发奖、不写战绩。
        assert await _settled_at(contest_id) is not None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])
