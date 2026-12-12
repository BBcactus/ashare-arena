"""PR #314 P2 回归：行情源整体故障**不是**停牌/退市，不许写进 stale_codes（真库）。

correctness 评审 P2：#314 首版在 `quote.unavailable`（行情端口整体抛错）时，把整户每一只
票都当成「无行情」写进 `stale_codes` 并落库。新列只存代码数组、不含原因，事后与单只票
停牌/退市**完全无法区分**——与 docs/contest-config.md「人工确认流程」第 1 步（先看是哪种）
直接相反。

定案修法（不新增迁移列）：`quote.unavailable` 是**源故障**，用顶层 gap 表达；
`{code}:quote.missing` + `stale_codes` 只表示**单只票没有行情行**（停牌/退市/源里没有），
两者互斥。故障域按账户隔离的语义（#313 P1-1）保持不变。

为什么真库：要验证「收盘落进 `leaderboard_snapshot.stale_codes` 的是什么」以及
「重放结算回执怎么区分」——假 repo 只能证明字段赋值，证不出持久化列被污染没有。

造数沿用 `tests/test_competition_audit_p2b2_db.py` 的 harness。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contest_autonomy import ContestSessionClose
from app.competition.application.contests import (
    GetLeaderboard,
    ScanContestBusts,
    SettleContest,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _create_contest,
    _end_contest,
    _insert_entries_accounts,
    _seed_agents,
    _trading,
    _write_snapshot,
)
from tests.test_contest_stale_valuation_db import _SparseQuotes

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _code(idx: int) -> str:
    return f"{600000 + idx:06d}"


async def _snapshot_stale_codes(contest_id: int) -> list[tuple[uuid.UUID, list[str]]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, stale_codes FROM leaderboard_snapshot "
                    "WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [(row[0], list(row[1] or [])) for row in rows]


# ---------------------------------------------------------------- P2：两类缺口互斥


async def test_snapshot_outage_does_not_mark_every_position_as_suspended() -> None:
    """逐账户 `snapshot()`：行情整体抛错时只记 `quote.unavailable`，不写 stale_codes。

    红点：首版在 except 后仍对每只票走 `quote is None` 分支，
    既追加 `{code}:quote.missing`、又把代码写进 `stale_codes`，
    让一次源故障看起来像「这个账户全部持仓都停牌了」。
    """
    tag = f"i314p2outage-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        snap = await _trading(_AlwaysFail()).snapshot(accounts[1])
        assert snap is not None
        assert "quote.unavailable" in snap.gaps
        assert snap.stale_codes == (), "整体故障不应把每只票标成停牌/退市形态"
        assert snap.stale is False
        assert all(item.stale is False for item in snap.positions_detail)
        assert not any(":quote.missing" in gap for gap in snap.gaps), (
            "整体故障不该同时冒出单票缺行 gap（人工确认流程第 1 步要靠它区分）"
        )
        # 估值口径不变：仍按 last_price 计。
        assert snap.equity == Decimal("101000.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bulk_outage_does_not_mark_accounts_as_suspended() -> None:
    """批量 `snapshots_bulk()`：整批失败 → 逐账户重试也失败时，同样不写 stale_codes。

    与逐账户路径同口径（#314 首版的一致性护栏要继续成立）；#313 的「毒码只降级毒户」
    故障域语义不动——这里用的是**所有账户都失败**的真整体故障。
    """
    tag = f"i314p2bulk-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            def __init__(self) -> None:
                self.calls: list[list[str]] = []

            async def quotes(self, codes: list[str]):
                self.calls.append(list(codes))
                raise RuntimeError("market source down")

        market = _AlwaysFail()
        snaps = await _trading(market).snapshots_bulk([accounts[1], accounts[2]])
        for account_id in (accounts[1], accounts[2]):
            snap = snaps[account_id]
            assert snap is not None
            assert "quote.unavailable" in snap.gaps
            assert snap.stale_codes == (), f"账户 {account_id} 的整体故障被误标成停牌"
            assert snap.stale is False
            assert not any(":quote.missing" in gap for gap in snap.gaps)
        # 整批 1 次 + 每账户各 1 次重试（#313 故障域收窄结构未变）。
        assert len(market.calls) == 3
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_single_stock_missing_still_marks_stale_after_outage_fix() -> None:
    """反向护栏：单只票无行情仍照常标 stale_codes（不能为了修 P2 把 P2-15 一起砍掉）。"""
    tag = f"i314p2single-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        code = _code(1)
        snap = await _trading(_SparseQuotes({code})).snapshot(accounts[1])
        assert snap is not None
        assert snap.stale_codes == (code,)
        assert f"{code}:quote.missing" in snap.gaps
        assert "quote.unavailable" not in snap.gaps
        assert snap.positions_detail[0].stale is True
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_close_job_does_not_persist_outage_as_suspension() -> None:
    """收盘作业：整体故障落库的 `stale_codes` 必须是 `[]`，gaps 只有 quote.unavailable。

    这是 P2 的核心危害——列一旦污染，结算与冻结榜事后就把它读成「那天全员停牌」。
    """
    tag = f"i314p2close-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_AlwaysFail()),
            ).execute()
        assert "quote.unavailable" in summary["gaps"]
        assert not any(":quote.missing" in gap for gap in summary["gaps"])
        stored = dict(await _snapshot_stale_codes(contest_id))
        for row in seeded:
            assert stored.get(row["agent_id"]) == [], (
                "行情源整体故障被永久写成停牌/退市标记"
            )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_leaderboard_and_settlement_replay_distinguish_outage_from_suspension() -> None:
    """榜单与结算重放：整体故障只出 quote.unavailable，单票停牌仍出 {code}:quote.missing。

    两种形态在**同一张榜单/同一份结算回执**里共存时必须可区分，这正是人工确认流程
    第 1 步的依据。冻结榜读的是持久列，所以先把整批失败的账户写成空 `stale_codes`。
    """
    tag = f"i314p2replay-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("6000.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = now_cn().date() - timedelta(days=1)
        suspended = _code(2)
        # idx1 整体故障（stale_codes 空）、idx2 单票停牌（stale_codes 有代码）。
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=final_day,
            rank=1,
            return_pct="0.011000",
            equity="101100.00",
            stale_codes=[],
        )
        await _write_snapshot(
            contest_id,
            seeded[1]["agent_id"],
            trade_date=final_day,
            rank=2,
            return_pct="0.010000",
            equity="101000.00",
            stale_codes=[suspended],
        )
        async with session_scope() as session:
            receipt = await SettleContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading(_SparseQuotes(set()))
            ).execute(contest_id=contest_id)
        assert f"{suspended}:quote.missing" in receipt["gaps"]
        assert "quote.unavailable" not in receipt["gaps"], (
            "结算只能从快照列还原降级代码；源故障没有随行标记，不该凭空出现"
        )
        paid_by_agent = {item["agent_id"]: item for item in receipt["paid"]}
        assert paid_by_agent[seeded[0]["agent_id"]]["stale_codes"] == []
        assert paid_by_agent[seeded[1]["agent_id"]]["stale_codes"] == [suspended]

        async with session_scope() as session:
            frozen = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
            ).execute(contest_id=contest_id, limit=200)
        assert f"{suspended}:quote.missing" in frozen.fact["gaps"]
        rows = {row["agent_id"]: row for row in frozen.fact["items"]}
        assert rows[seeded[0]["agent_id"]]["stale"] is False
        assert rows[seeded[1]["agent_id"]]["stale_codes"] == [suspended]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bust_scan_outage_keeps_per_code_gap_out() -> None:
    """爆仓巡检：整体故障触线时同样只出 quote.unavailable，不把持仓代码写成停牌。"""
    tag = f"i314p2bust-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            await session.execute(
                text("UPDATE capital_account SET cash = 0 WHERE id = :id"),
                {"id": accounts[1]},
            )
            await session.commit()

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        async with session_scope() as session:
            result = await ScanContestBusts(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_AlwaysFail()),
            ).execute()
        assert "quote.unavailable" in result["gaps"]
        assert not any(":quote.missing" in gap for gap in result["gaps"])
        assert len(result["eliminated"]) == 1
        hit = result["eliminated"][0]
        assert hit["stale"] is False
        assert hit["stale_codes"] == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])
