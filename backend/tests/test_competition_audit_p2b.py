"""竞赛域审计 P2 第二批 A（Orca 跟踪项 109）：四条缺陷的红→绿用例（Fake 部分）。

来源 `/tmp/audit-competition.md`（P1 与 P2 第一批见 item 87 / PR #291、item 108 / PR #310）。
真库部分在 `tests/test_competition_audit_p2b_db.py`。本文件用
`tests/test_competition.py` 的 Fake 钉住四条：

1. **P2-04 并列 tie-break**：收益率完全相同不再按报名顺序决定名次与奖金——
   二级指标净值（equity）降序 → 入场（entry）id 升序兜底；实时榜、冻结榜、
   结算三条路径同一规则（冻结快照不存现金，cash 不参与，否则预览与结算是两套名次）；
2. **P2-05 `ListContests(status=...)` 过滤口径与展示 phase 统一**：自动到期的
   applying 赛事按 `status=running` 查得到；payload 带 `stored_status`（库内状态），
   后台「进入下一状态」按钮据此发正确的 transition；
3. **P2-06 赛期推进作业 `AdvanceContestPhases`**：到期把库内 status 顺着赛期推进
   （applying→running、running→settling），发 `contest.status_changed` 并走
   `AnnounceContest` 下发（同场同人一条）；提示词空白 / 错过整期的赛事跳过并留痕；
   重复跑幂等；
4. **P2-08 定时作业不再被「最新 200 场」窗口截断**：爆仓巡检与盘前事件源改读
   「全部未结算且处于生命周期」的赛事（SQL 层过滤，Python 只按 `phase` 收窄），
   201+ 场时长期赛事仍在扫描范围；作业回执带对账字段。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.competition.application.contest_autonomy import (
    ContestSessionOpen,
    _running_contests,
)
from app.competition.application.contests import (
    AdvanceContestPhases,
    AnnounceContest,
    GetLeaderboard,
    JoinContest,
    ListContests,
    ScanContestBusts,
    SettleContest,
)
from app.competition.domain.models import (
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.domain.ports import AccountSnapshot
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.kernel.errors import InvalidArgument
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


def _days(count: int) -> timedelta:
    return timedelta(days=count)


def _account_snapshot(account_id: int, *, equity: Decimal) -> AccountSnapshot:
    """初始资金 10 万、指定净值的账户快照；现金只凑数，不参与 tie-break。"""
    return AccountSnapshot(
        account_id=account_id,
        initial_capital=INITIAL,
        cash=Decimal("10000.00"),
        market_value=equity - Decimal("10000.00"),
        equity=equity,
        positions=1,
        trades=0,
    )


# ---------------------------------------------------------------- P2-04 并列 tie-break


async def _two_tied_entries(
    repo: FakeContestRepo,
    trading: FakeTrading,
    *,
    join_order: tuple[int, int],
    higher: int = 2,
) -> int:
    """两人按 `join_order` 报名；`higher` 指定的 agent 净值更高。

    108000.00 与 108000.004 按 0.000001 量化后收益率同为 0.080000——并列成立，
    名次必须看二级指标（净值），而不是谁先报名（审计 P2-04 的形态）。
    """
    created = await _make_contest(repo)
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    for agent_id in join_order:
        await join.execute(contest_id=cid, agent_id=agent_id)
    low = 2 if higher == 1 else 1
    trading.snapshots[100 + 10 + higher] = _account_snapshot(
        100 + 10 + higher, equity=Decimal("108000.004")
    )
    trading.snapshots[100 + 10 + low] = _account_snapshot(
        100 + 10 + low, equity=Decimal("108000.00")
    )
    return cid


async def test_leaderboard_tiebreak_prefers_equity_over_join_order() -> None:
    """实时榜：同收益率时净值高者在前，与报名先后无关。

    审计 Fake（P2-04）：`sorted` 只按 -return_pct，稳定排序保住 entries 的
    id 顺序——先报名的人永远占第 1 名、拿最厚那份奖金。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _two_tied_entries(repo, trading, join_order=(1, 2))

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    rows = result.fact["items"]
    assert [row["agent_id"] for row in rows] == [2, 1]  # 后报名但净值更高 → 第 1
    assert rows[0]["rank"] == 1
    assert rows[0]["return_pct"] == "0.080000"
    assert rows[1]["rank"] == 2
    # 奖金按 tie-break 后的名次分配（报名费 10000×2 进池，前两名 50%/30%）。
    assert Decimal(rows[0]["prize"]) == Decimal("10000.00")
    assert Decimal(rows[1]["prize"]) == Decimal("6000.00")
    assert all("_seq" not in row for row in rows)  # 输出不夹带内部排序字段


