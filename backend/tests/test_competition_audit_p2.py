"""竞赛域审计 P2 第一批（item 108）：五条缺陷的红→绿用例。

来源 `/tmp/audit-competition.md`（item 83 审计），P1 已由 item 87 / PR #291 修复。
本文件复用 `tests/test_competition.py` 的 Fake，逐条钉住：

1. P2-01 排行榜/结算纳入已取消报名 → 只有「在赛」状态（ACTIVE/ELIMINATED/FINISHED）
   进榜；CANCELLED/REJECTED/PENDING/WITHDRAWN 不占名次、不写战绩；
2. P2-02 报名扣费失败不许先把本金注进比赛账户（先扣费后注资）；扣费之后的失败
   把报名费原路退回；重试正常建户注资；
3. P2-03 已有报名后，任何会改动 AccountRules 的 PATCH（含平铺 `forbidden`）一律拒绝；
4. P2-07 `FINISHED`/`ARCHIVED` 流转要求 `settled_at` 非空；存量未结算的 ARCHIVED
   允许结算补偿（不回退管理员终态）；
5. P2-11 结算把 ACTIVE 报名置 `finished`；取消赛事把 PENDING 报名置 `cancelled`；
   冻结榜单仍能读出已完赛选手的名次。

评审 PR #310 的补丁用例在同一文件末尾（`P2-B` 结算收 PENDING、`P2-C` 结算回执按库内
状态、`P2-D` 重试验资只补差额、`P3-5` 参数键白名单与顶层 `allowed_playbooks` 锁键）。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.competition.application.contests import (
    CancelContest,
    CancelEntry,
    GetLeaderboard,
    GetMyEntry,
    JoinContest,
    SettleContest,
    TransitionContest,
    UpdateContest,
)
from app.competition.domain.models import (
    ContestStatus,
    Eligibility,
    EntryStatus,
)
from app.competition.domain.ports import AccountSnapshot
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import now_cn
from tests.test_competition import (
    FakeContestRepo,
    FakeDirectory,
    FakeTrading,
    _make_contest,
    _seed_frozen_rank,
    _settle_calendar,
    _today_cn,
)

INITIAL = Decimal("100000.00")


class ChargeFailsTrading(FakeTrading):
    """报名费扣款失败（审计同款 Fake：池子验资后、扣费时已经不够）。"""

    async def charge_pool_fee(
        self,
        principal_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        return False


class ChargeFailsOnceTrading(FakeTrading):
    """首次扣费失败、重试放行。"""

    def __init__(self) -> None:
        super().__init__()
        self.fail_next = True

    async def charge_pool_fee(
        self,
        principal_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        if self.fail_next:
            self.fail_next = False
            return False
        return await super().charge_pool_fee(
            principal_id, amount, note=note, dedupe_key=dedupe_key
        )


def _snapshot(account_id: int, *, equity: str) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=account_id,
        initial_capital=INITIAL,
        cash=Decimal(equity),
        market_value=Decimal("0.00"),
        equity=Decimal(equity),
        positions=0,
        trades=1,
    )


# ---------------------------------------------------------------- P2-01


async def test_leaderboard_excludes_cancelled_entry() -> None:
    """开赛前取消的报名不参与实时榜单：不占名次、不显示 -100%/爆仓预览。

    审计 Fake：取消后账户归档（净值 0）仍被当参赛者排到第 2 名。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo, start_date=_today_cn() + _days(2), entry_fee=Decimal("1000.00")
    )
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)
    await join.execute(contest_id=cid, agent_id=2)
    await CancelEntry(repo, trading).execute(contest_id=cid, agent_id=2)
    trading.snapshots[111] = _snapshot(111, equity="120000.00")

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)

    rows = result.fact["items"]
    assert [row["agent_id"] for row in rows] == [1]
    assert rows[0]["rank"] == 1
    assert rows[0]["return_pct"] == "0.200000"


