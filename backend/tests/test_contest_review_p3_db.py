"""PR #314 顺带 P3 回归（真库 + 纯用例）：去重 / 事件标记 / 命名消歧。"""

from __future__ import annotations

import uuid
from collections import Counter
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contest_autonomy import ContestSessionClose, ContestSessionOpen
from app.competition.application.contests import GetLeaderboard
from app.competition.domain.models import (
    CONTEST_SESSION_CLOSE_EVENT,
    CONTEST_SESSION_OPEN_EVENT,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from tests.calendar_fixtures import FakeCalendarPort, close_round_gate
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _create_contest,
    _insert_entries_accounts,
    _seed_agents,
    _trading,
    _write_snapshot,
)
from tests.test_contest_stale_valuation_db import _add_position, _SparseQuotes

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _code(idx: int) -> str:
    return f"{600000 + idx:06d}"


async def _events(contest_id: int, event_type: str) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT payload FROM event WHERE type = :type "
                    "AND subject_id = :cid ORDER BY id"
                ),
                {"type": event_type, "cid": str(contest_id)},
            )
        ).all()
    return [dict(row[0]) for row in rows]


async def test_frozen_leaderboard_gaps_are_deduplicated() -> None:
    """冻结榜 gaps 出口去重：同一 `{code}:quote.missing` 只出现一次。

    红点：两个账户持有**同一只停牌代码**时，首版按行追加 gap，榜单末尾出现重复项，
    agent/对账按 gap 计数会把它当成两次独立故障。
    """
    tag = f"i314p3dedup-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=False)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        final_day = previous_trading_day(now_cn().date())
        shared_code = _code(9)
        for idx, row in enumerate(seeded):
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=idx + 1,
                return_pct="0.010000",
                equity="101000.00",
                stale_codes=[shared_code],
            )
        # 走真实结算把赛事推入冻结态（冻结榜才读 leaderboard_snapshot）。
        from app.competition.application.contests import SettleContest

        async with session_scope() as session:
            await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
                FakeCalendarPort([final_day]),
            ).execute(contest_id=contest_id)
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
            ).execute(contest_id=contest_id, limit=200)
        gaps = result.fact["gaps"]
        assert gaps.count(f"{shared_code}:quote.missing") == 1, (
            f"冻结榜同一代码 gap 重复：{gaps}"
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def _share_one_suspended_code(accounts: dict[int, uuid.UUID], shared_code: str) -> None:
    """把每户的原始持仓改成同一只停牌代码，并各补一只健康持仓（≥2 只 → 部分缺失）。

    原 harness 每人唯一代码，`_SparseQuotes({code})` 只会让一户缺一行，去重断言天然
    空转（增量复评 P3-2）。改成两户同码才具备证伪能力。
    """
    for idx in sorted(accounts):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE oms_position SET code = :code WHERE account_id = :acc"),
                {"code": shared_code, "acc": accounts[idx]},
            )
            await session.commit()
        await _add_position(accounts[idx], f"{600000 + 100 + idx:06d}")