async def test_leaderboard_tiebreak_independent_of_join_order() -> None:
    """交换报名顺序后结果不变：名次只由收益率/净值决定，报名顺序不再是杠杆。

    本用例让**先报名的 agent 2 净值更低**——旧实现（只按收益率、稳定排序）会把
    agent 2 排第 1，这是一条能区分新旧实现的断言（评审 P3-3：不许伪红）。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _two_tied_entries(repo, trading, join_order=(2, 1), higher=1)

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    assert [row["agent_id"] for row in result.fact["items"]] == [1, 2]


async def test_leaderboard_tiebreak_falls_back_to_entry_id() -> None:
    """收益率与净值都相同：入场（entry）id 升序兜底，排序确定可复现。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)
    await join.execute(contest_id=cid, agent_id=2)
    for account_id in (111, 112):
        trading.snapshots[account_id] = _account_snapshot(
            account_id, equity=Decimal("108000.00")
        )

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    assert [row["agent_id"] for row in result.fact["items"]] == [1, 2]


async def test_session_open_baseline_ranks_tied_rows_by_entry_id() -> None:
    """盘前基线重建（`_rank_by_return`）也必须有入场 id 第三键（评审 P2-1/P3-2）。

    昨日快照两人收益率与净值全等，故意让读回顺序与 entry id 相反：没有第三键时
    名次会随输入顺序漂移（旧实现只有两级键，稳定排序保住输入序）。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)  # start=today → phase running
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)
    await join.execute(contest_id=cid, agent_id=2)
    yesterday = previous_trading_day(_today_cn())
    _seed_frozen_rank(
        repo, cid, 2, trade_date=yesterday, return_pct="0.000000", rank=1,
        equity="100000.00",
    )
    _seed_frozen_rank(
        repo, cid, 1, trade_date=yesterday, return_pct="0.000000", rank=2,
        equity="100000.00",
    )

    await ContestSessionOpen(repo, FakeDirectory(), trading).execute()

    ranks = {
        event.payload["agent_id"]: event.payload["current_rank"]
        for event in repo.emitted
        if event.type == "contest.session_open"
    }
    assert ranks == {1: 1, 2: 2}  # 并列按 entry id 兜底，与读回顺序无关


async def test_frozen_leaderboard_tiebreak_matches_live_rule() -> None:
    """冻结榜（结算后读 leaderboard_snapshot）用同一条 tie-break：净值高者第 1。

    快照里的 rank 是按旧规则（报名顺序）落库的 1/2，重排名必须按净值改写。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)  # entry id 更小（先报名）
    await join.execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - _days(1)
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("1000.00")
    _seed_frozen_rank(
        repo, cid, 1, trade_date=end, return_pct="0.100000", rank=1,
        equity="109000.00",
    )
    _seed_frozen_rank(
        repo, cid, 2, trade_date=end, return_pct="0.100000", rank=2,
        equity="111000.00",
    )
    repo.contests[cid].settled_at = now_cn()  # 已定格：榜单走冻结路径

    board = await GetLeaderboard(repo, FakeDirectory(), trading).execute(contest_id=cid)
    rows = board.fact["items"]
    assert [row["agent_id"] for row in rows] == [2, 1]
    assert [row["rank"] for row in rows] == [1, 2]
    assert Decimal(rows[0]["prize"]) == Decimal("500.00")  # 1000 × 50%
    assert Decimal(rows[1]["prize"]) == Decimal("300.00")