async def test_leaderboard_excludes_pending_entry() -> None:
    """审批中的报名还不是参赛者：不进榜单、不写 gap（没有账户不是缺数据）。"""
    repo = FakeContestRepo()
    created = await _make_contest(
        repo,
        eligibility=Eligibility.APPROVAL,
        start_date=_today_cn() + _days(2),
    )
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=cid, agent_id=1
    )

    result = await GetLeaderboard(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=cid
    )

    assert result.fact["items"] == []
    assert "agent:1.account.missing" not in result.fact["gaps"]


async def test_settle_does_not_rank_or_write_record_for_cancelled_entry() -> None:
    """结算只认在赛状态：取消的报名不占名次、不发奖、不写 agent_record。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo, start_date=_today_cn() + _days(2), entry_fee=Decimal("0.00")
    )
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)
    await join.execute(contest_id=cid, agent_id=2)
    await CancelEntry(repo, trading).execute(contest_id=cid, agent_id=2)
    # 报名期取消后才能把赛期整体推到过去（取消要求开赛前，结算要求赛末）
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - _days(1)
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("1000.00")
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.2", rank=1)
    # 故意给已取消的报名也塞一条快照：结算必须按状态排除，而不是「有快照就算」。
    _seed_frozen_rank(repo, cid, 2, trade_date=end, return_pct="-0.1", rank=2)

    result = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert [item["agent_id"] for item in result["paid"]] == [1]
    assert [record.agent_id for record in repo.records] == [1]
    board = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    assert [row["agent_id"] for row in board.fact["items"]] == [1]
    assert board.fact["items"][0]["rank"] == 1


# ---------------------------------------------------------------- P2-02


async def test_join_charge_failure_leaves_no_funded_account() -> None:
    """扣报名费失败时不许先把本金注进比赛账户（审计 P2-02）。

    审计 Fake：charge=False 后 10 万初始资金留在「无报名」的比赛账户里。
    修复把扣费提到建户/注资之前：失败发生在动本金之前，池子分文不少。
    """
    repo = FakeContestRepo()
    trading = ChargeFailsTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    cid = created["id"]

    with pytest.raises(Conflict) as caught:
        await JoinContest(repo, FakeDirectory(), trading).execute(
            contest_id=cid, agent_id=1
        )

    assert caught.value.code == "contest.insufficient_funds"
    assert repo.entries == {}  # 没有报名
    assert trading.allocated == []  # 没有把本金注进任何账户
    assert trading.created == []  # 连比赛账户都没建
    assert trading.pools[11] == Decimal("1000000.00")  # 本金 + 报名费都在池里
    assert trading.archived == []  # 没有需要收口的账户
    assert repo.contests[cid].prize_pool == Decimal("0.00")


async def test_join_retry_after_charge_failure_charges_and_funds_once() -> None:
    """扣费失败后重试：正常建户注资，报名费只扣一次，不会「免费参赛」。"""
    repo = FakeContestRepo()
    trading = ChargeFailsOnceTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)

    with pytest.raises(Conflict):
        await join.execute(contest_id=cid, agent_id=1)

    joined = await join.execute(contest_id=cid, agent_id=1)

    assert trading.allocated == [(11, joined["account_id"], INITIAL)]
    assert trading.cash[joined["account_id"]] == INITIAL
    assert trading.pools[11] == (
        Decimal("1000000.00") - INITIAL - Decimal("2000.00")
    )
    assert repo.contests[cid].prize_pool == Decimal("2000.00")


# ---------------------------------------------------------------- P2-03


async def test_update_contest_locks_forbidden_after_entries_exist() -> None:
    """平铺 `forbidden` 也是账户规则的一部分：已有报名后不许改（审计 P2-03）。

    `forbidden` 漏在锁定键外时，老账户的规则快照不变、新报名者拿新名单，
    同一场比赛的参赛者规则分叉；docstring 声称「一律拒绝」就要真的拒绝。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)

    update = UpdateContest(repo)
    with pytest.raises(Conflict) as caught:
        await update.execute(contest_id=cid, params={"forbidden": ["ST", "银行"]})
    assert caught.value.code == "contest.has_entries"

    # 新结构块里的打法白名单同样会改动 AccountRules，一样拒绝
    with pytest.raises(Conflict):
        await update.execute(
            contest_id=cid, params={"account_rules": {"allowed_playbooks": ["龙头首板"]}}
        )

    # 与账户规则无关的赛制参数仍可调
    changed = await update.execute(contest_id=cid, params={"bust_threshold": -0.5})
    assert changed["params"]["bust_threshold"] == -0.5