async def test_session_close_event_carries_stale_marker_and_summary_dedupes() -> None:
    """收盘事件带标记；两户同持一只停牌票时，summary gaps 只出现一次。

    红点（增量复评 P3-2）：旧版用例每户唯一代码，去重断言天然只出现一次、不可能失败；
    本版两户同码，未去重时 summary gaps 会重复。
    """
    tag = f"i314p3pclose-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        code = _code(9)
        await _share_one_suspended_code({1: accounts[1], 2: accounts[2]}, code)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({code})),
            ).execute(**close_round_gate())
        counts = Counter(summary["gaps"])
        assert counts[f"{code}:quote.missing"] == 1, f"收盘 gaps 重复：{summary['gaps']}"
        events = await _events(contest_id, CONTEST_SESSION_CLOSE_EVENT)
        assert len(events) == 2
        for event in events:
            assert "stale" in event and "stale_codes" in event
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_live_leaderboard_dedupes_shared_code_gap_after_close() -> None:
    """实时榜（收盘后可见代码）两户同持一只停牌票时，代码级 gap 只出现一次。

    红点（增量复评 P3-1）：冻结榜/巡检做了 `dict.fromkeys`，实时榜漏了——agent 按
    gap 计数会把一次故障读成 N 次。
    """
    tag = f"i314p3live-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        code = _code(9)
        await _share_one_suspended_code({1: accounts[1], 2: accounts[2]}, code)
        closed = now_cn().replace(hour=16, minute=0, second=0, microsecond=0)
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({code})),
            ).execute(contest_id=contest_id, limit=200, now=closed)
        gaps = result.fact["gaps"]
        assert gaps.count(f"{code}:quote.missing") == 1, f"实时榜同一代码 gap 重复：{gaps}"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_live_leaderboard_outage_gap_appears_once() -> None:
    """一次源故障在实时榜 gaps 里只出现一次 `quote.unavailable`（不是按账户重复 N 次）。

    红点（增量复评 P3-1）：P2 修法把整体故障的唯一痕迹搬到顶层 gap，实时榜却按账户
    重复——「一次源故障」和「N 次故障」对 agent 又变得无法区分。
    """

    class _AlwaysFail:
        async def quotes(self, codes: list[str]):
            raise RuntimeError("market source down")

    tag = f"i314p3liveout-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_AlwaysFail()),
            ).execute(contest_id=contest_id, limit=200)
        gaps = result.fact["gaps"]
        assert gaps.count("quote.unavailable") == 1, f"一次源故障被重复计数：{gaps}"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_session_open_event_marks_baseline_suspension() -> None:
    """盘前事件带 stale：昨日名次快照里有停牌代码时，agent 早上就该知道。

    红点：首片只给 `session_close` / `eliminated` 加了 stale，
    `session_open` / `rank_moved` 也在手边有同一份净值却没有带标记。
    数据来自 `get_latest_rank_snapshots` 读回的 `record.stale_codes`（首片已落库）。
    """
    tag = f"i314p3popen-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        code = _code(1)
        # 昨日快照（含停牌代码），今天盘前作业会读到它重建昨排名。
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=previous_trading_day(now_cn().date()),
            rank=1,
            return_pct="0.010000",
            equity="101000.00",
            stale_codes=[code],
        )
        async with session_scope() as session:
            await ContestSessionOpen(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
            ).execute()
        events = await _events(contest_id, CONTEST_SESSION_OPEN_EVENT)
        assert len(events) == 1
        assert events[0]["stale"] is True
        assert events[0]["stale_codes"] == [code]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_rank_moved_event_carries_stale_marker() -> None:
    """名次变化事件带 stale：当日行里的 `stale_codes` 已在手，不该漏标。

    红点：首片只给 `session_close` / `eliminated` 加了标记，`rank_moved` 漏了。
    payload 里的 `agent_id` 经 JSONB 往返是字符串，按 UUID 查会静默取不到（本用例按
    `str()` 对齐，并硬断言事件必须存在，避免空转）。
    """
    tag = f"i314p3rank-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # idx2 补一只健康持仓：今日 snapshot 若整批零可用行会按 P2-1 定案记源故障、
        # 丢掉 stale 标记（单持仓账户反向缺口），这里要的是「部分缺失」形态。
        await _add_position(accounts[2], _code(9))
        code = _code(2)
        # 昨日快照：idx1 第 4、idx2 第 5；今日两人净值都涨到 101100/101000，
        # 名次变 1/2（跨 ±3 阈值），触发 rank_moved。今日 source 对 600002 无行情，
        # 于是 idx2 当日行的 stale_codes=[600002]，事件应把它带出来。
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=previous_trading_day(now_cn().date()),
            rank=4,
            return_pct="0.030000",
            equity="103000.00",
        )
        await _write_snapshot(
            contest_id,
            seeded[1]["agent_id"],
            trade_date=previous_trading_day(now_cn().date()),
            rank=5,
            return_pct="0.020000",
            equity="102000.00",
            stale_codes=[code],
        )
        async with session_scope() as session:
            await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({code})),
            ).execute(**close_round_gate())
        events = await _events(contest_id, "contest.rank_moved")
        assert events, "用例前提：应有 rank_moved 事件"
        by_agent = {str(item["agent_id"]): item for item in events}
        moved = by_agent.get(str(seeded[1]["agent_id"]))
        assert moved is not None, f"停牌户应有 rank_moved 事件，实际 {list(by_agent)}"
        assert moved["stale"] is True
        assert moved["stale_codes"] == [code]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])