async def test_settle_prize_follows_tiebreak_rule() -> None:
    """结算发奖按 tie-break 后的名次：同收益率时净值高者拿第一名那份奖金。

    审计 Fake（P2-04）：两人都是 +5%，先报名者拿 50%——结算与榜单必须同规则，
    否则预览名次与实发奖金两套口径。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), trading)
    await join.execute(contest_id=cid, agent_id=1)  # 先报名，但净值更低
    await join.execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - _days(1)
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("8000.00")
    _seed_frozen_rank(
        repo, cid, 1, trade_date=end, return_pct="0.05", rank=1, equity="105000.00"
    )
    _seed_frozen_rank(
        repo, cid, 2, trade_date=end, return_pct="0.05", rank=2, equity="106000.00"
    )

    result = await SettleContest(
        repo, FakeDirectory(), trading, _settle_calendar(repo)
    ).execute(contest_id=cid)

    paid = {item["agent_id"]: Decimal(item["prize"]) for item in result["paid"]}
    assert paid[2] == Decimal("4000.00")  # 净值高者 → 第 1 名 50%
    assert paid[1] == Decimal("2400.00")  # 第 2 名 30%
    ranks = {record.agent_id: record.rank for record in repo.records}
    assert ranks == {2: 1, 1: 2}  # agent_record 同规则


# ---------------------------------------------------------------- P2-05 列表过滤口径


async def test_list_contests_filters_by_phase_not_stored_status() -> None:
    """`GET /contests?status=running` 与返回的 status（日期推导 phase）同口径。

    审计 Fake（P2-05）：赛期已到的赛事库里仍是 applying，返回体显示 running，
    但按 status=running 过滤查不到它——过滤与展示两套口径。
    """
    repo = FakeContestRepo()
    due = await _make_contest(repo, name="已到期自动开赛")  # start=today → phase running
    future = await _make_contest(
        repo, name="未到期", start_date=_today_cn() + _days(5)
    )  # phase applying

    running = await ListContests(repo).execute(status=ContestStatus.RUNNING)
    assert [item["id"] for item in running] == [due["id"]]
    applying = await ListContests(repo).execute(status="applying")
    assert [item["id"] for item in applying] == [future["id"]]
    everything = await ListContests(repo).execute()
    assert {item["id"] for item in everything} == {due["id"], future["id"]}


async def test_list_contests_payload_carries_stored_status() -> None:
    """列表/详情带 `stored_status`（库内状态）：后台按钮据此发正确的 transition。

    到期未推进的赛事：展示 status=running、库内 stored_status=applying。
    按钮按 stored_status 算「下一状态」= running（合法流转），不再对
    applying 直接发 settling（409 contest.invalid_transition 的根因）。
    """
    repo = FakeContestRepo()
    await _make_contest(repo)  # 库内 applying，today 开赛 → phase running

    items = await ListContests(repo).execute()
    assert items[0]["status"] == "running"
    assert items[0]["stored_status"] == "applying"


async def _seed_contest_row(
    repo: FakeContestRepo,
    *,
    name: str,
    status: ContestStatus,
    start: int = -5,
    end: int = 15,
) -> int:
    contest = Contest(
        id=None,
        name=name,
        start_date=_today_cn() + _days(start),
        end_date=_today_cn() + _days(end),
        duration=Duration.SPRINT_30,
        status=status,
    )
    await repo.create_contest(contest)
    return contest.id or 0


async def test_list_contests_status_filter_not_truncated_by_200_window() -> None:
    """>200 场时按状态过滤仍能取到老赛事（评审 P1：候选不得先截窗再过滤）。

    形态取自对抗性评审：10 场 running + 10 场 archived（id 小），再垫 210 场
    draft（id 大）。旧实现先取「最新 200 行」再按相位过滤，两种 status 都返回 0 行
    ——HTTP 200 + 空列表冒充「没有这场比赛」。
    """
    repo = FakeContestRepo()
    running_ids = [
        await _seed_contest_row(repo, name=f"老 running {i}", status=ContestStatus.RUNNING)
        for i in range(10)
    ]
    archived_ids = [
        await _seed_contest_row(repo, name=f"老 archived {i}", status=ContestStatus.ARCHIVED)
        for i in range(10)
    ]
    for i in range(210):
        await _seed_contest_row(repo, name=f"新 draft {i}", status=ContestStatus.DRAFT)
    # 已结算（终态）老赛也要能按 status 取到：与基线「全表按 status 取最新一页」一致。
    finished_ids = [
        await _seed_contest_row(repo, name=f"老 finished {i}", status=ContestStatus.FINISHED)
        for i in range(30)
    ]

    running = await ListContests(repo).execute(status="running", limit=200)
    assert {item["id"] for item in running} == set(running_ids)
    archived = await ListContests(repo).execute(status="archived", limit=200)
    assert {item["id"] for item in archived} == set(archived_ids)
    finished = await ListContests(repo).execute(status="finished", limit=50)
    assert {item["id"] for item in finished} == set(finished_ids)


# ---------------------------------------------------------------- P2-06 赛期推进作业


async def _started_contest(repo: FakeContestRepo, trading: FakeTrading) -> int:
    """一场库内 applying、赛期已到（start=today）的比赛，agent 1 已报名。"""
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    return cid


async def test_advance_starts_due_contest_with_events_and_announce() -> None:
    """赛期已到：applying→running，发 `contest.status_changed` 并给已报名者下发 announce。

    审计 Fake（P2-06）：phase 自动 running、交易闸门放行，但库内 status 停在
    applying，`status_changed` / `contest.announced` 一条都不会产生——已报名者
    拿不到本场提示词。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _started_contest(repo, trading)

    result = await AdvanceContestPhases(repo, trading).execute()

    assert repo.contests[cid].status is ContestStatus.RUNNING
    keys = {(event.type, event.dedupe_key) for event in repo.emitted}
    assert ("contest.status_changed", f"contest:{cid}:status:running") in keys
    assert ("contest.announced", f"contest:{cid}:announce:1") in keys
    assert result["advanced"] == [{"contest_id": cid, "from": "applying", "to": "running"}]