# ---------------------------------------------------------------- P2-07


def _settled_contest(repo: FakeContestRepo, *, status: ContestStatus) -> int:
    """造一场「赛期已过、管理员把状态按到终态但没结算」的赛事（存量形态）。"""
    cid = next(iter(repo.contests))
    contest = repo.contests[cid]
    contest.start_date = _today_cn() - _days(10)
    contest.end_date = previous_trading_day(_today_cn())
    contest.status = status
    return cid


async def test_transition_to_finished_or_archived_requires_settlement() -> None:
    """未结算不许把赛事推进到 finished/archived（审计 P2-07）：

    否则 SettleContest 的 phase 闸门（archived 永久 409）会把奖金和本金焊死。
    """
    repo = FakeContestRepo()
    created = await _make_contest(
        repo,
        start_date=_today_cn() - _days(10),
        end_date=previous_trading_day(_today_cn()),
        entry_fee=Decimal("0.00"),
    )
    cid = created["id"]
    transition = TransitionContest(repo, FakeTrading())
    await transition.execute(contest_id=cid, target=ContestStatus.RUNNING)
    await transition.execute(contest_id=cid, target=ContestStatus.SETTLING)

    with pytest.raises(Conflict) as caught:
        await transition.execute(contest_id=cid, target=ContestStatus.FINISHED)
    assert caught.value.code == "contest.not_settled"

    # 结算后同一流转放行（settled_at 是闸门，不是日期）：结算本身已置 finished，
    # 剩下能走的就是归档。
    await SettleContest(repo, FakeDirectory(), FakeTrading(), _settle_calendar(repo)).execute(contest_id=cid)
    assert repo.contests[cid].status is ContestStatus.FINISHED
    archived = await transition.execute(contest_id=cid, target=ContestStatus.ARCHIVED)
    assert archived["status"] == ContestStatus.ARCHIVED.value


async def test_transition_from_finished_to_archived_requires_settlement() -> None:
    """存量 FINISHED（settled_at=NULL）也不能直接归档：先补结算再归档。"""
    repo = FakeContestRepo()
    await _make_contest(repo)
    cid = _settled_contest(repo, status=ContestStatus.FINISHED)

    with pytest.raises(Conflict) as caught:
        await TransitionContest(repo, FakeTrading()).execute(
            contest_id=cid, target=ContestStatus.ARCHIVED
        )
    assert caught.value.code == "contest.not_settled"
    assert repo.contests[cid].status is ContestStatus.FINISHED


async def test_settle_compensates_legacy_archived_contest() -> None:
    """存量「已归档但未结算」允许结算补偿：发奖、收口、写 settled_at，状态保持 archived。

    这是审计 P2-07 的另一半：只挡新写入不够，已经卡死的行要有出口。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    repo.contests[cid].status = ContestStatus.ARCHIVED
    repo.contests[cid].prize_pool = Decimal("1000.00")
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.1", rank=1)

    result = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert result["already_settled"] is False
    # 回执报库内真实状态，不写死 finished（评审 P2-C）
    assert result["status"] == ContestStatus.ARCHIVED.value
    assert [item["agent_id"] for item in result["paid"]] == [1]
    assert repo.contests[cid].settled_at is not None
    # 管理员按下的归档终态不被结算回退
    assert repo.contests[cid].status is ContestStatus.ARCHIVED
    assert trading.archived == [111]  # 账户照常收口


# ---------------------------------------------------------------- P2-11


async def test_settle_marks_active_entries_finished() -> None:
    """结算后 ACTIVE 报名置 finished：GetMyEntry 能区分「还在比赛」与「已结束」。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)
    await join.execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=end, return_pct="-0.95", rank=2)

    await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    statuses = {entry.agent_id: entry.status for entry in repo.entries.values()}
    assert statuses[1] is EntryStatus.FINISHED
    assert statuses[2] is EntryStatus.ELIMINATED  # 爆仓保持淘汰，不改写事实
    mine = await GetMyEntry(repo).execute(contest_id=cid, agent_id=1)
    assert mine["status"] == EntryStatus.FINISHED.value

    # 冻结榜单仍能读出已完赛选手的名次与收益（终态不能把自己排除出历史榜单）
    board = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    assert [(row["agent_id"], row["rank"]) for row in board.fact["items"]] == [
        (1, 1),
        (2, 2),
    ]


