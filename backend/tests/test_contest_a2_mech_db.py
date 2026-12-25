"""A2 路线评审 F1–F5 的真库回归（结算审计 / 爆仓巡检 / 日作业 / 榜键 / 审批拒绝）。

这批缺陷全部发生在**事务与并发**的交界处，Fake 证不出来，所以都在临时库上跑真仓储：

- **F1 审计与结算/取消不同事务**：旧形态「用例先 commit，路由再写审计并二次 commit」，
  进程在这两次提交之间崩溃 → 业务已落库、操作者身份永久丢失。修好后审计写失败必须让
  整笔结算回滚（`settled_at` 仍 NULL、收口未生效、审计行不存在）。
- **F2 爆仓巡检与结算并发窗口**：巡检拿的是早先批量读的报名副本，无条件整行写回会把
  结算已落的终态（finished / cancelled）覆盖回 eliminated，并多发一条幽灵
  `contest.eliminated`。修好后靠「状态仍是 active 才写」的条件更新 + 逐场重读 settled_at。
- **F3 日作业没有逐场故障隔离**：裸 `for` + 裸 `await`，第 2 场抛错就让第 3 场整轮不跑、
  异常还逃出作业。修好后 savepoint 隔离 + 失败进回执。
- **F4 `_live_rank_key` 用真值判缺**：`contest_rank_key` 按 `is None` 判缺数据，封装却按
  真值——收益率恰好为 0 的行会被当成缺数据、排到最后、出口拿 `rank=None`。
- **F5 `RejectEntry` 不锁赛事行**：能在结算收口把 pending 置成 cancelled 之后，把自己那份
  陈旧副本写回 rejected，终态被静默覆盖。修好后与 ApproveEntry 抢同一把行锁，串行化后
  按既有语义得到 409。

harness 复用：F1 / F5 用 `test_contest_settlement_db` 的结算造数（真 agent + 冻结快照），
F2 / F3 用 `test_contest_batch_jobs_db` 的批量作业壳与 `test_competition_audit_p2b2_db` 的造数。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.competition.application.agent_exit import (
    ReleaseContestAccountsOnAgentExit,
)
from app.competition.application.audit import AuditRegistrar
from app.competition.application.contest_autonomy import (
    SKIP_BEFORE_REFLECT,
    SKIP_NON_TRADING_DAY,
    ContestSessionClose,
)
from app.competition.application.contests import (
    ApproveEntry,
    CancelContest,
    CancelEntry,
    CreateContest,
    GetLeaderboard,
    JoinContest,
    PushContestAnnouncement,
    RejectEntry,
    ScanContestBusts,
    SetContestPrompt,
    SettleContest,
    TransitionContest,
    UpdateContest,
    WithdrawContest,
    _live_rank_key,
    _validated_amount,
)
from app.competition.domain.models import Contest, ContestStatus, Duration
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.marketdata.domain.trading_days import is_trading_day as offline_is_trading_day
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import combine_cn, now_cn, trade_date_of
from app.system.application.scheduler import DataScheduler, Job
from tests.calendar_fixtures import FakeCalendarPort, close_round_gate
from tests.identity_fixtures import agent_uuid
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _create_contest,
    _insert_entries_accounts,
    _seed_agents,
)
from tests.test_contest_batch_jobs_db import (
    _eliminated_event_count,
    _entry_status,
    _ScopedContestRepository,
    _snapshot_rows,
    _SpyDirectory,
    _SpyTrading,
)
from tests.test_contest_entry_fee_pool import FEE
from tests.test_contest_entry_fee_pool import _create_contest as _create_fee_contest
from tests.test_contest_settlement_db import (
    INITIAL,
    _create_running_contest,
    _drop,
    _end_contest,
    _join,
    _prize_ledger,
    _records,
    _seed_agent,
    _settle,
    _settled_at,
    _trading,
    _write_snapshot,
)
from tests.test_contest_stale_valuation_db import _set_cash, _SparseQuotes
from tests.test_scheduler import _at, _Market

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: 待审批报名用的合成 agent：避开真库里真实 agent，且它不参与估值与发奖。
PENDING_AGENT = agent_uuid(9_990_201)

#: F-A2 竞态编排：红版资金方畅通提交，硬等待它落库；绿版行锁阻塞走超时放行。
#: 值远大于红版提交耗时、又不至于让绿版等死；调试时可临时改小。
RED_HARD_WAIT = 120.0


# ---------------------------------------------------------------- 通用读回


async def _audit_details(action: str, contest_id: int) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(AuditLog.detail).where(
                    AuditLog.action == action,
                    AuditLog.subject_id == str(contest_id),
                )
            )
        ).all()
    return [row[0] for row in rows]


async def _event_count(event_type: str, contest_id: int) -> int:
    async with session_scope() as session:
        return int(
            await session.scalar(
                text(
                    "SELECT count(*) FROM event WHERE type = :t "
                    "AND subject_type = 'contest' AND subject_id = :cid"
                ),
                {"t": event_type, "cid": str(contest_id)},
            )
            or 0
        )


async def _contest_status_and_pool(contest_id: int) -> tuple[str, Decimal]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT status, prize_pool FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).one()
    return row[0], Decimal(str(row[1]))


# ---------------------------------------------------------------- F1


class _FailAudit(SqlContestRepository):
    """审计写入失败（评审 F1）：复现「业务已提交、审计写不进去」的那次崩溃。

    注入点就是用例在 `repo.commit()` 之前调的那个 port 方法——真实现里它是
    `shared.audit.store.record(session, ...)`（`add` + `flush`），失败即本事务失败。
    """

    def __init__(self, session) -> None:
        super().__init__(session)
        self.attempts = 0

    async def record_audit(self, record) -> None:
        self.attempts += 1
        raise RuntimeError("simulated audit write failure")


def _registrar(action: str, contest_id: int) -> AuditRegistrar:
    return AuditRegistrar(
        actor_type="admin",
        actor_id="item-a2-mech",
        action=action,
        subject_type="contest",
        subject_id=str(contest_id),
    )


async def _settle_with_audits(
    contest_id: int, *, repo_factory=None, audits: AuditRegistrar | None
) -> dict:
    async with session_scope() as session:
        repo = (repo_factory or SqlContestRepository)(session)
        base_day = now_cn().date()
        return await SettleContest(
            repo,
            SqlAgentDirectory(),
            _trading(),
            FakeCalendarPort([previous_trading_day(base_day), base_day]),
            audits,
        ).execute(contest_id=contest_id)


async def _seed_settleable_contest(agent: object) -> int:
    """一场可结算的赛：已报名（active + 账户）+ 赛末冻结快照 + 1000 奖金池。"""
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    await _join(contest_id, agent)
    await _end_contest(contest_id)
    await _write_snapshot(
        contest_id,
        agent,
        trade_date=previous_trading_day(now_cn().date()),
        rank=1,
        return_pct="0.2000",
        equity="120000.00",
    )
    return contest_id


async def test_settlement_rolls_back_entirely_when_audit_write_fails() -> None:
    """F1 红→绿：审计写失败 → 结算整体回滚；审计成功 → 与结算同一条事务里落库。

    修复前审计由路由在 `SettleContest` 提交**之后**另写另提交：`record_audit` 这条注入
    根本不会被走到（方法还不存在），结算照常落库而审计缺失——正是评审指出的那个窗口。
    修复后注入点在用例自己的事务里，写失败必须把结算一起带走。

    两件事分开测，是因为**资金与账户收口本就是另一段事务**：`credit` /
    `release_contest_account` 走 `trading_repo_scope()` 独立提交（这条账务边界与主人保留的
    P1-1 同源，本片不动）。所以同一场赛事「失败后再重放」时，账户已被上一次归档，重放拿到
    `settlement.only_archived_entries`、发不出奖——那不是 F1 的判据，而是既有的崩溃形态
    （P1-08 那条重放用例正管它）。这里因此用两场赛：
    ① 失败场——断言赛事侧事实**全部**回到结算前，且审计一条都没有；
    ② 干净场——断言结算成功时审计恰好一条、内容取自本次结算、奖金流水恰好一笔。
    """
    seeded = await _seed_agent(pool_available=INITIAL * 2)
    broken = 0
    clean = 0
    try:
        broken = await _seed_settleable_contest(seeded.agent_id)
        clean = await _seed_settleable_contest(seeded.agent_id)
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            await _settle_with_audits(
                broken,
                repo_factory=_FailAudit,
                audits=_registrar("admin.contest.settle", broken),
            )

        # 赛事侧全部回到结算前
        assert await _settled_at(broken) is None
        status, pool = await _contest_status_and_pool(broken)
        assert status == "running", "审计写失败后赛事不能停在 finished"
        assert pool == Decimal("1000.00"), "奖金池不能在失败的结算里被清掉"
        assert await _entry_status(broken, seeded.agent_id) == "active"
        assert await _records(broken) == {}
        assert await _event_count("contest.finished", broken) == 0
        assert await _audit_details("admin.contest.settle", broken) == [], (
            "失败的结算不能留下审计，也不能留下任何赛事侧事实"
        )

        # 干净场：审计与结算同事务落库
        result = await _settle_with_audits(
            clean, audits=_registrar("admin.contest.settle", clean)
        )
        assert result["already_settled"] is False
        assert len(result["paid"]) == 1, json.dumps(result, default=str)
        assert await _settled_at(clean) is not None
        details = await _audit_details("admin.contest.settle", clean)
        assert len(details) == 1, "结算成功必须留下恰好一条审计（与结算同事务）"
        assert details[0]["eliminated"] == result["eliminated"]
        assert len(details[0]["paid"]) == 1
        assert len(await _prize_ledger(clean)) == 1
    finally:
        await _drop([broken, clean], seeded)


async def test_cancellation_rolls_back_entirely_when_audit_write_fails() -> None:
    """F1 取消侧：审计写失败 → 「终态 + 清池」那次不可逆提交整体回滚。

    取消的终态提交是崩溃窗口最贵的一段（此后结算入口 409、奖金池已清）。审计必须写在它
    之前、同一事务：写失败时赛事仍 running、奖金池没被清、报名没收口。
    """
    seeded = await _seed_agent(pool_available=INITIAL)
    contest_id = 0
    try:
        contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
        await _join(contest_id, seeded.agent_id)
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await CancelContest(
                    _FailAudit(session),
                    _trading(),
                    _registrar("admin.contest.cancel", contest_id),
                ).execute(contest_id=contest_id, reason="数据事故")
        status, pool = await _contest_status_and_pool(contest_id)
        assert status == "running", "审计写失败后赛事不该被留在 cancelled 终态"
        assert pool == Decimal("1000.00"), "奖金池不该在审计失败时被清零"
        assert await _entry_status(contest_id, seeded.agent_id) == "active"
        assert await _audit_details("admin.contest.cancel", contest_id) == []
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------------------- F2


class _SettleDuringCandidateRead(_ScopedContestRepository):
    """候选集读完后把本场改成「已结算」（评审 F2 的并发窗口）。

    走另一条会话提交：本会话只做过 SELECT、没持锁，所以不冲突；`list_unsettled_contests`
    返回的仍是**旧的未结算副本**——正好复现「读到处理之间被结算」。
    """

    def __init__(self, session, contest_ids: list[int]) -> None:
        super().__init__(session, contest_ids)
        self._fired = False

    async def list_unsettled_contests(self):
        rows = await super().list_unsettled_contests()
        if not self._fired and rows:
            self._fired = True
            async with session_scope() as other:
                await other.execute(
                    text(
                        "UPDATE contest SET settled_at = now(), status = 'finished' "
                        "WHERE id = :cid"
                    ),
                    {"cid": rows[0].id},
                )
                await other.commit()
        return rows


class _CloseEntriesDuringScan(_ScopedContestRepository):
    """读到在册报名之后、写淘汰之前，把报名收口成 finished（评审 F2）。"""

    def __init__(self, session, contest_ids: list[int], agent) -> None:
        super().__init__(session, contest_ids)
        self._agent_id = agent
        self._fired = False

    async def list_entries(self, contest_id: int):
        rows = await super().list_entries(contest_id)
        if not self._fired:
            self._fired = True
            async with session_scope() as other:
                await other.execute(
                    text(
                        "UPDATE contest_entry SET status = 'finished' "
                        "WHERE contest_id = :cid AND agent_id = :aid"
                    ),
                    {"cid": contest_id, "aid": self._agent_id},
                )
                await other.execute(
                    text("UPDATE contest SET settled_at = now() WHERE id = :cid"),
                    {"cid": contest_id},
                )
                await other.commit()
        return rows


async def test_bust_scan_skips_contest_settled_after_candidate_read() -> None:
    """F2 红→绿：候选集读完之后赛事被结算 → 本场整场跳过，不估值、不发事件。

    修复前巡检只在 SQL 里过滤过一次 `settled_at IS NULL`，处理时不再复核 → 已结算赛事的
    报名照样被判爆仓、写 eliminated、发 `contest.eliminated`。
    """
    tag = f"a2f2skip-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _set_cash(accounts[1], Decimal("0.00"))  # 0 现金 → 触线爆仓
        trading = _SpyTrading(_SparseQuotes(set()))
        async with session_scope() as session:
            result = await ScanContestBusts(
                _SettleDuringCandidateRead(session, [contest_id]),
                _SpyDirectory(),
                trading,
            ).execute()
        assert result["settled_skips"] == 1
        assert [i["agent_id"] for i in result["eliminated"]] == []
        assert trading.bulk_calls == [], "已结算赛事不该再为其账户取净值"
        assert await _entry_status(contest_id, seeded[0]["agent_id"]) == "active"
        assert await _eliminated_event_count(contest_id, seeded[0]["agent_id"]) == 0
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bust_scan_does_not_overwrite_concurrently_closed_entry() -> None:
    """F2 红→绿：报名在巡检读副本之后被结算收口 → 终态不被覆盖回 eliminated。

    修复前 `save_entry` 是无条件整行写：把 finished 改回 eliminated、并多发一条幽灵事件。
    修复后走「状态仍是 active 才写」的条件更新，0 行即跳过投递，并把痕迹落进 gaps。
    """
    tag = f"a2f2race-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        agent_id = seeded[0]["agent_id"]
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _set_cash(accounts[1], Decimal("0.00"))
        async with session_scope() as session:
            result = await ScanContestBusts(
                _CloseEntriesDuringScan(session, [contest_id], agent_id),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute()
        assert [i["agent_id"] for i in result["eliminated"]] == []
        assert f"agent:{agent_id}.bust.skipped_concurrent_close" in result["gaps"], (
            "并发收口被跳过必须留下可查痕迹，不能静默"
        )
        assert await _entry_status(contest_id, agent_id) == "finished", (
            "结算落的终态不能被巡检覆盖回 eliminated"
        )
        assert await _eliminated_event_count(contest_id, agent_id) == 0, (
            "没真正淘汰就不该发 contest.eliminated 幽灵事件"
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- F3


class _FailSecondContest(_ScopedContestRepository):
    """第 2 场取报名就抛错（评审 F3）：其余场次必须照跑，异常不得外溢。"""

    def __init__(self, session, contest_ids: list[int]) -> None:
        super().__init__(session, contest_ids)
        self._ordered_ids = list(contest_ids)
        self.attempts = 0

    async def list_entries(self, contest_id: int):
        self.attempts += 1
        if contest_id == self._ordered_ids[1]:
            raise RuntimeError("simulated per-contest failure")
        return await super().list_entries(contest_id)


async def _seed_bustable_contests(
    prefix: str, slots: int, *, cash: Decimal
) -> tuple[list[int], dict[int, object], list[str]]:
    """造 `slots` 场 running 赛、每场一人一账户一只唯一代码、现金设成 `cash`。

    每场必须用**各自的子 tag**：`_seed_agents` 按 tag 命名 principal/agent，而
    `uq_agent_name_active` 让同名 agent 只能有一个——同一 tag 造第二次就撞唯一索引。
    返回 (contest_ids, contest_id → agent_id, 子 tag 列表)，清理按子 tag 逐个走。
    """
    contest_ids: list[int] = []
    agent_by_contest: dict[int, object] = {}
    tags: list[str] = []
    for slot in range(slots):
        tag = f"{prefix}{slot}"
        tags.append(tag)
        seeded = await _seed_agents(tag, 1)
        cid = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        contest_ids.append(cid)
        accounts = await _insert_entries_accounts(cid, seeded, with_accounts=True)
        await _set_cash(accounts[1], cash)
        agent_by_contest[cid] = seeded[0]["agent_id"]
    return contest_ids, agent_by_contest, tags


async def _drop_contests(tags: list[str], contest_ids: list[int]) -> None:
    for index, tag in enumerate(tags):
        await _cleanup(tag, [contest_ids[index]] if index < len(contest_ids) else [])


async def test_bust_scan_isolates_a_failing_contest() -> None:
    """F3 红→绿：巡检第 2 场抛错 → 第 1 / 第 3 场照常淘汰，作业返回回执而不是崩掉。

    修复前 `for contest in candidates: await ...` 没有任何隔离：异常直接逃出 `execute`，
    第 3 场这一轮完全没被扫到，调度侧只看到一个失败的作业。
    """
    prefix = f"a2f3scan-{uuid.uuid4().hex[:6]}"
    contest_ids: list[int] = []
    agent_by_contest: dict[int, object] = {}
    tags: list[str] = []
    try:
        # 0 现金 + 100 股 × 11.00 → 净值远低于 -90% 爆仓线，三场都应被判出局。
        contest_ids, agent_by_contest, tags = await _seed_bustable_contests(
            prefix, 3, cash=Decimal("0.00")
        )
        async with session_scope() as session:
            result = await ScanContestBusts(
                _FailSecondContest(session, contest_ids),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute()
        assert [row["contest_id"] for row in result["failed"]] == [contest_ids[1]]
        assert result["failed"][0]["error"] == "RuntimeError"
        eliminated_ids = {i["contest_id"] for i in result["eliminated"]}
        assert eliminated_ids == {contest_ids[0], contest_ids[2]}, (
            "第 2 场失败不能带走第 3 场：其余场次必须照跑"
        )
        for cid in (contest_ids[0], contest_ids[2]):
            assert await _entry_status(cid, agent_by_contest[cid]) == "eliminated"
            assert await _eliminated_event_count(cid, agent_by_contest[cid]) == 1
        # 失败场次：本场的半成品写被 savepoint 回滚，状态没变、事件没发。
        assert await _entry_status(
            contest_ids[1], agent_by_contest[contest_ids[1]]
        ) == "active"
        assert await _eliminated_event_count(
            contest_ids[1], agent_by_contest[contest_ids[1]]
        ) == 0
    finally:
        await _drop_contests(tags, contest_ids)


class _FailEmitForFirstContest(_ScopedContestRepository):
    """在第 1 场「淘汰已写库、事件待投递」之间抛错（评审 F3 的脏写半边）。

    这个点位专打 savepoint：写已经发生、提交还没到，不隔离的话它会被下一场的
    autoflush / 收尾 commit 带进库——库内人已 eliminated、事件却没有。
    """

    def __init__(self, session, contest_ids: list[int]) -> None:
        super().__init__(session, contest_ids)
        self._broken = contest_ids[0]
        self._fired = False

    async def emit(self, event):
        created = await super().emit(event)
        if event.subject_id == str(self._broken) and not self._fired:
            self._fired = True
            raise RuntimeError("simulated failure after elimination write")
        return created


async def test_bust_scan_rolls_back_partial_writes_of_failing_contest() -> None:
    """F3 红→绿（savepoint 半边）：一场在「已写淘汰、未提交」之间抛错 → 该场写整体回滚。

    只把 `except` 退回「不外溢」而不留 savepoint，这条会红：报名停在 eliminated、事件却
    没有，回执还报「跳过」——正是 P2-2 当年给 `AdvanceContestPhases` 立的那条规矩。
    """
    prefix = f"a2f3dirty-{uuid.uuid4().hex[:6]}"
    contest_ids: list[int] = []
    agent_by_contest: dict[int, object] = {}
    tags: list[str] = []
    try:
        contest_ids, agent_by_contest, tags = await _seed_bustable_contests(
            prefix, 2, cash=Decimal("0.00")
        )
        broken, healthy = contest_ids[0], contest_ids[1]
        async with session_scope() as session:
            result = await ScanContestBusts(
                _FailEmitForFirstContest(session, contest_ids),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute()
        assert [row["contest_id"] for row in result["failed"]] == [broken]
        # 脏写被 savepoint 撤回：库里仍是 active，一条事件都没留下。
        assert await _entry_status(broken, agent_by_contest[broken]) == "active", (
            "失败场次的淘汰写必须随 savepoint 一起回滚"
        )
        assert await _eliminated_event_count(broken, agent_by_contest[broken]) == 0
        assert {i["contest_id"] for i in result["eliminated"]} == {healthy}
        assert await _entry_status(healthy, agent_by_contest[healthy]) == "eliminated"
    finally:
        await _drop_contests(tags, contest_ids)


class _FailAfterSnapshotWrite(_ScopedContestRepository):
    """第 2 场在「当日名次快照已写库、还没提交」处抛错（返工：收盘侧 F3 的脏写半边）。

    旧注入挂在 `list_entries`，失败时一笔写都没发生——把 savepoint 删掉用例照样绿，
    隔离的那一半其实没被钉住。挪到 `save_rank_snapshots` 之后：快照是真写、事件是已发，
    回滚与不回滚从此可分辨（同盘前侧 `_FailEmitForFirstContest` 的点位口径）。
    """

    def __init__(self, session, contest_ids: list[int]) -> None:
        super().__init__(session, contest_ids)
        self._broken = contest_ids[1]
        self._fired = False

    async def save_rank_snapshots(self, records) -> None:
        await super().save_rank_snapshots(records)
        if records and records[0].contest_id == self._broken and not self._fired:
            self._fired = True
            raise RuntimeError("simulated failure after snapshot write")


async def test_session_close_isolates_a_failing_contest() -> None:
    """F3 红→绿：收盘唤醒第 2 场在「快照已落、未提交」处抛错 → 该场写整体回滚、其余照跑。

    钉住三件事（评审返工补强）：
    - 脏写半边：失败场次的当日 `leaderboard_snapshot` **零行**、事件零条（去掉 savepoint
      这两条即红——旧注入点无写，删掉隔离也测不出）；
    - 回执只反映真落库的工作：计数与 gaps 退回进入点；
    - 其余场次的事件与快照不受牵连。
    """
    prefix = f"a2f3close-{uuid.uuid4().hex[:6]}"
    contest_ids: list[int] = []
    tags: list[str] = []
    try:
        contest_ids, _, tags = await _seed_bustable_contests(
            prefix, 3, cash=Decimal("100000.00")
        )
        broken = contest_ids[1]
        async with session_scope() as session:
            result = await ContestSessionClose(
                _FailAfterSnapshotWrite(session, contest_ids),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute(**close_round_gate())
        assert [row["contest_id"] for row in result["failed"]] == [broken]
        assert result["failed"][0]["error"] == "RuntimeError"
        assert result["contests"] == 2, "失败场次的计数必须退回进入点"
        assert result["entries"] == 2, "失败场次的计数必须退回进入点"
        assert result["session_close"] == 2, "失败场次的事件计数必须退回进入点"
        assert result["snapshots"] == 2, "失败场次的快照计数必须退回进入点"
        assert result["gaps"] == [], "失败场次的半成品 gaps 必须退回进入点"
        # 脏写撤回：本场的快照与事件都随 savepoint 回滚，一条不剩。
        assert await _snapshot_rows(broken) == [], (
            "失败场次的当日快照必须随 savepoint 回滚为零行——旧注入点无写，测不到这条"
        )
        assert await _event_count("contest.session_close", broken) == 0
        # 其余场次正常：快照与事件都在。
        for cid in (contest_ids[0], contest_ids[2]):
            rows = await _snapshot_rows(cid)
            assert len(rows) == 1, f"其余场次的快照不能被失败场牵连（contest={cid}）"
            assert await _event_count("contest.session_close", cid) == 1
    finally:
        await _drop_contests(tags, contest_ids)


# ---------------------------------------------------------------- F4


async def test_live_rank_key_treats_zero_return_as_a_value() -> None:
    """F4 红→绿：收益率恰好为 0 是事实，不是缺数据。

    `contest_rank_key` 自己按 `return_pct is None` 判缺（`ranking.py`），封装却按真值判——
    `Decimal("0.000000")` 为假 → 走缺数分支（键首元素 `True`）→ 平盘选手被排到所有人之后、
    出口拿到 `rank=None`。首元素 `False/True` 就是「有值 / 缺值」的分界，直接钉它。
    """
    flat = _live_rank_key(
        {"return_pct": Decimal("0.000000"), "equity": Decimal("100000.0000"), "_seq": 7}
    )
    winner = _live_rank_key(
        {"return_pct": Decimal("0.200000"), "equity": Decimal("120000.0000"), "_seq": 8}
    )
    missing = _live_rank_key({"return_pct": None, "equity": None, "_seq": 7})
    assert flat[0] is False, "return_pct=0 必须按有值参与排名"
    assert missing[0] is True, "None 才是缺数据，恒排最后"
    assert winner < flat < missing, "平盘者排在有收益之后、缺数据之前"
    # 0 净值（爆仓到 0）同理：判据是「有没有值」，不是「值大不大」。
    assert _live_rank_key(
        {"return_pct": Decimal("-1.000000"), "equity": Decimal("0.0000"), "_seq": 9}
    )[0] is False
    # 实时榜当前的实际入参是字符串（`GetLeaderboard` 用 str()），形状不变、同序。
    assert _live_rank_key(
        {"return_pct": "0.000000", "equity": "100000.0000", "_seq": 7}
    )[0] is False


async def test_leaderboard_gives_a_rank_to_the_flat_entry() -> None:
    """F4 的出口钉：净值不涨的选手在实时榜上必须有名次，不是 `rank=None`。

    这条在修复前后都绿（`GetLeaderboard` 递给排序键的是 `str(return_pct)`，`"0.000000"`
    为真），所以它**不是**红→绿证据；红→绿由上面那条直调 `_live_rank_key` 的用例承担。
    这里把用户可见口径钉在出口上：哪天有人把行里的 `Decimal` 直接递给 `_live_rank_key`，
    这条会跟着上面那条一起变红，而不是让平盘选手在页面上凭空掉出名次。
    """
    tag = f"a2f4flat-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        agent_id = seeded[0]["agent_id"]
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # 每人 100 股、行情 11.00 → 持仓市值 1100；现金留 98900 时净值恰好等于初始资金。
        await _set_cash(accounts[1], Decimal("98900.00"))
        async with session_scope() as session:
            outcome = await GetLeaderboard(
                SqlContestRepository(session), _SpyDirectory(), _SpyTrading(
                    _SparseQuotes(set())
                )
            ).execute(contest_id=contest_id)
        rows = [r for r in outcome.fact["items"] if r["agent_id"] == agent_id]
        assert len(rows) == 1
        assert Decimal(str(rows[0]["return_pct"])) == Decimal(0)
        assert rows[0]["rank"] is not None, "平盘是事实，不能当成缺数据踢出名次"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- F5


async def _insert_pending_entry(contest_id: int, agent_id=PENDING_AGENT) -> int:
    async with session_scope() as session:
        entry_id = (
            await session.execute(
                text(
                    "INSERT INTO contest_entry (contest_id, agent_id, status) "
                    "VALUES (:cid, :aid, 'pending') RETURNING id"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
        ).scalar_one()
        await session.commit()
    return int(entry_id)


class _SettleCommitGate(SqlContestRepository):
    """在结算「已写完、还没提交」处停住（同 P1-08 `_FailFirstCommit` 的位置）。"""

    def __init__(self, session, gate: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__(session)
        self._gate = gate
        self._release = release
        self._fired = False

    async def commit(self) -> None:
        if not self._fired:
            self._fired = True
            self._gate.set()
            await asyncio.wait_for(self._release.wait(), timeout=20)
        await super().commit()


class _RejectFirstReadGate(SqlContestRepository):
    """编排点（评审 F5）：在拒绝「必然已经读到陈旧副本」或「必然正在抢锁」的那一刻放行结算。

    两个钩子共用一个一次性事件，谁先到谁置位：

    - 修复后：`get_contest_for_update` 先到（它会把拒绝阻塞到结算提交），置位即放行结算 →
      拒绝拿到锁之后读的是已提交的 cancelled；
    - 修复前：拒绝不锁行，`get_contest_for_update` 不会被调；`save_entry` 在
      `get_entry_by_id` **之后**才被调，所以此刻陈旧读已经发生，置位一样放行结算提交 →
      拒绝那条无判据的整行写回把 cancelled 覆盖成 rejected。

    只在 `get_entry_by_id` 返回后置位是不可靠的：修复后那个方法排在抢锁之后、置位时机又晚于
    陈旧读，两种实现下放行点不同，用例只在其中一侧变红。
    """

    def __init__(self, session, ready: asyncio.Event) -> None:
        super().__init__(session)
        self._ready = ready
        self._fired = False

    async def _fire(self) -> None:
        if not self._fired:
            self._fired = True
            self._ready.set()

    async def get_contest_for_update(self, contest_id: int):
        await self._fire()
        return await super().get_contest_for_update(contest_id)

    async def save_entry(self, entry) -> None:
        await self._fire()
        await super().save_entry(entry)


async def test_reject_entry_cannot_overwrite_settlement_closeout() -> None:
    """F5 红→绿：结算收口把 pending 置 cancelled 后，拒绝必须得到 409、不得覆盖终态。

    顺序由真行锁编排：结算停在提交前（此时它对 pending 报名的 cancelled 写已在本事务内、
    行锁在手）→ 放行拒绝开始 → 拒绝在它必然经过的第一个钩子上置位 → 放行结算提交。

    - 修复前：拒绝不锁赛事行，`get_entry_by_id` 按 MVCC 读到未提交的旧副本（status
      `pending`），随后无判据的整行写回把 cancelled 覆盖成 rejected，用例正常返回、不发 409；
    - 修复后：拒绝先抢同一把赛事行锁，阻塞到结算提交，之后读到的是 cancelled，按既有语义
      抛 `Conflict(contest.entry_not_pending)`，库里仍是 cancelled。
    """
    seeded = await _seed_agent(pool_available=INITIAL)
    contest_id = 0
    try:
        contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
        await _join(contest_id, seeded.agent_id)
        entry_id = await _insert_pending_entry(contest_id)
        await _end_contest(contest_id)
        await _write_snapshot(
            contest_id,
            seeded.agent_id,
            trade_date=previous_trading_day(now_cn().date()),
            rank=1,
            return_pct="0.2000",
            equity="120000.00",
        )

        gate = asyncio.Event()
        release = asyncio.Event()
        ready = asyncio.Event()
        final_day = previous_trading_day(now_cn().date())
        today = now_cn().date()

        async def _run_settle() -> None:
            async with session_scope() as session:
                await SettleContest(
                    _SettleCommitGate(session, gate, release),
                    SqlAgentDirectory(),
                    _trading(),
                    FakeCalendarPort([final_day, today]),
                ).execute(contest_id=contest_id)

        async def _run_reject() -> None:
            async with session_scope() as session:
                await RejectEntry(_RejectFirstReadGate(session, ready)).execute(
                    contest_id=contest_id, entry_id=entry_id, reason="资金不足"
                )

        settle_task = asyncio.create_task(_run_settle())
        await asyncio.wait_for(gate.wait(), timeout=20)
        reject_task = asyncio.create_task(_run_reject())
        await asyncio.wait_for(ready.wait(), timeout=20)
        release.set()

        with pytest.raises(Conflict) as excinfo:
            await reject_task
        assert excinfo.value.code == "contest.entry_not_pending"
        await settle_task
        assert await _settled_at(contest_id) is not None
        assert await _entry_status(contest_id, PENDING_AGENT) == "cancelled", (
            "结算收口的终态不能被并发的拒绝覆盖回 rejected"
        )
        assert await _event_count("contest.entry_rejected", contest_id) == 0
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------- 返工 N1：逐场隔离作业的重试语义


class _FailAllContests(_ScopedContestRepository):
    """每场取报名都抛错（N1「整批失败」形态）：模拟 DB 抖动把本轮全部场次打挂。"""

    async def list_entries(self, contest_id: int):
        raise RuntimeError("simulated per-contest failure")


async def _drain_job(scheduler: DataScheduler, name: str) -> dict:
    """等调度器本轮任务落账（state 变 ok/error），最长 6 秒。"""
    for _ in range(600):
        await asyncio.sleep(0.01)
        entry = scheduler._health.get(name)
        if entry and entry.get("state") in ("ok", "error"):
            return dict(entry)
    raise AssertionError(f"调度任务 {name} 未在 6 秒内结束")


def _bust_scheduler(run) -> DataScheduler:
    scheduler = DataScheduler(settings, _Market(True))  # type: ignore[arg-type]
    scheduler._jobs = [Job("contest_bust_scan", time(15, 10), run)]
    return scheduler


async def test_bust_scan_whole_batch_failure_retries_same_day() -> None:
    """N1 红→绿：巡检整批失败 → 调度器当天仍会重试（`_done` 未被写），且健康行是 error。

    F3 把异常吞进 `failed` 后作业正常返回，而调度器 `_needs_another_round` 只认
    `stopped` / `skipped`、**不看 `failed`**：回执不带标记就会记 `_done`、当天不再重试
    ——旧形态异常外溢反而每个 tick 重试。15:10 收盘/巡检整批失败当天静默缺失、
    调度页还显示 ok，正是这条回归。修复 = 回执补 `skipped="fetch_failed"`（重试）+
    整批失败再补 `failure`（`_terminal_failure` 记 error 行）。

    注入（红点）：删掉 `ScanContestBusts.execute` 出口的 `mark_contest_job_failures` 包装
    → 第一次 tick 后 `_done` 被写、第二次 tick 返回 `[]`、健康行 state 为 "ok"。
    """
    prefix = f"a2n1all-{uuid.uuid4().hex[:6]}"
    contest_ids: list[int] = []
    tags: list[str] = []
    attempts: list[int] = []
    try:
        contest_ids, _, tags = await _seed_bustable_contests(
            prefix, 2, cash=Decimal("0.00")
        )

        async def _run() -> dict:
            attempts.append(1)
            async with session_scope() as session:
                return await ScanContestBusts(
                    _FailAllContests(session, contest_ids),
                    _SpyDirectory(),
                    _SpyTrading(_SparseQuotes(set())),
                ).execute()

        scheduler = _bust_scheduler(_run)
        assert await scheduler.tick(now=_at(15, 10)) == ["contest_bust_scan"]
        health = await _drain_job(scheduler, "contest_bust_scan")
        assert "contest_bust_scan" not in scheduler._done, (
            "整批失败却记了 _done = 当天不再重试，这正是 N1 引入的回归"
        )
        assert health["state"] == "error", "整批失败不能还在调度页显示 ok"
        assert "全部 2 场处理失败" in (health["error"] or "")
        # 同一交易日的下一个 tick 必须再排上（旧形态的当日自愈能力）。
        assert await scheduler.tick(now=_at(15, 11)) == ["contest_bust_scan"]
        await _drain_job(scheduler, "contest_bust_scan")
        assert len(attempts) == 2
    finally:
        await _drop_contests(tags, contest_ids)


async def test_bust_scan_partial_failure_retries_without_error_row() -> None:
    """N1 边界：部分失败只安排重试、不记 error——其余场次的事实已落库。

    「2 场成功 + 1 场待重试」若被洗成整轮失败，调度页会把可用结果报成故障；
    但 `_done` 同样不能写，否则失败的那场要等到明天。
    """
    prefix = f"a2n1part-{uuid.uuid4().hex[:6]}"
    contest_ids: list[int] = []
    tags: list[str] = []
    try:
        contest_ids, _, tags = await _seed_bustable_contests(
            prefix, 3, cash=Decimal("0.00")
        )

        async def _run() -> dict:
            async with session_scope() as session:
                return await ScanContestBusts(
                    _FailSecondContest(session, contest_ids),
                    _SpyDirectory(),
                    _SpyTrading(_SparseQuotes(set())),
                ).execute()

        scheduler = _bust_scheduler(_run)
        assert await scheduler.tick(now=_at(15, 10)) == ["contest_bust_scan"]
        health = await _drain_job(scheduler, "contest_bust_scan")
        assert health["state"] == "ok", "部分成功不应把整轮报成 error"
        assert health["result"]["skipped"] == "fetch_failed"
        assert "failure" not in health["result"]
        assert "contest_bust_scan" not in scheduler._done, (
            "还有失败场次待重试，_done 不能被写掉"
        )
        assert await scheduler.tick(now=_at(15, 11)) == ["contest_bust_scan"]
        await _drain_job(scheduler, "contest_bust_scan")
    finally:
        await _drop_contests(tags, contest_ids)


# ---------------------------------------------------- 返工 N2：同族审计写进不可逆提交


async def test_transition_cancel_audits_ride_the_irreversible_commit() -> None:
    """N2 红→绿：`/transition` 取消委托 `CancelContest`，审计必须随不可逆终态同事务。

    旧形态「用例 commit → 路由写审计 → 二次 commit」在这条委托路径上同样存在：崩溃窗口里
    赛事已 cancelled、奖金池已清零，`admin.contest.transition` 与 `admin.contest.cancel`
    一条都查不到。注入 = 审计写入失败：整体回滚，状态没变、两条审计零行。

    注入（红点）：去掉 `TransitionContest` 取消分支的 audits/extra_audits 接线（退回旧形态，
    用例根本不写审计）→ 取消照常提交、状态变 cancelled，用例在 `status == "running"` 处红。
    """
    tag = f"a2n2trans-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        # `pytest.raises` 必须在 `session_scope` **外面**：写在里面会把 RuntimeError 就地吞掉，
        # 事务边界按「正常收尾」提交，回滚语义根本没被走到（同 F1 用例的结构）。
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await TransitionContest(
                    _FailAudit(session),
                    _SpyTrading(_SparseQuotes(set())),
                    _registrar("admin.contest.transition", contest_id),
                ).execute(
                    contest_id=contest_id,
                    target=ContestStatus.CANCELLED,
                    reason="测试撤赛",
                )
        status, _pool = await _contest_status_and_pool(contest_id)
        assert status == "running", "审计写不进去时取消必须整体回滚，不能留下无审计的终态"
        assert await _audit_details("admin.contest.transition", contest_id) == []
        assert await _audit_details("admin.contest.cancel", contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_reject_entry_audit_rolls_back_with_status() -> None:
    """N2 红→绿：拒绝的审计写不进去 → 状态与事件整体回滚。

    拒绝理由只有管理员知道，旧形态由路由二次提交审计，崩溃窗口里报名已 rejected 而理由
    查无来源。注入（红点）：`RejectEntry` 退回不写审计的旧形态 → 拒绝照常提交，
    用例在 `status == "pending"` 处红。
    """
    tag = f"a2n2reject-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        entry_id = await _insert_pending_entry(contest_id)
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await RejectEntry(
                    _FailAudit(session),
                    _registrar("admin.contest.entry_reject", contest_id),
                ).execute(
                    contest_id=contest_id, entry_id=entry_id, reason="资金不足"
                )
        assert await _entry_status(contest_id, PENDING_AGENT) == "pending", (
            "审计失败时拒绝必须整体回滚"
        )
        assert await _event_count("contest.entry_rejected", contest_id) == 0
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_approve_entry_audit_rolls_back_contest_side() -> None:
    """N2 红→绿（同族三处补全）：审批审计写失败 → 赛事侧账态整体回滚。

    资金前置链用 `test_contest_entry_fee_pool` 的现成真夹具搭（真 agent + 本金池
    `INITIAL+FEE` + `applying` 未开赛赛 + pending 报名行 + 真 `TradingAccountAdapter`），
    不 fake、不跳步。断言钉赛事侧（与审计同一个事务）：报名仍 pending、`account_id` 仍空、
    奖金池未加、`contest.entry_approved` 事件零条、审计零行。

    **边界（与 F1 结算侧同型，即 roadmap P1-1 登记的那条）**：扣报名费与建户注资发生在
    adapter 自己的 `trading_repo_scope()` 独立事务里，赛事侧回滚时它们已提交；重试审批
    按业务键净额收敛（`ensure_pool_funds` 的 P2-D 补差 + fee/capital dedupe），本用例
    不假装两侧原子，也不对资金侧下断言。

    注入（红点）：摘除 `ApproveEntry` 的审计块（退回「路由在 commit 后另提」的旧形态）
    → 赛事侧照常提交，用例红在 `entry_status == "pending"`。
    """
    seeded = await _seed_agent(pool_available=INITIAL + FEE)
    contest_id = 0
    try:
        # `started=False`：`phase()==applying` 才过审批闸门（开赛后审批 409）。
        contest_id = await _create_fee_contest(started=False)
        entry_id = await _insert_pending_entry(contest_id, seeded.agent_id)
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await ApproveEntry(
                    _FailAudit(session),
                    SqlAgentDirectory(),
                    _trading(),
                    _registrar("admin.contest.entry_approve", contest_id),
                ).execute(contest_id=contest_id, entry_id=entry_id)
        assert await _entry_status(contest_id, seeded.agent_id) == "pending", (
            "审计写失败时审批必须整体回滚，不能留下无审计的 active + 入池"
        )
        async with session_scope() as session:
            account_id = (
                await session.execute(
                    text("SELECT account_id FROM contest_entry WHERE id = :e"),
                    {"e": entry_id},
                )
            ).scalar_one()
        assert account_id is None, "回滚后报名不能绑上比赛账户"
        _status, pool = await _contest_status_and_pool(contest_id)
        assert pool == Decimal("0.00"), "奖金池累加必须随赛事侧一起回滚"
        assert await _event_count("contest.entry_approved", contest_id) == 0
        assert await _audit_details("admin.contest.entry_approve", contest_id) == []
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------- 三轮复评 P3-ii：F1 两条同形路径的独立注入


async def test_settlement_replay_rolls_back_when_audit_write_fails() -> None:
    """P3-ii（一）：`_complete_after_settled` 重放分支的 `record_audit` 与收口同事务。

    重放分支补的是「`settled_at` 已写、报名/状态还没收口」的历史半提交形态：报名收口、
    状态推进、`contest.finished` 事件与审计共用同一次 `commit()`。注入 = 审计写失败 →
    必须整体回滚：报名仍 active、赛事仍 running、事件零条、审计零行；干净重放成功后
    四者同时到位（不存在「推进了状态却没留下审计」的第二种半提交）。

    红点：摘除该分支的 `record_audit` → 本用例红在 `DID NOT RAISE RuntimeError`。
    """
    seeded = await _seed_agent(pool_available=INITIAL)
    contest_id = 0
    try:
        contest_id = await _create_running_contest(prize_pool=Decimal("0.00"))
        await _join(contest_id, seeded.agent_id)
        # 手工写成「已结算但没收口」的历史形态（不走真结算，避免触碰发奖路径）。
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET settled_at = now() WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()

        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            await _settle_with_audits(
                contest_id,
                repo_factory=_FailAudit,
                audits=_registrar("admin.contest.settle", contest_id),
            )
        status, _pool = await _contest_status_and_pool(contest_id)
        assert status == "running", "重放审计写失败时不能把赛事状态推进留在库里"
        assert await _entry_status(contest_id, seeded.agent_id) == "active", (
            "报名收口必须与审计同进退，不许出现半收口"
        )
        assert await _event_count("contest.finished", contest_id) == 0
        assert await _audit_details("admin.contest.settle", contest_id) == []

        # 绿侧：干净重放成功 → 状态、报名、事件、审计一次提交同时到位。
        await _settle_with_audits(
            contest_id, audits=_registrar("admin.contest.settle", contest_id)
        )
        status, _pool = await _contest_status_and_pool(contest_id)
        assert status == "finished"
        assert await _entry_status(contest_id, seeded.agent_id) == "finished"
        assert await _event_count("contest.finished", contest_id) == 1
        assert len(await _audit_details("admin.contest.settle", contest_id)) == 1
    finally:
        await _drop([contest_id], seeded)


async def test_retry_cancel_audits_ride_the_compensation_commit() -> None:
    """P3-ii（二）：`_reconcile_cancelled` 补偿提交的 cancel 审计 + extra_audits 同事务。

    场景是 F1 登记的边界：首次取消把「终态 + 清池」提交后进程死在事件/退费段，重试走补偿
    分支。先用 `audits=None` 取消一次，造出「已 cancelled 但库里没有任何审计」的旧数据形态
    （正是重放补偿要留痕的对象）；然后 ① 注入审计写失败 → 补发事件与两条审计（cancel +
    经由 `extra_audits` 传入的 transition）整体回滚，一条不留；② 干净重试 → 两条审计恰好
    各一行、与补发事件同一次提交。若补偿提交只写一半（事件落了、审计丢了），②的行数断言
    直接红。

    红点：摘除 `_reconcile_cancelled` 的 `record_audit` / `extra_audits` 写入 →
    本用例红在 `DID NOT RAISE RuntimeError`。
    """
    tag = f"a2p3cancel-{uuid.uuid4().hex[:6]}"
    seeded_ids: list[int] = []
    contest_id = 0
    try:
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        seeded_ids = await _seed_agents(tag, 1)
        await _insert_entries_accounts(contest_id, seeded_ids, with_accounts=True)
        # 首次取消不带审计（旧形态/历史数据）：终态 + 清池 + 事件落库，审计零条。
        async with session_scope() as session:
            await CancelContest(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, reason="数据事故")
        assert await _event_count("contest.cancelled", contest_id) == 1
        assert await _audit_details("admin.contest.cancel", contest_id) == []

        registrar = _registrar("admin.contest.cancel", contest_id)
        extra = (
            _registrar("admin.contest.transition", contest_id).record(
                {"to": "cancelled", "reason": "数据事故"}
            ),
        )
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await CancelContest(
                    _FailAudit(session), _trading(), registrar, extra
                ).execute(contest_id=contest_id, reason="数据事故")
        assert await _audit_details("admin.contest.cancel", contest_id) == []
        assert await _audit_details("admin.contest.transition", contest_id) == []
        assert await _event_count("contest.cancelled", contest_id) == 1, (
            "补偿提交回滚后事件数不得变化（半提交即脏）"
        )

        # 绿侧：干净重试 → 两条审计与补偿同一次提交，各恰好一行。
        async with session_scope() as session:
            await CancelContest(
                SqlContestRepository(session), _trading(), registrar, extra
            ).execute(contest_id=contest_id, reason="数据事故")
        assert len(await _audit_details("admin.contest.cancel", contest_id)) == 1
        assert len(await _audit_details("admin.contest.transition", contest_id)) == 1
        # 幂等面不回归：取消事件仍只有一条（dedupe 命中，不重复补投）。
        assert await _event_count("contest.cancelled", contest_id) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------- 四轮评审 F-A2：未持锁整行写回吞并发累加


class _ContestRowRaceRepo(SqlContestRepository):
    """编排（F-A2）：入口第一次赛事读（锁读或锁外读都钩）后置位 `ready`；
    第一次赛事整行写回前停在 `release` 上，并把「暂停时是否已持锁」暴露给编排
    ——持锁说明顺序已由行锁保证，未持锁才需要硬等资源方先提交。
    """

    def __init__(
        self,
        session,
        ready: asyncio.Event,
        release: asyncio.Event,
        paused: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._ready = ready
        self._release = release
        self._paused = paused
        self._read_fired = False
        self._write_fired = False
        self.lock_acquired = False

    async def get_contest(self, contest_id: int):
        row = await super().get_contest(contest_id)
        if not self._read_fired:
            self._read_fired = True
            self._ready.set()
        return row

    async def get_contest_for_update(self, contest_id: int):
        row = await super().get_contest_for_update(contest_id)
        self.lock_acquired = True
        if not self._read_fired:
            self._read_fired = True
            self._ready.set()
        return row

    async def save_contest(self, contest) -> None:
        if not self._write_fired:
            self._write_fired = True
            self._paused.set()
            await asyncio.wait_for(self._release.wait(), timeout=180)
        await super().save_contest(contest)


class _CommitSignalRepo(SqlContestRepository):
    """并发报名方：自己的事务提交后置位 `committed`（红版里它就是丢更新的受害者）。"""

    def __init__(self, session, committed: asyncio.Event) -> None:
        super().__init__(session)
        self._committed = committed

    async def commit(self) -> None:
        await super().commit()
        self._committed.set()


async def _race_writer_vs_funding(mode: str) -> None:
    """赛事整行写回入口与「资金侧提交」同窗竞争 → `prize_pool` 不丢（评审 F-A2）。

    编排是确定性的：写回方第一次 `save_contest` 前停在 release 上，资金方先完成提交
    （`committed` 置位）才放行。红版（`get_contest` 锁外读、无重读）里写回方拿着陈旧行把
    `prize_pool` 打回旧值——报名费已真扣、池少记，结算只按 underfunded 记 gap，差额要
    人工对账才看得见。绿版两条入口都在写回前持 `get_contest_for_update`（`SetContestPrompt`
    全程持锁；`PushContestAnnouncement` 只在补绑写回前取锁重读 + double-check），与资金方
    串行，池值正确。

    mode="prompt"：applying 赛 + 审批（`SetContestPrompt` 的 G9 同款判据遗留）。
    mode="push"：running 老赛（prompt 未绑定，走补绑分支）+ 报名。
    """
    joiner = await _seed_agent(pool_available=INITIAL + FEE)
    push_tag = f"fa2push{uuid.uuid4().hex[:6]}" if mode == "push" else ""
    contest_id = 0
    try:
        if mode == "prompt":
            contest_id = await _create_fee_contest(started=False)
            funding_entry = await _insert_pending_entry(contest_id, joiner.agent_id)
        else:
            contest_id = await _create_fee_contest(started=True)
            announcer = await _seed_agents(push_tag, 1)
            await _insert_entries_accounts(
                contest_id, announcer, with_accounts=True
            )
        ready = asyncio.Event()
        release = asyncio.Event()
        paused = asyncio.Event()
        committed = asyncio.Event()
        holder: dict[str, _ContestRowRaceRepo] = {}

        async def _run_writer() -> None:
            async with session_scope() as session:
                repo = _ContestRowRaceRepo(session, ready, release, paused)
                holder["race"] = repo
                if mode == "prompt":
                    await SetContestPrompt(repo).execute(
                        contest_id=contest_id, prompt_text="赛制：低换手，严控回撤。"
                    )
                else:
                    await PushContestAnnouncement(repo).execute(
                        contest_id=contest_id, request_id=uuid.uuid4()
                    )

        async def _run_funding() -> None:
            async with session_scope() as session:
                repo = _CommitSignalRepo(session, committed)
                if mode == "prompt":
                    await ApproveEntry(
                        repo, SqlAgentDirectory(), _trading()
                    ).execute(contest_id=contest_id, entry_id=funding_entry)
                else:
                    await JoinContest(repo, SqlAgentDirectory(), _trading()).execute(
                        contest_id=contest_id, agent_id=joiner.agent_id
                    )

        writer = asyncio.create_task(_run_writer())
        await asyncio.wait_for(ready.wait(), timeout=60)
        funder = asyncio.create_task(_run_funding())
        # 软等写回方到暂停点：绿版资金方若先抢到行锁，写回方要排队等它整个事务，
        # 可能迟迟到不了 save_contest——超时不判失败，直接预置 release（写回方到了
        # 暂停点即通过；锁内重读保证顺序，断言仍成立）。红版写回方从不被挡，
        # 暂停点很快到达，走下面的硬等分支。
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(paused.wait(), timeout=120)
        if holder.get("race") is None or holder["race"].lock_acquired:
            # 绿版（两个入口都会到这：prompt 首读即持锁、push 在补绑写回前取锁）：
            # 资金方被行锁挡在门外，顺序已由锁保证，直接放行写回方。
            pass
        else:
            # 红版：写回方锁外读、没拿锁，必须等资金方落库再放行——「陈旧写落在
            # 提交之后」是这个红点的确定性前提。
            await asyncio.wait_for(committed.wait(), timeout=RED_HARD_WAIT)
        release.set()
        await asyncio.wait_for(writer, timeout=240)
        await asyncio.wait_for(funder, timeout=240)

        _status, pool = await _contest_status_and_pool(contest_id)
        assert pool == FEE, (
            "并发的报名费入池不能被赛事整行写回吞掉（F-A2）"
        )
    finally:
        await _drop([contest_id], joiner)
        if push_tag:
            await _cleanup(push_tag, [])


async def test_prompt_save_does_not_clobber_concurrent_entry_pool() -> None:
    """F-A2（一）：`SetContestPrompt` 必须锁内读——否则保存提示词吞掉报名费入池。"""
    await _race_writer_vs_funding("prompt")


async def test_announce_rebind_does_not_clobber_concurrent_entry_pool() -> None:
    """F-A2（二）：`PushContestAnnouncement` 老赛事补绑的整行写回必须锁内重读。

    长流程不为补绑全程持锁（推送要逐人投递事件）：只在补绑写回前 `get_contest_for_update`
    重读 + double-check；写陈旧行照样丢 `prize_pool`，锁内重读后写就与并发报名串行。
    """
    await _race_writer_vs_funding("push")

# ---------------------------------------- 四轮评审 F-A5：收盘闸门（休市日/盘中）


async def test_non_trading_day_close_writes_no_facts() -> None:
    """F-A5（一）：休市日的 run_now 必须在任何取数/发事件/写行之前被挡下。

    危害形态（评审原文）：休市日手动触发收盘作业，快照行 trade_date 落在休市日
    ——晚于真正的最后交易日、又不晚于 end_date——结算撞上
    `settlement.calendar_behind_end_date` 409 且没有 waiver 出口；名次与冻结榜
    就此被一个「假收盘」永久写歪（事实失真且覆写不回）。
    """
    tag = f"fa5shut-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_fee_contest(started=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute(is_trading_day=lambda day: False)
        # 先断言「没写脏事实」（闸门失效时这里的红最直接），再断言拒绝形态。
        assert await _snapshot_rows(contest_id) == [], (
            "休市日一条名次快照都不能写：首写即定格，写了就把休市状态固化成结算事实"
        )
        assert await _event_count("contest.session_close", contest_id) == 0, (
            "休市日也不得向 agent 投「收盘复盘」事件（盘中净值冒充收盘名次）"
        )
        assert summary["skipped"] == SKIP_NON_TRADING_DAY
        assert "非交易日" in summary["reason"], "拒绝必须带人话原因，不能只回一个码"
        assert summary["snapshots"] == 0 and summary["contests"] == 0
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_intraday_close_rejected_and_auto_round_still_writes_close() -> None:
    """F-A5（二）：盘中触发被闸门挡下且**不占坑**——15:10 的轮仍能写真收盘值。

    快照「首写即定格」（`save_rank_snapshots` 的 ON CONFLICT DO NOTHING）：盘中写行
    后自动轮永远覆不回来。所以闸门的验收口径不是「稍后重试能成功」，而是「拒绝必须
    零写入」：先盘中触发断言零行、零事件，再按收盘口径触发断言写真值并记 1 行。
    """
    tag = f"fa5intra-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_fee_contest(started=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        today = trade_date_of(now_cn())
        midday = combine_cn(today, time(10, 30))
        async with session_scope() as session:
            first = await ContestSessionClose(
                SqlContestRepository(session),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute(moment=midday, is_trading_day=lambda day: True)
        assert await _snapshot_rows(contest_id) == [], "盘中拒绝必须零写入，坑位留给收盘轮"
        assert await _event_count("contest.session_close", contest_id) == 0
        assert first["skipped"] == SKIP_BEFORE_REFLECT
        assert "10:30" in first["reason"] and "15:10" in first["reason"], (
            "拒绝原因要点名当前时点与收盘口径，运维才看得懂为什么手动触发没生效"
        )

        async with session_scope() as session:
            second = await ContestSessionClose(
                SqlContestRepository(session),
                _SpyDirectory(),
                _SpyTrading(_SparseQuotes(set())),
            ).execute(**close_round_gate())
        assert second.get("skipped") is None
        assert second["snapshots"] == 1, "闸门没吃掉当天轮次：收盘时刻照常落库"
        rows = await _snapshot_rows(contest_id)
        assert len(rows) == 1 and rows[0]["rank"] == 1
        assert await _event_count("contest.session_close", contest_id) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_registered_session_close_wiring_blocks_intraday_and_lands_close_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """七轮 P2（F-A5 接线守卫）：main.py 注册进调度器的就是走闸门的那份 callable。

    上一轮的三条 F-A5 用例各自手工装配 `Job(..., _close_like)`——测试自备替身 callable，
    所以哪怕把 `main.py` 的注册换成不判闸门的包装、或干脆绕过 `ContestSessionClose`
    直调落库，全量测试照样绿。守卫缺口在**接线层**，本用例钉接线：调度器里的
    `contest-session-close` 取自 `app.main.register_contest_session_jobs`（七轮把
    lifespan 内联注册抽成模块级函数，沿用 `register_t1_roll_job` 的先例），测试调用
    的就是注册进去的同一 callable，不在测试里复制等价实现。契约两段：
    1) 盘中（锚定交易日 10:30）`run_now` → `before_reflect_window` 拒绝、快照零行、
       `contest.session_close` 事件零条、`_done` 不含该 job（被拒轮不得顶掉自动轮）；
    2) 15:10 对同一调度器走一次 `tick` → 真实收盘快照恰一行（rank=1）、事件恰一条、
       当天记 done。

    时钟经 `contest_autonomy.now_cn` 注入（注册后的 callable 不带参调 `execute()`，
    闸门按真实墙钟+离线休市表生效）。锚定日取**今日之后第一个交易日**：既让默认
    `offline_is_trading_day` 构造性放行（不注开放行参数，闸门连默认路径一起被验），
    又与手动轮的当日重试账本（记在真实今日）天然隔离，15:10 的自动轮不会被
    「刚跑过一次」的冷却误拦。赛事窗口起于 date.today()-1、历时 30 天，锚定日必在窗内。

    红证（七轮 §1，取证后已还原）：把 `register_contest_session_jobs` 里收盘注册换成
    不判闸门的包装（如直调落库或去掉 `before_reflect_window` 早退）→ 本用例第一段
    先见脏行/缺 skipped 变红；把注册改名或不注册 → `KeyError: contest-session-close` 红。
    """
    from types import SimpleNamespace

    import app.competition.application.contest_autonomy as ca
    from app.main import register_contest_session_jobs

    day = date.today() + timedelta(days=1)
    while not offline_is_trading_day(day):
        day += timedelta(days=1)

    tag = f"fa5wire-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    clock = {"moment": combine_cn(day, time(10, 30))}
    monkeypatch.setattr(ca, "now_cn", lambda: clock["moment"])
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_fee_contest(started=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _NoQuotes:
            """空行情替身：本造数每账户一股持仓，返回 {} 走「整批不可用→降级 last_price」，
            收盘轮仍应恰好落一行——行情缺失不是闸门的豁免，也不该吃掉自动轮。"""

            async def quotes(self, codes):
                return {}

        scheduler = DataScheduler(settings, _Market(True))  # type: ignore[arg-type]
        # 只保留赛事事件源两条：内置采集任务与本次守卫无关（照 `_scheduler()` 清默认表的先例）。
        scheduler._jobs = [
            job for job in scheduler._jobs if job.name.startswith("contest-session-")
        ]
        register_contest_session_jobs(
            scheduler, SimpleNamespace(market=_NoQuotes()), settings
        )
        jobs = {job.name: job for job in scheduler._jobs}
        assert jobs["contest-session-open"].at == time(9, 15)
        assert jobs["contest-session-close"].at == time(15, 10)
        assert jobs["contest-session-close"].daily_retry_backoff, (
            "续排预算随注册一并接上（A2 三轮 P3-i 口径），不能被接线弄丢"
        )

        entry = await scheduler.run_now("contest-session-close")
        fact = entry["result"]
        assert await _snapshot_rows(contest_id) == [], (
            "盘中拒绝必须零写入——这条对替身 callable 也成立，对注册的实现才证明接线没绕门"
        )
        assert await _event_count("contest.session_close", contest_id) == 0
        assert fact.get("skipped") == SKIP_BEFORE_REFLECT, (
            "注册进调度器的 callable 必须自带盘中闸门：拒绝形态缺席=注册被换成了无闸门包装"
        )
        assert "contest-session-close" not in scheduler._done

        # 自动轮只看收盘：盘前那条共享装配，其 09:15 轮次不在本用例范围，标记为当天已完成。
        scheduler._done["contest-session-open"] = day
        clock["moment"] = combine_cn(day, time(15, 10))
        started = await scheduler.tick(now=combine_cn(day, time(15, 10)))
        assert started == ["contest-session-close"]

        for _ in range(2000):
            await asyncio.sleep(0.01)
            if not scheduler._running:
                break
        assert not scheduler._running, "收盘轮未在预期内结束"
        assert scheduler._done.get("contest-session-close") == day
        rows = await _snapshot_rows(contest_id)
        assert len(rows) == 1 and rows[0]["rank"] == 1, (
            "闸门没吃掉当天轮次：15:10 的自动轮照常写真收盘值"
        )
        assert await _event_count("contest.session_close", contest_id) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# --------------------------- 四轮补单 P1：prize_split 逐档量化可超发奖金池


async def test_prize_split_sum_over_one_rejected_at_boundary() -> None:
    """补单 P1（一）：入口校验改 Decimal 精确求和——[0.33336]×3 合计 1.00008 直接拒。

    旧实现按 float 和比 `1.0001` 容差，这类「校验能过、逐档量化后超发」的比例能落库
    （池 100.00 发 33.34×3=100.02，真金超发）。入口（新建）从此不留容差；
    存量容差行的发钱兜底见下一条硬闸用例。

    `finally` 的清理不是摆设：红相取证要摘掉 `contests.py:238` 的校验重跑，那时这里会
    真的建出一场 running 赛事。六轮 P2-1 已把 `test_competition_audit_p2b_db` 的窗口用例
    改成按本次 id 断言（全量首轮那种「别人残留顶红精确相等」不会再发生），但残留场仍会
    进入同库其它按 status 取全集/跑全局作业的用例的数据面（如推进、爆仓扫描这类整表
    作业）——清库责任还在每个写库用例自己身上（全量首轮那条红就是这么来的）。
    """
    tag = f"faovp-{uuid.uuid4().hex[:6]}"
    try:
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as exc:
                await CreateContest(SqlContestRepository(session)).execute(
                    name=tag,
                    start_date=now_cn().date(),
                    prize_split=[0.33336, 0.33336, 0.33336],
                )
        assert exc.value.code == "contest.prize_split_sum_exceeds_one"
    finally:
        await _cleanup(tag, [])


async def test_settlement_blocks_quantized_overpay_before_any_credit() -> None:
    """补单 P1（二）：旧容差存量行结算必须撞「合计 ≤ 池」硬闸，一分钱都没发出就拒。

    红点（修复前）：池 100.00、档位 [0.33336]×3——结算把 33.34×3=100.02 记进
    `contest_prize` 流水，超发 0.02 真金。修复后：发奖前按**本次将发的档位**求合计，
    超池直接 `settlement.prize_split_overpays` 点名拒绝（detail 给数字），
    流水零行、`settled_at` 不落——宁可停下对账，不许悄悄超发。
    """
    tag = f"faovp-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        # 直接构造领域对象落库：模拟旧容差时代存的行（读侧仍可读，发侧必须被拦）。
        contest = Contest(
            id=None,
            name=tag,
            start_date=now_cn().date() - timedelta(days=10),
            end_date=now_cn().date() + timedelta(days=20),
            duration=Duration.SPRINT_30,
            status=ContestStatus.RUNNING,
            entry_fee=Decimal("0.00"),
            initial_capital=INITIAL,
            prize_pool=Decimal("100.00"),
            prize_split=[0.33336, 0.33336, 0.33336],
        )
        async with session_scope() as session:
            created = await SqlContestRepository(session).create_contest(contest)
            contest_id = created.id
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        for rank, row in enumerate(seeded, start=1):
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=rank,
                return_pct=str(Decimal("0.2000") - Decimal("0.0500") * (rank - 1)),
                equity=str(Decimal("120000.00") - Decimal("10000.00") * (rank - 1)),
            )
        with pytest.raises(Conflict) as exc:
            await _settle(contest_id)
        assert exc.value.code == "settlement.prize_split_overpays"
        assert "100.02" in str(exc.value.detail), "拒绝必须点名量化后的应发合计"
        assert await _prize_ledger(contest_id) == [], (
            "硬闸必须发生在任何 credit 之前——超发哪怕一档也不允许先钱后判"
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# --------------------------- 四轮补单 P2：金额入口精度与回执读回持久值


async def test_amount_input_rejects_beyond_fen_precision() -> None:
    """补单 P2：`entry_fee=100.005` 必须 422，100.500 归一成 100.50，回执=库里存的数。

    旧入口只判非负：亚分位金额由数据库静默舍入，而 CreateContest 的回执用内存
    Decimal 组装——调用方看到的钱和落库的钱可能不是同一个数。现在入口按数值
    判分位（尾零写法归一放行）、超两位 422，回执统一从库里读回。
    """
    tag = f"faamt-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as exc:
                await CreateContest(SqlContestRepository(session)).execute(
                    name=f"{tag}-fee",
                    start_date=now_cn().date(),
                    entry_fee=Decimal("100.005"),
                )
            assert exc.value.code == "contest.amount_precision"
            with pytest.raises(InvalidArgument) as exc2:
                await CreateContest(SqlContestRepository(session)).execute(
                    name=f"{tag}-pool",
                    start_date=now_cn().date(),
                    prize_pool=Decimal("0.001"),
                )
            assert exc2.value.code == "contest.amount_precision"

        async with session_scope() as session:
            payload = await CreateContest(SqlContestRepository(session)).execute(
                name=tag,
                # 未开赛（未来日）：后面还要走 UpdateContest 的结构性修改门。
                start_date=now_cn().date() + timedelta(days=7),
                entry_fee=Decimal("100.500"),  # 尾零写法：归一放行
                prize_pool=Decimal(50),
            )
        contest_id = payload["id"]
        assert payload["entry_fee"] == "100.50"
        assert payload["prize_pool"] == "50.00"
        async with session_scope() as session:
            row = (
                await session.execute(
                    text("SELECT entry_fee, prize_pool FROM contest WHERE id = :c"),
                    {"c": contest_id},
                )
            ).one()
        assert str(Decimal(str(row[0]))) == "100.50" and str(
            Decimal(str(row[1]))
        ) == "50.00", "回执必须等于持久化值"

        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as exc3:
                await UpdateContest(SqlContestRepository(session)).execute(
                    contest_id=contest_id,
                    initial_capital=Decimal("100000.001"),
                )
        assert exc3.value.code == "contest.amount_precision"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------ 五轮评审 P3-1：有限大金额必须 422，不许漏 InvalidOperation


async def test_amount_input_huge_finite_value_rejected_not_crash() -> None:
    """`entry_fee=1e30` 必须 422 `contest.amount_invalid`，不许裸抛 InvalidOperation。

    旧实现把 quantize 放在 try 外：`Decimal("1E+30")` 过 `is_finite()`，但
    quantize(0.01) 需要 33 位有效数字 > decimal 上下文精度 28，`InvalidOperation`
    直接漏出用例 → 500（评审 P3-1）。`1E+20` 能量化但超出 `Numeric(18,2)`
    的记账范围（整数部分最多 16 位），过去要等落库才炸 DataError——同为 500。
    先校记账上界再 quantize，两类超大有限值统一按 422 拒。
    """
    with pytest.raises(InvalidArgument) as exc:
        _validated_amount(1e30, field="报名费")
    assert exc.value.code == "contest.amount_invalid"
    with pytest.raises(InvalidArgument) as exc2:
        _validated_amount(Decimal("1E+20"), field="初始资金")
    assert exc2.value.code == "contest.amount_invalid"
    # 上界内的大值不误伤：9999999999999999.99 恰好是列能存的最大值（16 位整数）。
    assert _validated_amount(
        Decimal("9999999999999999.99"), field="奖金池"
    ) == Decimal("9999999999999999.99")


# ------------------ 五轮评审 P3-2：回执必须真读回库行，不吃身份映射


class _ReceiptDriftRepo(SqlContestRepository):
    """save_contest 后强引用行对象、再用裸 SQL 把库行 entry_fee 改成 99.99。

    模拟入口变宽或库端改写（P3-2 里回执承诺要防的正是要来的情形）。强引用是
    关键：身份映射只存弱引用，行对象平时随建随弃，`get_contest` 的 `session.get`
    恰好在对象被回收后重发 SELECT——「读回持久化行」碰巧成立，却是 GC 时序巧合，
    不是设计保证。同会话只要有任何一方还攥着这行（同请求的其它取数就是常态），
    旧实现就命中身份映射、不发 SQL，返回内存里的 88.88——假读回。修后走
    `get_contest_refreshed`（新 SELECT + populate_existing，与 F-A4
    `get_entry_refreshed` 同口径），回执无条件取库值 99.99。
    """

    async def save_contest(self, contest: Contest) -> None:
        await super().save_contest(contest)
        self.held_row = await self.session.get(ContestRow, contest.id)
        await self.session.execute(
            text("UPDATE contest SET entry_fee = 99.99 WHERE id = :c"),
            {"c": contest.id},
        )


async def test_create_contest_receipt_reads_persisted_row_not_identity_map() -> None:
    """行对象在会话内仍存活时，回执取库值而不是内存值——真读回（评审 P3-2）。"""
    tag = f"fap32-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        async with session_scope() as session:
            payload = await CreateContest(_ReceiptDriftRepo(session)).execute(
                name=tag,
                start_date=now_cn().date(),
                entry_fee=Decimal("88.88"),
            )
        contest_id = payload["id"]
        assert payload["entry_fee"] == "99.99", (
            "回执必须等于库里存的值：返回 88.88 说明 get_contest 命中了身份映射"
            "（session.get 不发 SQL），「看到的=库里存的」只是口头承诺"
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------- 四轮评审 F-A6：agent 侧金额路由审计进用例事务


async def _money_route_rolls_back_when_audit_write_fails(
    route: str,
) -> None:
    """join / cancel / withdraw：审计写失败 → 赛事侧事实整体回滚、审计零行（评审 F-A6）。

    旧形态是「用例 commit → 路由 audit_record → 二次 commit」：崩溃窗口里钱与业务
    状态已永久落库，而「谁做的」再也补不出来——与管理员侧 F1 同族，本条把这些
    路由收进同一事务（照 ApproveEntry 的 N2 形态）。

    注入点是用例在 `repo.commit()` 之前调的 `record_audit`（真实现即
    `shared.audit.store.record`，写失败=事务失败）。资金原语仍是独立提交
    （`trading_repo_scope`，与本轮登记不修的 P1-5 同一边界）：这里断言的是
    **赛事侧**整体回滚 + 审计零行，钱侧自愈由既有净额幂等/重试路径负责，
    不在本片扩大。
    """
    joiner = await _seed_agent(pool_available=INITIAL + FEE)
    contest_id = 0
    try:
        # cancel 只在 APPLYING 相开放（开赛后只能退赛）；join/withdraw 用已开赛的赛。
        contest_id = await _create_fee_contest(started=(route != "cancel"))
        if route in ("cancel", "withdraw"):
            # 先有一次干净报名（真实 active entry + 账户），才能走取消/退赛。
            async with session_scope() as session:
                await JoinContest(
                    SqlContestRepository(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=joiner.agent_id)

        action = {
            "join": "contest.join",
            "cancel": "contest.cancel_entry",
            "withdraw": "contest.withdraw",
        }[route]

        async def _run(session) -> dict:
            registrar = AuditRegistrar(
                actor_type="agent",
                actor_id=str(joiner.agent_id),
                action=action,
                subject_type="contest",
                subject_id=str(contest_id),
            )
            if route == "join":
                return await JoinContest(
                    _FailAudit(session), SqlAgentDirectory(), _trading(), registrar
                ).execute(contest_id=contest_id, agent_id=joiner.agent_id)
            if route == "cancel":
                return await CancelEntry(
                    _FailAudit(session), _trading(), registrar
                ).execute(contest_id=contest_id, agent_id=joiner.agent_id)
            return await WithdrawContest(
                _FailAudit(session), _trading(), registrar
            ).execute(
                contest_id=contest_id, agent_id=joiner.agent_id, reason="测试退赛"
            )

        # `pytest.raises` 必须在 `async with` 外层：session_scope 正常退出会提交，
        # 用它包住异常会把「已回滚」测成「已提交」（三轮 N2 的同款坑）。
        with pytest.raises(RuntimeError, match="simulated audit write failure"):
            async with session_scope() as session:
                await _run(session)

        # 赛事侧事实整体回到动手之前：
        if route == "join":
            async with session_scope() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT 1 FROM contest_entry "
                            "WHERE contest_id = :c AND agent_id = :a"
                        ),
                        {"c": contest_id, "a": str(joiner.agent_id)},
                    )
                ).scalar()
            assert row is None, "审计失败后不得留下报名行" 
            _st, pool = await _contest_status_and_pool(contest_id)
            assert pool == Decimal("0.00"), "审计失败后报名费不得进池"
        else:
            assert await _entry_status(contest_id, joiner.agent_id) == "active", (
                f"{route} 的审计失败必须让 entry 状态回滚，不能只丢审计"
            )
            _st, pool = await _contest_status_and_pool(contest_id)
            if route == "cancel":
                assert pool == FEE, "取消回滚后奖金池必须仍含这笔报名费"
            else:
                assert pool == FEE, "退赛不动池"
        assert await _audit_details(action, contest_id) == [], (
            "失败事务里不能留下半条审计"
        )

        # 干净重放：同一动作审计成功时业务与审计一起落库（证明回滚不是整体失败）。
        async with session_scope() as session:
            await _run_plain(session, route, joiner, contest_id, action)
        rows = await _audit_details(action, contest_id)
        assert len(rows) == 1, "重放成功时审计恰好一条"
    finally:
        await _drop([contest_id], joiner)


async def _run_plain(session, route: str, joiner, contest_id: int, action: str) -> dict:
    registrar = AuditRegistrar(
        actor_type="agent",
        actor_id=str(joiner.agent_id),
        action=action,
        subject_type="contest",
        subject_id=str(contest_id),
    )
    if route == "join":
        return await JoinContest(
            SqlContestRepository(session),
            SqlAgentDirectory(),
            _trading(),
            registrar,
        ).execute(contest_id=contest_id, agent_id=joiner.agent_id)
    if route == "cancel":
        return await CancelEntry(
            SqlContestRepository(session), _trading(), registrar
        ).execute(contest_id=contest_id, agent_id=joiner.agent_id)
    return await WithdrawContest(
        SqlContestRepository(session), _trading(), registrar
    ).execute(contest_id=contest_id, agent_id=joiner.agent_id, reason="测试退赛")


async def test_join_rolls_back_entirely_when_audit_write_fails() -> None:
    """F-A6（一）：报名的审计写失败 → entry/奖金池/事件整体回滚。"""
    await _money_route_rolls_back_when_audit_write_fails("join")


async def test_cancel_entry_rolls_back_entirely_when_audit_write_fails() -> None:
    """F-A6（二）：取消报名的审计写失败 → 赛事侧状态回滚（钱侧净额幂等可重放）。"""
    await _money_route_rolls_back_when_audit_write_fails("cancel")


async def test_withdraw_rolls_back_entirely_when_audit_write_fails() -> None:
    """F-A6（三）：退赛的审计写失败 → WITHDRAWN 状态回滚，不出现「退了赛没人知道」。"""
    await _money_route_rolls_back_when_audit_write_fails("withdraw")


# ---------------- 四轮评审 F-A4：删除 agent 的收口与结算抢同一把行锁


async def test_agent_exit_closeout_does_not_overwrite_settled_entry() -> None:
    """F-A4：结算在「名单已读、写回之前」的窗口里落库 → 退场收口不得顶掉其终态。

    窄窗口编排：`ReleaseContestAccountsOnAgentExit` 在 `list_entries_by_agent` 返回后
    停在 release 上（此刻 entry 的 ACTIVE 副本已进会话身份映射）；另一条事务把结算
    **整段跑完提交**（entry→finished、settled_at 落库）；再放行收口。

    - 红版（无锁无重读）：收口拿陈旧 ACTIVE 副本把 finished 改回 withdrawn——终态静默
      回退，与刚落的结算事实矛盾（钱不发错靠的是身份闸，状态机没人守）。
    - 绿版（持赛行锁 + `get_entry_refreshed` 重读）：看到 finished 即空操作跳过。
    """
    seeded = await _seed_agent(pool_available=INITIAL * 2)
    contest_id = 0
    ready = asyncio.Event()
    release = asyncio.Event()
    holder = {"fired": False}

    class _ExitListGate(SqlContestRepository):
        async def list_entries_by_agent(self, agent_id):
            rows = await super().list_entries_by_agent(agent_id)
            if not holder["fired"]:
                holder["fired"] = True
                ready.set()
                await asyncio.wait_for(release.wait(), timeout=180)
            return rows

    try:
        contest_id = await _seed_settleable_contest(seeded.agent_id)

        async def _exit() -> dict:
            async with session_scope() as session:
                return await ReleaseContestAccountsOnAgentExit(
                    _ExitListGate(session), _trading()
                ).execute(agent_id=seeded.agent_id, reason="测试删除")

        task = asyncio.create_task(_exit())
        await asyncio.wait_for(ready.wait(), timeout=60)
        # 收口停在窗口里：结算整段跑完（含资金与状态）。
        settle = await _settle(contest_id)
        assert settle["paid"], "结算本身要成立，否则测不出顶掉终态"
        release.set()
        result = await asyncio.wait_for(task, timeout=240)

        assert result["count"] == 0, (
            "结算已把 entry 收到 finished：退场收口必须空操作，不得顶掉终态（F-A4）"
        )
        assert await _entry_status(contest_id, seeded.agent_id) == "finished"
    finally:
        await _drop([contest_id], seeded)


# ---------------- 四轮评审 F-A10：重试取消回执不得把空操作计成实退


async def test_retry_cancel_receipt_separates_noop_refunds() -> None:
    """F-A10：补偿段对「净额已零」的空操作必须报 `already_refunded`，不进 `refunded`。

    第一次取消实退 1 笔；第二次取消（已取消态走补偿路径）对同一报名再退——业务键
    净额已零，一分钱都没动。旧 bool 口径下两次都记 `refunded=1`：回执与审计凭空
    多出退款笔数，「退了两次」的假象比真缺口更难对账。
    """
    joiner = await _seed_agent(pool_available=INITIAL + FEE)
    contest_id = 0
    try:
        contest_id = await _create_fee_contest(started=False)
        async with session_scope() as session:
            await JoinContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading()
            ).execute(contest_id=contest_id, agent_id=joiner.agent_id)
        async with session_scope() as session:
            first = await CancelContest(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, reason="首轮取消")
        assert first["refunded"] == 1, "第一次取消必须实退一笔"
        assert "already_refunded" not in first or first.get("already_refunded", 0) == 0

        async with session_scope() as session:
            second = await CancelContest(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, reason="重试取消")
        assert second["already_cancelled"] is True
        assert second["refunded"] == 0, (
            "补偿段一分钱都没退：refunded 必须为 0，不得把幂等空操作计成实退（F-A10）"
        )
        assert second["already_refunded"] == 1, "空操作笔数要单独可见"
    finally:
        await _drop([contest_id], joiner)