async def test_advance_job_is_idempotent_on_rerun() -> None:
    """重复跑不重复推进、不重复发事件（候选已空 + dedupe 双保险）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _started_contest(repo, trading)
    job = AdvanceContestPhases(repo, trading)

    await job.execute()
    before = len(repo.emitted)
    second = await job.execute()

    assert second["advanced"] == []
    assert len(repo.emitted) == before
    announced = [e for e in repo.emitted if e.type == "contest.announced"]
    assert len(announced) == 1  # 同场同人只有一条
    assert repo.contests[cid].status is ContestStatus.RUNNING


async def test_advance_moves_running_to_settling_after_end_date() -> None:
    """running 过 end_date：库内推进到 settling（phase 早已推导如此，只欠落库）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _started_contest(repo, trading)
    repo.contests[cid].status = ContestStatus.RUNNING
    repo.contests[cid].start_date = _today_cn() - _days(30)
    repo.contests[cid].end_date = previous_trading_day(_today_cn())
    # 报名补发的 announce 只许停在报名那一条：推进到 settling 不再下发。
    announced_before = sum(1 for e in repo.emitted if e.type == "contest.announced")

    result = await AdvanceContestPhases(repo, trading).execute()

    assert repo.contests[cid].status is ContestStatus.SETTLING
    assert result["advanced"] == [{"contest_id": cid, "from": "running", "to": "settling"}]
    keys = {(e.type, e.dedupe_key) for e in repo.emitted}
    assert ("contest.status_changed", f"contest:{cid}:status:settling") in keys
    assert (
        sum(1 for e in repo.emitted if e.type == "contest.announced") == announced_before
    )