async def test_settle_replay_finishes_lingering_active_entry() -> None:
    """已结算赛事里残留的 ACTIVE 报名（开发库 contest 1063 / entry 942 形态）：
    重放结算的幂等补收口要顺手补终态，GetMyEntry 不再显示 active。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    contest = repo.contests[cid]
    contest.status = ContestStatus.FINISHED
    contest.settled_at = now_cn()  # 历史行：已结算，但报名还是 active

    result = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert result["already_settled"] is True
    entry = next(iter(repo.entries.values()))
    assert entry.status is EntryStatus.FINISHED


async def test_cancel_contest_cancels_pending_entries() -> None:
    """取消赛事时 PENDING 报名置 cancelled 并写理由，不再永远停在待审批。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo,
        eligibility=Eligibility.APPROVAL,
        start_date=_today_cn() + _days(2),
    )
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(
        contest_id=cid, agent_id=1
    )

    await CancelContest(repo, trading).execute(contest_id=cid, reason="人数不足")

    entry = next(iter(repo.entries.values()))
    assert entry.status is EntryStatus.CANCELLED
    assert "人数不足" in entry.reason
    assert trading.pool_refunds == []  # 待审批没扣过费


def _days(count: int) -> timedelta:
    return timedelta(days=count)


# -------------------------------------------------- PR #310 评审补丁（P2-B/C/D、P3-5）


class EntryWriteFailsRepo(FakeContestRepo):
    """entry 写库失败一次（模拟崩溃窗口：钱已动、报名行没落）。"""

    def __init__(self) -> None:
        super().__init__()
        self.fail_next = True

    async def create_entry(self, entry):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("模拟 entry 写入失败")
        return await super().create_entry(entry)