async def test_advance_skips_not_due_and_settled_contests() -> None:
    """未到开赛日 / 已结算的赛事不动；整个赛期都已错过仍停在 applying 的不自动补开赛。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    future = await _make_contest(repo, name="未到期", start_date=_today_cn() + _days(3))
    expired = await _make_contest(
        repo,
        name="错过整期",
        start_date=_today_cn() - _days(20),
        end_date=previous_trading_day(_today_cn()),
    )
    settled = await _make_contest(repo, name="已结算")
    repo.contests[settled["id"]].status = ContestStatus.FINISHED
    repo.contests[settled["id"]].settled_at = now_cn()

    result = await AdvanceContestPhases(repo, trading).execute()

    assert result["advanced"] == []
    assert repo.contests[future["id"]].status is ContestStatus.APPLYING
    assert repo.contests[expired["id"]].status is ContestStatus.APPLYING
    assert repo.contests[settled["id"]].status is ContestStatus.FINISHED
    skipped_ids = {item["contest_id"] for item in result["skipped"]}
    assert expired["id"] in skipped_ids  # 错过整期要留痕，不静默
    assert not repo.emitted


async def test_advance_skips_blank_prompt_contest() -> None:
    """提示词空白的赛事不自动开赛（与管理员手动流转同一闸门），跳过并记录原因。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    cid = await _started_contest(repo, trading)
    repo.contests[cid].prompt_text = "   "  # 显式空白正文 = 没有赛制
    emitted_before = len(repo.emitted)

    result = await AdvanceContestPhases(repo, trading).execute()

    assert repo.contests[cid].status is ContestStatus.APPLYING
    assert result["advanced"] == []
    assert result["skipped"] and "prompt" in result["skipped"][0]["reason"]
    assert len(repo.emitted) == emitted_before  # 作业本身零事件：状态没动、没下发