async def test_settle_cancels_pending_entries() -> None:
    """审批制残留的 PENDING 报名随结算收口为 cancelled（评审 P2-B）。

    开赛后 `ApproveEntry` 永远不可能再来批它，结算不处理就会永远显示「待审批」，
    与取消赛事（P2-11）自相矛盾。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo,
        eligibility=Eligibility.APPROVAL,
        start_date=_today_cn() + _days(2),
        entry_fee=Decimal("0.00"),
    )
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(
        contest_id=cid, agent_id=1
    )
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - _days(1)
    repo.contests[cid].end_date = end

    result = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    entry = next(iter(repo.entries.values()))
    assert entry.status is EntryStatus.CANCELLED
    assert "未获批准" in entry.reason
    mine = await GetMyEntry(repo).execute(contest_id=cid, agent_id=1)
    assert mine["status"] == EntryStatus.CANCELLED.value
    assert trading.archived == []  # 待审批没建过户，也就没什么可收口
    # 正常结算的回执与库内状态一致（评审 P2-C）
    assert result["status"] == ContestStatus.FINISHED.value


async def test_settle_replay_cancels_lingering_pending_entry() -> None:
    """重放结算也要收掉 PENDING：存量「已结算但报名还挂着待审批」要有出口。"""
    repo = FakeContestRepo()
    created = await _make_contest(
        repo,
        eligibility=Eligibility.APPROVAL,
        start_date=_today_cn() + _days(2),
        entry_fee=Decimal("0.00"),
    )
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=cid, agent_id=1
    )
    contest = repo.contests[cid]
    contest.status = ContestStatus.FINISHED
    contest.settled_at = now_cn()

    result = await SettleContest(repo, FakeDirectory(), FakeTrading(), _settle_calendar(repo)).execute(
        contest_id=cid
    )

    assert result["already_settled"] is True
    entry = next(iter(repo.entries.values()))
    assert entry.status is EntryStatus.CANCELLED


async def test_join_retry_after_entry_write_failure_needs_only_the_fee() -> None:
    """entry 写失败后重试只补报名费（评审 P2-D）：已注进本场账户的本金不重复验资。

    现金只给「初始资金 + 报名费」刚好：第一次报名把 10 万注进账户、entry 写失败、
    报名费退回池子；此时池里只剩 2000。验资若不认「已注资」就会要求再来 10.2 万，
    重试永久失败，那 10 万永远锁在没有报名的账户里。
    """
    repo = EntryWriteFailsRepo()
    trading = FakeTrading()
    trading.pools[11] = INITIAL + Decimal("2000.00")
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)

    with pytest.raises(RuntimeError):
        await join.execute(contest_id=cid, agent_id=1)

    # 崩溃窗口：账户已注资、没有报名、报名费已退回
    assert repo.entries == {}
    assert trading.allocated == [(11, 111, INITIAL)]
    assert trading.pools[11] == Decimal("2000.00")
    assert repo.contests[cid].prize_pool == Decimal("0.00")

    joined = await join.execute(contest_id=cid, agent_id=1)

    assert joined["status"] == EntryStatus.ACTIVE.value
    assert joined["account_id"] == 111  # 复用同一行账户（唯一索引只允许一行）
    assert len(trading.allocated) == 1  # 注资命中幂等键，没有第二次动钱
    assert trading.cash[111] == INITIAL
    assert trading.pools[11] == Decimal("0.00")
    assert repo.contests[cid].prize_pool == Decimal("2000.00")


# ---------------------------------------------------------------- P3-5


async def test_create_contest_rejects_unknown_param_keys() -> None:
    """不认识的顶层参数键直接 422（评审 P3-5）：过去原样落库、读侧静默无效。"""
    repo = FakeContestRepo()
    with pytest.raises(InvalidArgument) as caught:
        await _make_contest(
            repo, params={"mandate": {"max_position_pct": 0.5}}
        )
    assert caught.value.code == "contest.params_unknown"
    assert caught.value.detail["unknown"] == ["mandate"]
    assert repo.contests == {}  # 不落库，也就不存在「配了没生效」的行

    with pytest.raises(InvalidArgument):
        await _make_contest(repo, params={"allowed_playbook": ["龙头首板"]})  # 单复数写错


async def test_update_contest_rejects_unknown_param_keys() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    before = dict(repo.contests[cid].params)

    with pytest.raises(InvalidArgument) as caught:
        await UpdateContest(repo).execute(
            contest_id=cid, params={"bust_threshold": -0.5, "mandate": {}}
        )
    assert caught.value.code == "contest.params_unknown"
    assert repo.contests[cid].params == before


async def test_top_level_allowed_playbooks_is_effective_and_locked() -> None:
    """顶层 `allowed_playbooks` 是真规则键：赛前生效（含镜像），建户后按锁定键 409。

    评审 P3-5：这个键以前只认 `account_rules` 块里的写法，PATCH 顶层同名键返回 200
    却什么都不改，而且不在锁定键集合里——建户后照样能改，规则就此分叉。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)
    cid = created["id"]

    changed = await UpdateContest(repo).execute(
        contest_id=cid, params={"allowed_playbooks": ["龙头首板"]}
    )
    rules = changed["params"]["account_rules"]
    assert rules["allowed_playbooks"] == ["龙头首板"]
    assert changed["params"]["allowed_playbooks"] == ["龙头首板"]  # 平铺镜像同步

    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    with pytest.raises(Conflict) as caught:
        await UpdateContest(repo).execute(
            contest_id=cid, params={"allowed_playbooks": []}
        )
    assert caught.value.code == "contest.has_entries"
    assert "allowed_playbooks" in caught.value.detail["locked"]