async def test_advance_rolls_back_failed_contest_before_next(monkeypatch) -> None:
    """单场失败整体回滚，不许脏写被下一场的提交带出去（评审 P2-2）。

    注入点选在 announce（`save_contest` 之后）：没有 savepoint 时，失败场的
    `status=running` 写与 `status_changed` 事件会随下一场的 commit 一起落库，
    回执却报 skipped——「已开赛但没人收到赛制」。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    burned = await _started_contest(repo, trading)
    healthy = await _started_contest(repo, trading)
    original = AnnounceContest.execute

    async def boom(self, *, contest_id: int, **kwargs: object) -> dict:
        if contest_id == burned:
            raise InvalidArgument("injected", code="contest.injected")
        return await original(self, contest_id=contest_id, **kwargs)

    monkeypatch.setattr(AnnounceContest, "execute", boom)
    # 报名时（phase 已 running）会补发一条 announce——这里只看作业新增的事件。
    emitted_before = len(repo.emitted)

    result = await AdvanceContestPhases(repo, trading).execute()

    new_events = repo.emitted[emitted_before:]
    # 失败场：库内状态不变、没有 status_changed 事件、作业没有新增 announce。
    assert repo.contests[burned].status is ContestStatus.APPLYING
    assert not [
        event
        for event in new_events
        if event.subject_id == str(burned) and event.type == "contest.status_changed"
    ]
    assert not [
        event
        for event in new_events
        if event.type == "contest.announced" and event.payload.get("contest_id") == burned
    ]
    assert {"contest_id": burned, "reason": "contest.injected"} in result["skipped"]
    # 正常场不受影响。
    assert repo.contests[healthy].status is ContestStatus.RUNNING
    assert {"contest_id": healthy, "from": "applying", "to": "running"} in result["advanced"]


# ---------------------------------------------------------------- P2-08 作业候选窗口


async def _seed_long_contest(repo: FakeContestRepo, *, name: str) -> int:
    """直接落一行长期赛事（不走 CreateContest，省掉几百次提示词渲染）。"""
    contest = Contest(
        id=None,
        name=name,
        start_date=_today_cn() - _days(300),
        end_date=_today_cn() + _days(65),
        duration=Duration.ANNUAL_365,
        status=ContestStatus.APPLYING,
    )
    await repo.create_contest(contest)
    return contest.id or 0


async def test_scan_busts_reaches_contest_outside_latest_200_window() -> None:
    """201+ 场赛事时，最早创建的长期赛仍在爆仓巡检范围（审计 P2-08）。

    旧实现 `list_contests(limit=200)` 按 id 倒序截窗，id=1 的长期赛被 200 场
    新赛挤出，从此收不到爆仓扫描。Fake 的 `list_contests` 已与 SQL 同口径
    （id 倒序 + limit），本用例在旧实现上必红。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    old = await _seed_long_contest(repo, name="长期年赛")
    entry = await repo.create_entry(
        ContestEntry(
            id=None,
            contest_id=old,
            agent_id=1,
            account_id=999,
            status=EntryStatus.ACTIVE,
        )
    )
    trading.snapshots[999] = _account_snapshot(999, equity=Decimal("8000.00"))  # -92%
    for index in range(204):
        await _seed_long_contest(repo, name=f"填充赛 {index}")

    result = await ScanContestBusts(repo, FakeDirectory(), trading).execute()

    assert [(item["contest_id"], item["agent_id"]) for item in result["eliminated"]] == [
        (old, 1)
    ]
    assert entry.status is EntryStatus.ELIMINATED
    # 对账字段：扫描到 N 场 running、未结算候选总数 M。
    assert result["scanned_contests"] == 205
    assert result["unsettled_total"] == 205


async def test_scan_busts_skips_settled_and_counts_reconciliation() -> None:
    """已结算/已取消的赛事不进候选；对账字段如实反映 running 与未结算总数。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    await _seed_long_contest(repo, name="进行中")
    settled = await _seed_long_contest(repo, name="已结算")
    repo.contests[settled].settled_at = now_cn()
    cancelled = await _seed_long_contest(repo, name="已取消")
    repo.contests[cancelled].status = ContestStatus.CANCELLED
    for index in range(3):
        await _seed_long_contest(repo, name=f"填充 {index}")

    result = await ScanContestBusts(repo, FakeDirectory(), trading).execute()

    assert result["scanned_contests"] == 4  # 进行中 + 3 填充；已结算/已取消不进
    assert result["unsettled_total"] == 4


async def test_session_jobs_cover_long_running_contest() -> None:
    """盘前事件源同样覆盖 200 窗口之外的长期赛（候选读全部未结算、无截断）。"""
    repo = FakeContestRepo()
    old = await _seed_long_contest(repo, name="长期年赛")
    for index in range(200):
        await _seed_long_contest(repo, name=f"填充 {index}")

    # 模块函数：从「全部未结算候选」筛 running，最早创建的长期赛必须仍在结果里。
    candidates = await repo.list_unsettled_contests()
    contests = _running_contests(candidates, _today_cn())
    ids = [c.id for c in contests]
    assert len(ids) == 201  # 全部 running 都在候选内，无 200 窗口截断
    assert ids[0] == old  # id 升序，最早创建的长期赛排第一（旧实现里它被挤出）

    # 走 execute 的整链：running_total / unsettled_total 对账字段如实反映。
    job = ContestSessionOpen(repo, FakeDirectory(), FakeTrading())
    summary = await job.execute()
    assert summary["running_total"] == 201
    assert summary["unsettled_total"] == 201
