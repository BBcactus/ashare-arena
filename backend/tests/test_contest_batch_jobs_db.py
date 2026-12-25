"""竞赛两条日常作业改批量行情（Orca 跟踪项 111 / roadmap #34 残余②、#33③）真库护栏。

被改的是两条**每日作业**取净值/取身份的方式：`ContestSessionClose._close_one` 与
`ScanContestBusts.execute` 过去逐报名各调一次 `trading.snapshot()`（N 人场 = N 次交易会话
+ N 次行情请求），`ContestSessionClose` 还逐报名各查一次 identity。#313 只把**榜单**
（`GetLeaderboard`）批量化了，两条作业没跟上，于是同一个 `AccountSnapshot` 由两条代码路径
产生（口径分叉），且作业时长随报名人数线性增长——收盘作业写的是**结算名次与奖金的唯一
依据**（`leaderboard_snapshot`），巡检写的是**爆仓出局**，两条都是钱路径。

本片把两条作业换成与榜单同一组批量原语（每场一次 `get_many` + 一次 `snapshots_bulk`），
**判定口径一字不改**（见 docs/contest-config.md「两种缺口怎么区分」）。因此这里全部是
**行为不变**护栏，而不是新功能用例：

1. 常量调用数：`test_session_close_takes_quotes_and_identity_in_one_batch_per_contest` /
   `test_bust_scan_takes_quotes_in_one_batch_per_contest` — 50 人场与 200 人场，取行情/取身份的
   **端口调用次数相同**、一次批量覆盖全部持仓代码；巡检额外断**整作业**的 SELECT 次数相同，
   收盘另量出两个批量原语合起来的 SELECT 数与人数无关（不在整作业上断总 SELECT：收盘按人发
   N 条 `contest.session_close`、逐行 `sum_turnover`，那些天然是 N 形的，登记在 roadmap）。
   故障注入是真的——把作业改回逐账户 `snapshot()` 或逐报名 `directory.agent()`，用例立刻红。
2. 跨路径逐字段一致（`test_bulk_snapshots_match_per_account_path_and_persist_to_ranks`）：
   批量路径交给作业的 `AccountSnapshot`（equity / cash / market_value / initial_capital /
   gaps / stale / stale_codes / archived / positions_detail）与旧 `snapshot()` 路径逐字段相等，
   且收盘写进 `leaderboard_snapshot` 的 rank / return_pct / equity / stale_codes 与之一致。
3. 故障隔离（`test_quote_batch_failure_degrades_only_the_failing_account`）：整批抛错时只有
   真正拿不到行的账户降级为顶层 `quote.unavailable`，其余账户照常出实时价快照，
   坏账户不把同场其他人拖成 outage，且 outage 账户**不写** `stale_codes`。
4. 归档与爆仓语义回归（`test_archived_bust_and_suspended_semantics_survive_batching`）：
   归档者不写快照也不淘汰、爆仓者淘汰且事件只发一次（重放幂等）、停牌者不出局且带 stale 标记、
   账户缺失者只记 `account.missing` gap。
5. 目录批量等价（`test_directory_bulk_matches_single_lookup_including_missing_ids`）：
   `get_many` 与逐条 `agent()` 字段一致，查不到的 id 两边都是 None，空入参不发查询。
6. 批次粒度按赛事（`test_batches_are_cut_per_contest_not_merged_across_contests`）+
   身份缺失不收进净值批次（`test_close_skips_entry_without_identity_and_keeps_it_out_of_quote_batch`，
   PR #313 评审 P3-7 同口径）。
7. **批次相关半批丢行**（PR #316 对抗评审 P2 / 增量复评 P2-b）：上游「能拿多少拿多少」时，
   批量非空但某账户代码整批被丢——修复前批量路径不重试、按 `last_price` 降级估值，钱路径
   净值/淘汰相对旧逐账户路径分叉（评审实跑把一名不触线的在册选手判成爆仓）。`snapshots_bulk`
   现有两道兜底：**有界缺码补查**（至多 2 轮、每轮只按缺码整批请求一次）＋ 补查用尽后
   **逐账户回退**（只补本户缺口，最坏与旧路径同量级）。3 户与 60 户两种规模分别由
   `test_batch_related_half_drop_does_not_change_money_paths` /
   `test_refetch_exhausted_falls_back_per_account_at_scale` /
   `test_missing_code_refetch_is_bounded` 钉住。
8. **正确性评审 P3 收口**（PR #316）：跨路径比对按 `as_tuple()` **深比**（Decimal 含指数、
   纳入 `trades` 与 `positions_detail` 每个成员，P3-2）；淘汰事件 `dedupe_key` 字面量
   `elim:{cid}:{aid}` + 重评幂等（P3-4）；两条作业的调用经 `_ScopedContestRepository`
   收窄到本用例赛事，形状断言不再受同库残留 running 赛影响（P3-3——全库扫描行为本身由
   `test_competition_audit_p2b_db.py` 的 `test_list_unsettled_contests_sql_filter_no_window` /
   `test_scan_busts_reaches_oldest_contest_in_real_db` 钉住）。增量复评补两条分支护栏
   （P3-a/P3-b）：补查抛错不改变分类（`test_refetch_raising_after_successful_batch_matches_no_refetch`）、
   端口夹带未请求代码（夹带的是**别的账户真实持仓码**，去掉过滤会用夹带价覆盖真实报价 → 用例转红）不进入估值链路（`test_refetch_ignores_unrequested_codes_smuggled_by_port`）。

为什么必须真库：`snapshots_bulk` / `get_many` 是**SQL 形状**的改造（一次会话、`IN (...)` 批量、
`market.quotes` 单次端口调用），Fake 的批量方法只是「循环调单条」，证不出调用次数与
`leaderboard_snapshot` 真落库的行；归档态要真写 `capital_account.archived_at` 才走得到那条闸门。

批次粒度按赛事：两条作业都是**每场一次批量**，不跨赛合并——跨赛合并会让一场行情故障污染
其余场次，与 #313 的「故障域按账户隔离」相抵（见 `snapshots_bulk` 的逐账户兜底重试）。

seed / cleanup / 行情假源复用 `tests/test_competition_audit_p2b2_db.py` 与
`tests/test_contest_stale_valuation_db.py` 的 harness：每人一只唯一代码（`600000+idx`）、
比赛账户现金与初始资金各 100000、持仓 100 股 `last_price=10.00`。
"""

from __future__ import annotations

import uuid
from tests.calendar_fixtures import close_round_gate
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.competition.application.contest_autonomy import ContestSessionClose
from app.competition.application.contests import ScanContestBusts
from app.competition.domain.ports import AccountSnapshot
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _count_selects,
    _create_contest,
    _insert_entries_accounts,
    _PoisonQuotes,
    _seed_agents,
    _trading,
)
from tests.test_contest_stale_valuation_db import (
    _add_position,
    _code,
    _set_cash,
    _SparseQuotes,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


# ---------------------------------------------------------------- 端口记账壳
#
# 只记录「哪条路径被调了几次、带了哪些 id」，判定与取数全部走**真 adapter**——
# 护栏要证明的是作业的调用形状，不是假对象的行为。


class _SpyTrading(TradingAccountAdapter):
    """真 `TradingAccountAdapter` 的记账壳：分别统计逐账户与批量两条快照路径。"""

    def __init__(self, market: object) -> None:
        super().__init__(settings, market)  # type: ignore[arg-type]
        self.snapshot_calls: list[uuid.UUID] = []
        self.bulk_calls: list[list[uuid.UUID]] = []

    async def snapshot(
        self, account_id: uuid.UUID, *, now: datetime | None = None
    ) -> AccountSnapshot | None:
        self.snapshot_calls.append(account_id)
        return await super().snapshot(account_id, now=now)

    async def snapshots_bulk(
        self, account_ids: list[uuid.UUID], *, now: datetime | None = None
    ) -> dict[uuid.UUID, AccountSnapshot | None]:
        self.bulk_calls.append(list(account_ids))
        return await super().snapshots_bulk(account_ids, now=now)


class _SpyDirectory(SqlAgentDirectory):
    """真 `SqlAgentDirectory` 的记账壳：`agent()` 单查必须归零，`get_many()` 每场一次。"""

    def __init__(self) -> None:
        self.agent_calls: list[uuid.UUID] = []
        self.get_many_calls: list[list[uuid.UUID]] = []

    async def agent(self, agent_id: uuid.UUID) -> Any:
        self.agent_calls.append(agent_id)
        return await super().agent(agent_id)

    async def get_many(self, agent_ids: list[uuid.UUID]) -> dict[Any, Any]:
        self.get_many_calls.append(list(agent_ids))
        return await super().get_many(agent_ids)


class _ScopedContestRepository(SqlContestRepository):
    """只返回本用例造的赛事（正确性评审 P3-3）。

    两条作业按设计扫**全库** running 赛；同库若残留别的用例的 running 赛，它们的行情
    请求会混进本用例的「每场一次批量 / SELECT 次数」这类**形状**测量，造成假红（评审
    实测残留时行情批次变成 `[6, 9, 50]`）。这里只把候选集收窄到本用例的赛事——作业、
    adapter、真库都不变，全库扫描行为本身由 `test_competition_audit_p2b_db.py` 的
    `test_list_unsettled_contests_sql_filter_no_window` /
    `test_scan_busts_reaches_oldest_contest_in_real_db` 钉住。
    """

    def __init__(self, session: Any, contest_ids: list[int]) -> None:
        super().__init__(session)
        self._scoped_ids = set(contest_ids)

    async def list_unsettled_contests(self) -> list[Any]:
        contests = await super().list_unsettled_contests()
        return [contest for contest in contests if contest.id in self._scoped_ids]


def _batches_touching(calls: list[list[str]], wanted: set[str]) -> list[list[str]]:
    """行情请求批次里与 `wanted` 有交集的那几批。"""
    return [call for call in calls if set(call) & wanted]


def _assert_single_covering_batch(
    calls: list[list[str]], wanted: set[str], *, label: str
) -> None:
    """`wanted` 里每个代码恰好被**一次**行情请求覆盖（N 次逐账户请求会红）。"""
    hit = _batches_touching(calls, wanted)
    assert len(hit) == 1, (
        f"{label}：本场持仓代码分布在 {len(hit)} 次行情请求里，应为 1 次批量"
        f"（逐账户取快照的红点：{[len(c) for c in hit]}）"
    )
    assert set(hit[0]) >= wanted, (
        f"{label}：批量请求没覆盖全部持仓代码，缺 {sorted(wanted - set(hit[0]))}"
    )


def _same_value(lhs: Any, rhs: Any) -> bool:
    """标量深比（P3-2）：Decimal 用 `as_tuple()`（连**指数**一起比，`==` 抓不到
    `1.0` vs `1.00`；`leaderboard_snapshot` 列精度升级后这条尤其重要）。"""
    if isinstance(lhs, Decimal) or isinstance(rhs, Decimal):
        return (
            isinstance(lhs, Decimal)
            and isinstance(rhs, Decimal)
            and lhs.as_tuple() == rhs.as_tuple()
        )
    return lhs == rhs


def _assert_snapshot_identical(
    many: AccountSnapshot, one: AccountSnapshot, *, label: str
) -> None:
    """跨路径逐字段递归深比（评审 P3-2 口径）：含 `trades` 与 `positions_detail` 每个成员。

    漏 `trades` 会放过「批量按错误日窗计成交笔数」；Decimal 只用 `==` 会放过指数差异
    （`100.0` 与 `100.00` 相等但落库精度不同）。两侧必须**逐位**一致。
    """
    for field in (
        "account_id",
        "initial_capital",
        "cash",
        "market_value",
        "equity",
        "positions",
        "trades",
        "gaps",
        "stale_codes",
        "archived",
    ):
        lhs, rhs = getattr(many, field), getattr(one, field)
        assert _same_value(lhs, rhs), f"{label}: 字段 {field} 两条路径不一致：bulk={lhs!r} per={rhs!r}"
    assert many.stale is one.stale, f"{label}: stale 标记不一致"
    assert len(many.positions_detail) == len(one.positions_detail), (
        f"{label}: positions_detail 长度不一致："
        f"bulk={len(many.positions_detail)} per={len(one.positions_detail)}"
    )
    for index, (lhs_row, rhs_row) in enumerate(
        zip(many.positions_detail, one.positions_detail)
    ):
        for field in ("code", "name", "qty", "cost_price", "last_price", "market_value", "stale"):
            a, b = getattr(lhs_row, field), getattr(rhs_row, field)
            assert _same_value(a, b), (
                f"{label}: positions_detail[{index}].{field} 不一致：bulk={a!r} per={b!r}"
            )


# ---------------------------------------------------------------- 真库小工具


async def _archive_account(account_id: uuid.UUID) -> None:
    """把账户收口归档并清零（「账户已归档但报名仍 ACTIVE」的异常形态，审计 P2-12）。

    `release_contest_account` 的正常产物就是 `archived_at` 非空 + cash/initial_capital 清零，
    这里直接落 SQL 复现该形态，不依赖收口链路。
    """
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE capital_account SET archived_at = :ts, cash = 0, initial_capital = 0 "
                "WHERE id = :id"
            ),
            {"ts": datetime.now(tz=CN_TZ), "id": account_id},
        )
        await session.commit()


async def _snapshot_rows(contest_id: int) -> list[dict]:
    """读回本场 `leaderboard_snapshot` 的行（收盘作业的钱路径产物）。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, rank, return_pct, equity, stale_codes "
                    "FROM leaderboard_snapshot WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [
        {
            "agent_id": r[0],
            "rank": r[1],
            "return_pct": Decimal(str(r[2])),
            "equity": Decimal(str(r[3])),
            "stale_codes": list(r[4] or []),
        }
        for r in rows
    ]


async def _eliminated_event_count(contest_id: int, agent_id: uuid.UUID) -> int:
    """`contest.eliminated` 事件条数（dedupe_key 幂等的直接证据）。"""
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM event WHERE type = 'contest.eliminated' "
                        "AND subject_type = 'contest' AND subject_id = :cid "
                        "AND payload->>'agent_id' = :aid"
                    ),
                    {"cid": str(contest_id), "aid": str(agent_id)},
                )
            ).scalar_one()
        )


async def _eliminated_dedupe_key(contest_id: int, agent_id: uuid.UUID) -> str | None:
    """`contest.eliminated` 事件行的 dedupe_key（字面量护栏用）。"""
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT dedupe_key FROM event WHERE type = 'contest.eliminated' "
                    "AND subject_type = 'contest' AND subject_id = :cid "
                    "AND payload->>'agent_id' = :aid"
                ),
                {"cid": str(contest_id), "aid": str(agent_id)},
            )
        ).scalar_one_or_none()


async def _entry_status(contest_id: int, agent_id: uuid.UUID) -> str:
    async with session_scope() as session:
        return str(
            (
                await session.execute(
                    text(
                        "SELECT status FROM contest_entry "
                        "WHERE contest_id = :cid AND agent_id = :aid"
                    ),
                    {"cid": contest_id, "aid": agent_id},
                )
            ).scalar_one()
        )


async def _seed_field(tag: str, n: int) -> tuple[int, list[dict], dict[int, uuid.UUID]]:
    """造一场 running 赛 + n 个在册报名（每人一账户一只唯一代码持仓）。"""
    seeded = await _seed_agents(tag, n)
    contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
    accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
    return contest_id, seeded, accounts


# ---------------------------------------------------------------- 护栏 1：常量调用数


async def test_session_close_takes_quotes_and_identity_in_one_batch_per_contest() -> None:
    """收盘作业：每场**一次** `snapshots_bulk` + 一次 `get_many`，调用次数与人数无关。

    红点（基线）：`_close_one` 对每个 ACTIVE 报名 `await trading.snapshot(account_id)`
    与 `await directory.agent(agent_id)`，50 人场 = 50+50 次端口调用、50 次行情请求，
    200 人场 = 200+200 次——随人数线性增长，且与 #313 已批量化的榜单分叉成两套净值代码。
    """
    sizes: dict[int, tuple[int, int]] = {}
    shapes: dict[int, tuple[int, int]] = {}
    tags: list[list[Any]] = []
    try:
        for n in (50, 200):
            tag = f"i111close{n}-{uuid.uuid4().hex[:6]}"
            tags.append([tag, 0])
            contest_id, seeded, accounts = await _seed_field(tag, n)
            tags[-1][1] = contest_id
            my_accounts = {accounts[r["idx"]] for r in seeded}
            my_codes = {_code(r["idx"]) for r in seeded}
            my_agents = {r["agent_id"] for r in seeded}
            market = _SparseQuotes(set())
            trading = _SpyTrading(market)
            directory = _SpyDirectory()
            async with session_scope() as session:
                await ContestSessionClose(
                    _ScopedContestRepository(session, [contest_id]), directory, trading
                ).execute(**close_round_gate())
            # 取净值只走批量：逐账户 `snapshot()` 一次都不该被调。
            assert trading.snapshot_calls == [], (
                f"收盘作业仍逐账户取快照：{len(trading.snapshot_calls)} 次 snapshot()"
            )
            mine = [call for call in trading.bulk_calls if set(call) & my_accounts]
            assert len(mine) == 1, f"本场净值应一次批量取完，实际 {len(mine)} 次"
            assert set(mine[0]) >= my_accounts, "批量快照没覆盖本场全部账户"
            # 取身份只走批量。
            assert directory.agent_calls == [], (
                f"收盘作业仍逐报名查目录：{len(directory.agent_calls)} 次 agent()"
            )
            mine_agents = [c for c in directory.get_many_calls if set(c) & my_agents]
            assert len(mine_agents) == 1, "本场身份应一次批量取完"
            assert set(mine_agents[0]) >= my_agents
            # 行情端口：一次批量覆盖全部持仓代码。
            _assert_single_covering_batch(market.calls, my_codes, label=f"{n} 人场")
            sizes[n] = (len(mine), len(mine_agents))
            # 补上 O(1) 形状：这两个批量原语合起来的**读查询数**必须与人数无关。
            # （不在整作业上断总 SELECT 数——收盘按人发 N 条事件、逐行 `sum_turnover`，
            # 那部分是 N 形的，见模块 docstring。）
            async def _shape(
                trading=trading,
                directory=directory,
                accounts=tuple(my_accounts),
                agents=tuple(my_agents),
            ) -> int:
                await trading.snapshots_bulk(list(accounts))
                await directory.get_many(list(agents))
                return len(accounts)

            reads, covered = await _count_selects(_shape)
            shapes[n] = (reads, covered)
            # 清掉本场，下一轮（不同人数）从同样的库状态起算。
            await _cleanup(tag, [contest_id])
            tags.pop()
        assert sizes[50] == sizes[200] == (1, 1), f"端口调用次数随人数变化：{sizes}"
        assert shapes[50][0] == shapes[200][0], (
            f"批量原语的读查询数随人数变化：50→{shapes[50][0]} 200→{shapes[200][0]}（疑似 N+1）"
        )
        assert shapes[50][1] == 50 and shapes[200][1] == 200
    finally:
        for entry in tags:
            await _cleanup(entry[0], [entry[1]] if entry[1] else [])


async def test_bust_scan_takes_quotes_in_one_batch_per_contest() -> None:
    """爆仓巡检：每场一次 `snapshots_bulk`，整作业读查询次数不随报名人数增长。

    红点（基线）：逐报名 `snapshot()` = 每人 3 次读（账户 / 持仓 / 今日成交）+ 1 次行情，
    50 人场与 200 人场的 SELECT 次数必然不同。巡检不写榜单也不按人发事件（只有真爆仓才发），
    所以这里能像 #313 的 `test_leaderboard_query_count_is_constant` 那样直接断**整作业**的
    SELECT 次数相同——把作业改回逐账户取快照，本用例的两个数字立刻分开。
    """
    sizes: dict[int, tuple[int, int]] = {}
    tags: list[list[Any]] = []
    try:
        for n in (50, 200):
            tag = f"i111bust{n}-{uuid.uuid4().hex[:6]}"
            tags.append([tag, 0])
            contest_id, seeded, _accounts = await _seed_field(tag, n)
            tags[-1][1] = contest_id
            my_codes = {_code(r["idx"]) for r in seeded}
            my_agents = {r["agent_id"] for r in seeded}
            market = _SparseQuotes(set())
            trading = _SpyTrading(market)

            async def _run(
                trading=trading, market=market, my_agents=my_agents, contest_id=contest_id
            ) -> int:
                async with session_scope() as session:
                    result = await ScanContestBusts(
                        _ScopedContestRepository(session, [contest_id]), SqlAgentDirectory(), trading
                    ).execute()
                # 巡检回执全库有效，只校验本场无人触线（别人的残留赛不归本用例管）。
                assert [i for i in result["eliminated"] if i["agent_id"] in my_agents] == [], (
                    "夹具前提：无人触线，不该淘汰任何人"
                )
                return len(market.calls)

            selects, quote_calls = await _count_selects(_run)
            sizes[n] = (selects, quote_calls)
            assert trading.snapshot_calls == [], "巡检仍逐账户取快照"
            _assert_single_covering_batch(market.calls, my_codes, label=f"{n} 人场")
            await _cleanup(tag, [contest_id])
            tags.pop()
        assert sizes[50][0] == sizes[200][0], (
            f"巡检读查询次数随人数变化：50→{sizes[50][0]} 200→{sizes[200][0]}（疑似 N+1）"
        )
        assert sizes[50][1] == sizes[200][1] == 1, f"行情请求次数随人数变化：{sizes}"
    finally:
        for entry in tags:
            await _cleanup(entry[0], [entry[1]] if entry[1] else [])


# ---------------------------------------------------------------- 护栏 2：跨路径逐字段一致


async def test_bulk_snapshots_match_per_account_path_and_persist_to_ranks() -> None:
    """批量路径交给作业的快照，与旧 `snapshot()` 路径逐字段相等，且落库行一致。

    这是本片唯一真正的风险面：钱路径的净值换了取法，必须证明「取到的东西一模一样」。
    断言分两段——① 端口层：同一夹具下 `snapshots_bulk` 与逐账户 `snapshot` 的
    equity / cash / market_value / initial_capital / gaps / stale / stale_codes / archived /
    positions_detail 逐字段相等；② 作业层：收盘写进 `leaderboard_snapshot` 的
    rank / return_pct / equity / stale_codes 等于按①的逐账户参考值算出的名次，
    且作业走的是批量路径（`snapshot_calls == []`，基线红点）。
    """
    tag = f"i111agree-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 4)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # 停牌形态需要「一只缺行 + 一只健康」：单持仓账户的唯一代码缺失按 P2-1 定案
        # 归为整批不可用，不写 stale_codes（docs/contest-config.md「两种缺口怎么区分」）。
        for idx in (1, 2, 3, 4):
            await _add_position(accounts[idx], _code(9))
        missing = {_code(2)}
        ids = [accounts[idx] for idx in (1, 2, 3, 4)]

        # ① 端口层逐字段对照：两条路径必须是同一份口径。
        missing_quotes = _SparseQuotes(missing)
        bulk = await _trading(missing_quotes).snapshots_bulk(ids)
        per_account = _trading(_SparseQuotes(missing))
        reference: dict[uuid.UUID, AccountSnapshot] = {}
        for account_id in ids:
            one = await per_account.snapshot(account_id)
            many = bulk[account_id]
            assert one is not None and many is not None
            reference[account_id] = one
            _assert_snapshot_identical(many, one, label=f"账户 {account_id}")

        # ② 作业层：收盘落库的行等于按逐账户参考值重算的名次。
        market = _SparseQuotes(missing)
        trading = _SpyTrading(market)
        directory = _SpyDirectory()
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), directory, trading
            ).execute(**close_round_gate())
        assert trading.snapshot_calls == [], "收盘作业仍逐账户取快照（批量路径未生效）"
        rows = {row["agent_id"]: row for row in await _snapshot_rows(contest_id)}
        assert set(rows) == {r["agent_id"] for r in seeded}, f"名次快照人数不对：{sorted(rows)}"
        for row_seed in seeded:
            agent_id = row_seed["agent_id"]
            snap = reference[accounts[row_seed["idx"]]]
            assert snap is not None
            base = snap.initial_capital or Decimal("100000.00")
            assert rows[agent_id]["equity"] == snap.equity, "落库净值与逐账户净值不一致"
            assert rows[agent_id]["stale_codes"] == list(snap.stale_codes), (
                "落库降级代码与逐账户路径不一致"
            )
            expected_return = (
                ((snap.equity - base) / base).quantize(Decimal("0.000001")) if base > 0 else Decimal(0)
            )
            assert rows[agent_id]["return_pct"] == expected_return, "收益率口径被改动"
        # 停牌者（idx2 持 600002 缺行）净值按 last_price：100000 + 1000 + 1100。
        assert rows[seeded[1]["agent_id"]]["equity"] == Decimal("102100.00")
        assert rows[seeded[1]["agent_id"]]["stale_codes"] == [_code(2)]
        # 其余三人有实时价：100000 + 1100 + 1100。
        for idx in (1, 3, 4):
            assert rows[seeded[idx - 1]["agent_id"]]["equity"] == Decimal("102200.00")
            assert rows[seeded[idx - 1]["agent_id"]]["stale_codes"] == []
        # 名次：三人并列 102200 按 entry id 升序 tie-break，停牌者净值低排第 4（不出局、不垫 0）。
        assert [rows[r["agent_id"]]["rank"] for r in seeded] == [1, 4, 2, 3]
        assert f"{_code(2)}:quote.missing" in summary["gaps"]
        assert summary["snapshots"] >= 4
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 护栏 3：故障隔离


async def test_quote_batch_failure_degrades_only_the_failing_account() -> None:
    """整批行情抛错时只降级真正拿不到行的账户，其余账户照常出实时价快照（对齐 #313 P1-1）。

    攻击形态与 `test_snapshots_bulk_isolates_quote_failure_per_account` 同源：假源「批次里含
    毒码就整批抛错」。批量路径先一次全量请求（失败），再逐账户兜底重试收窄故障域——
    于是**只有**毒码持有人降级到 `last_price` 并记顶层 `quote.unavailable`，
    且**绝不**把该代码写进 `stale_codes`（源故障 ≠ 停牌，见 docs/contest-config.md）。

    红点（基线）：逐账户取快照时根本没有「一次批量」这个结构可言，且把作业退回
    `snapshot()` 会让 `snapshot_calls` 立刻非空、批量调用不是 1 次。
    """
    tag = f"i111isolate-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 4)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        poison = _code(2)
        market = _PoisonQuotes(poison, price="11.00")
        trading = _SpyTrading(market)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), trading
            ).execute(**close_round_gate())
        assert trading.snapshot_calls == []
        mine = [call for call in trading.bulk_calls if set(call) & set(accounts.values())]
        assert len(mine) == 1 and set(mine[0]) >= set(accounts.values()), (
            f"本场净值应一次批量取完，实际 {len(mine)} 次"
        )
        rows = {row["agent_id"]: row for row in await _snapshot_rows(contest_id)}
        # 一场故障不该把人踢出榜单：四人都照常有名次快照（占位与否由净值决定，与源故障无关）。
        assert set(rows) == {r["agent_id"] for r in seeded}, f"有报名被整批故障挤掉名次：{sorted(rows)}"
        # 健康账户：实时价 11.00 计（100000 + 1100），不带 outage、不写 stale_codes。
        for idx in (1, 3, 4):
            agent_id = seeded[idx - 1]["agent_id"]
            assert rows[agent_id]["equity"] == Decimal("101100.00"), (
                f"idx{idx} 被别的账户的毒码拖成降级价：{rows[agent_id]['equity']}"
            )
            assert rows[agent_id]["stale_codes"] == []
        # 毒码账户：按 last_price 10.00 估值（100000 + 1000），顶层 outage gap 有、
        # stale_codes 必须为空——否则一次行情源抖动被永久写成「这只票停牌」。
        victim = seeded[1]["agent_id"]
        assert rows[victim]["equity"] == Decimal("101000.00")
        assert rows[victim]["stale_codes"] == [], "整批故障被误写成单票停牌并落库"
        assert "quote.unavailable" in summary["gaps"]
        assert f"{poison}:quote.missing" not in summary["gaps"]
        # 兜底重试发生在 adapter 内部（整批失败后逐账户重试，#313 语义），不是作业退回
        # `snapshot()`：所以行情请求是「1 次全量 + 每账户 1 次重试」，而端口调用只有 1 次批量。
        assert len(market.calls) == 1 + len(accounts), (
            f"行情请求形态不符（应 1 次全量 + {len(accounts)} 次逐账户兜底）：{market.calls}"
        )
        assert market.calls[0] and poison in market.calls[0]
        # 健康账户的重试批次里不该再混进别人的毒码（故障域收在单账户）。
        assert all(len(call) == 1 for call in market.calls[1:]), market.calls[1:]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 护栏 8：批次相关半批丢行


class _BatchFragileQuotes:
    """批次相关半批丢行的行情源（PR #316 对抗评审 P2 的真实形态）。

    模拟东财 `ulist` 大批请求间歇断连退化为逐只、`legacy_failover` 非空即返回：
    **请求 ≥4 只时只回排序后的前半批，小批请求全部返回**。于是把不同账户的持仓代码
    合并成一批请求时，后半批里的账户会被「整批丢掉」，而它们单独请求时拿得到价——
    这正是批量合并会改变故障归属的形态。
    """

    def __init__(self, price: str = "11.00") -> None:
        self.calls: list[list[str]] = []
        self._price = Decimal(price)

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        self.calls.append(list(codes))
        ordered = sorted(set(codes))
        kept = ordered if len(ordered) < 4 else ordered[: len(ordered) // 2]
        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=self._price,
                change_pct=Decimal(0),
                prev_close=self._price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in kept
        }


class _BatchFragileSuspended(_BatchFragileQuotes):
    """半批丢行 + 丢掉的码**真停牌**（任何小批也拿不到）：补查必须有界、最终按 #314 分类。"""

    def __init__(self, suspended: set[str], price: str = "11.00") -> None:
        super().__init__(price=price)
        self.suspended = set(suspended)

    async def quotes(self, codes: list[str]):
        got = await super().quotes(codes)
        return {code: quote for code, quote in got.items() if code not in self.suspended}


async def test_batch_related_half_drop_does_not_change_money_paths() -> None:
    """批次相关半批丢行：批量路径的钱路径结论必须与旧逐账户 `snapshot()` 参考一致。

    PR #316 对抗评审 P2 的永久复现（评审夹具 `_BatchFragileQuotes` 重建）：三户各持
    {自有一码, 600009}，批量把 4 个代码合成一批，源只回前半批 → 600009 被丢、600003 所在户
    整户零覆盖。修复前 `snapshots_bulk` 不做缺码补查：

    - 甲/乙把被丢的 600009 读成「停牌」（`stale_codes=[600009]`，净值少 100）；
    - 丙（cash 7999.99）零覆盖 → 按 last_price 估值 equity 9999.99 → return -0.900 越线 →
      **巡检误淘汰**并写 `contest.eliminated`；逐账户口径 equity 10199.99 → -0.898 不触线。

    修复后（有界缺码补查）两路径逐字段一致：无人被淘汰、落库净值等于逐账户参考、
    600009 不再被误写成停牌。
    """
    tag = f"i316p2half-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        shared = _code(9)  # 600009：批量前半批里没有它
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], shared)
        # 丙的钱包钉在爆仓线边缘：last_price 估值 -0.900（触线）/ 实时价 -0.898（不触线）。
        await _set_cash(accounts[3], Decimal("7999.99"))
        ids = [accounts[1], accounts[2], accounts[3]]

        # 参考路径（旧口径）：逐账户 snapshot() 每户只发 2 个代码的小批 → 全拿到实时价。
        reference = {}
        for account_id in ids:
            reference[account_id] = await _trading(_BatchFragileQuotes()).snapshot(account_id)
            assert reference[account_id] is not None
        assert reference[accounts[3]].equity == Decimal("10199.99")
        assert reference[accounts[3]].stale_codes == ()

        # 巡检：修复前丙被误淘汰（return -0.900001 ≤ -0.90），修复后无人触线。
        async with session_scope() as session:
            scan = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]),
                _SpyDirectory(),
                _SpyTrading(_BatchFragileQuotes()),
            ).execute()
        my_agents = {r["agent_id"] for r in seeded}
        hit = [item for item in scan["eliminated"] if item["agent_id"] in my_agents]
        assert hit == [], f"批量合并改变了故障归属，误淘汰了在册选手：{hit}"
        assert await _eliminated_event_count(contest_id, seeded[2]["agent_id"]) == 0
        assert await _entry_status(contest_id, seeded[2]["agent_id"]) == "active"

        # 收盘：落库净值/降级标记与逐账户参考逐字段一致，且没有假的缺行/故障 gap。
        close_market = _BatchFragileQuotes()
        close_trading = _SpyTrading(close_market)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), close_trading
            ).execute(**close_round_gate())
        assert close_trading.snapshot_calls == []
        # 调用量：1 次整批 + 1 轮补查即恢复（4 码 → 缺 2 码 → 补回）＝ 2 次。
        assert len(close_market.calls) == 1 + 1, (
            f"半批丢行但一轮补查恢复时应为 2 次请求：{[len(c) for c in close_market.calls]}"
        )
        rows = {row["agent_id"]: row for row in await _snapshot_rows(contest_id)}
        for idx in (1, 2, 3):
            agent_id = seeded[idx - 1]["agent_id"]
            ref = reference[accounts[idx]]
            assert rows[agent_id]["equity"] == ref.equity, (
                f"idx{idx} 落库净值 {rows[agent_id]['equity']} != 逐账户参考 {ref.equity}"
            )
            assert rows[agent_id]["stale_codes"] == list(ref.stale_codes) == []
        assert not any(gap.endswith(f"{shared}:quote.missing") for gap in summary["gaps"]), (
            f"被批量丢掉的代码被误写成单票停牌：{summary['gaps']}"
        )
        assert "quote.unavailable" not in summary["gaps"]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_missing_code_refetch_is_bounded() -> None:
    """缺码补查有界：补查仍拿不到（真停牌）时，回退到逐账户也只补缺口、总请求有上界。

    夹具同上（半批丢行），但被丢的 {600003, 600009} 是真停牌——补查两轮仍为空，随后
    **逐账户回退**只对仍有缺码的 3 户各发一次小批（户 1/2 缺 600009、户 3 缺两码）。
    增量复评 P2-b 后总请求 = **1 次整批 + 2 轮补查 + 3 次逐账户回退 = 6 次**；最终分类仍是
    #314 口径：部分缺价户逐票 stale、零覆盖户只顶层 outage、绝不互相串味。
    把补查轮次上限改大（多补一轮 → 7 次）或改 0（不补查、直接回退 → 4 次）都会让调用量
    断言变红。
    """
    tag = f"i316p2bound-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        suspended = {_code(3), _code(9)}
        market = _BatchFragileSuspended(suspended)
        snaps = await _trading(market).snapshots_bulk(
            [accounts[1], accounts[2], accounts[3]]
        )
        # 1 次整批（4 码回 2 码）+ 2 轮补查（缺码 2 个，每轮仍空）+ 3 次逐账户回退（真停牌）。
        assert len(market.calls) == 1 + 2 + 3, (
            f"补查/回退的调用数未被钉住：{[len(c) for c in market.calls]}"
        )
        assert market.calls[0] == sorted({_code(1), _code(2), _code(3), _code(9)})
        assert all(call == [_code(3), _code(9)] for call in market.calls[1:3]), (
            f"补查应按缺码整批请求：{market.calls[1:3]}"
        )
        assert [call for call in market.calls[3:]] == [
            [_code(9)],
            [_code(9)],
            sorted({_code(3), _code(9)}),
        ], f"逐账户回退应只补本户缺口：{market.calls[3:]}"
        # 分类沿用 #314：部分缺价（甲/乙）逐票 stale；零覆盖（丙）只顶层 outage、不写 stale_codes。
        for idx in (1, 2):
            snap = snaps[accounts[idx]]
            assert snap is not None
            assert snap.stale_codes == (_code(9),)
            assert f"{_code(9)}:quote.missing" in snap.gaps
            assert "quote.unavailable" not in snap.gaps
        zero = snaps[accounts[3]]
        assert zero is not None
        assert "quote.unavailable" in zero.gaps
        assert zero.stale_codes == (), "补查仍零行 = 源故障，不能写成整户停牌"
        assert not any(":quote.missing" in gap for gap in zero.gaps)
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


class _FirstPartialThenFail:
    """第 0 次（整批）正常返回前半批，之后每次（补查 / 逐账户回退）都抛错（P3-a）。

    全仓带 `raise` 的行情假源只有「每次都抛」（`_AlwaysFail`）与「批内含毒码就抛」
    （`_PoisonQuotes`），都进不到「bulk_quotes 成功、补查抛错」这条分支。
    """

    def __init__(self, price: str = "11.00") -> None:
        self.calls: list[list[str]] = []
        self._price = Decimal(price)

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        self.calls.append(list(codes))
        if len(self.calls) > 1:
            raise RuntimeError("refetch failed")
        ordered = sorted(set(codes))
        kept = ordered if len(ordered) < 4 else ordered[: len(ordered) // 2]
        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=self._price,
                change_pct=Decimal(0),
                prev_close=self._price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in kept
        }


class _RefetchSmugglesExtra(_BatchFragileQuotes):
    """补查轮在应回的缺码之外**夹带一个别的账户真实持仓的代码**（端口违约形态，P3-1）。

    生产端口（`MarketDataMarketAdapter.quotes()` 的身份护栏）不会返回未请求代码；这里
    模拟端口违约，验证 adapter 的 `if code in requested` 过滤是唯一防线。夹带码刻意选
    **乙的持仓码 600002**（初批已拿到真实报价 11.00、补查轮未被请求）：没有过滤时
    `bulk_quotes.update(...)` 会用夹带价 99.99 **覆盖掉先前拿到的真实报价**，乙的估值
    随之改变——所以「夹带别人持仓码」才是真正能钉住过滤的形状（夹带无人持有的 `999999`
    时估值只遍历持仓码，去掉过滤也不可观察，钉不住）。
    """

    EXTRA = _code(2)  # 600002：乙自己的持仓码，初批已回、补查轮未请求

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        got = await super().quotes(codes)
        if len(self.calls) > 1:  # 补查轮：夹带一个从未被请求的代码，价格显著异常
            now = datetime.now()
            got = dict(got)
            got[self.EXTRA] = Quote(
                code=self.EXTRA,
                name=self.EXTRA,
                price=Decimal("99.99"),
                change_pct=Decimal(0),
                prev_close=Decimal("99.99"),
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
        return got


async def test_refetch_raising_after_successful_batch_matches_no_refetch() -> None:
    """整批成功 + 补查抛错：分类与「没有补查」逐字段一致、不炸（正确性增量评审 P3-a）。

    假源第 0 次正常返回前半批、之后每次（两轮补查 + 逐账户回退）都抛错。结果必须与同一
    缺口但源只是「没行」的参考源逐字段一致：甲/乙逐票 stale、丙零覆盖 outage、不写
    stale_codes——补查抛错不改变 #314 分类，也不把异常冒到作业/榜单。
    """
    tag = f"i316p3aflaky-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        ids = [accounts[1], accounts[2], accounts[3]]
        flaky = _FirstPartialThenFail()
        got = await _trading(flaky).snapshots_bulk(ids)
        reference = await _trading(_SparseQuotes({_code(3), _code(9)})).snapshots_bulk(ids)
        for account_id in ids:
            assert got[account_id] is not None and reference[account_id] is not None
            _assert_snapshot_identical(
                got[account_id], reference[account_id], label=f"账户 {account_id}"
            )
        # 调用形态：1 整批 + 2 轮补查（抛错）+ 3 次逐账户回退（抛错），一行异常都不外泄。
        assert len(flaky.calls) == 1 + 2 + 3, f"补查抛错后的调用形态异常：{flaky.calls}"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_refetch_ignores_unrequested_codes_smuggled_by_port() -> None:
    """补查夹带别的账户持仓码：未请求代码不得进入估值（P3-1 端口违约防线）。

    夹具：3 户各持 {自有码, 600009}；初批 4 码只回前 2（600001、600002），补查轮请求
    [600003, 600009] 时假源**额外夹带乙的持仓码 600002 @ 99.99**（它不在本轮请求里，
    但初批已经拿到过它的真实价 11.00）。若 `if code in requested` 过滤失效，
    `bulk_quotes.update(...)` 会用 99.99 覆盖真实报价 → 乙 equity 从 102200 变 111099；
    过滤生效时乙的估值与参考一致、600002 明细价仍是 11.00。夹带无人持有的代码
    （旧夹具的 999999）钉不住这条——估值只遍历持仓码，去掉过滤不可观察。
    """
    tag = f"i316p3bsmuggle-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        market = _RefetchSmugglesExtra()
        snaps = await _trading(market).snapshots_bulk(
            [accounts[1], accounts[2], accounts[3]]
        )
        # 夹具前提：初批 4 码回 2、补查 2 码回 2 并夹带乙的持仓码；夹带码不在补查请求里。
        assert len(market.calls) == 2, market.calls
        assert market.calls[1] == [_code(3), _code(9)]
        assert _RefetchSmugglesExtra.EXTRA not in market.calls[1]
        for idx in (1, 2, 3):
            snap = snaps[accounts[idx]]
            assert snap is not None
            assert snap.equity == Decimal("102200.00"), (
                f"idx{idx} 净值被夹带代码污染：{snap.equity}"
            )
            assert snap.stale_codes == () and snap.gaps == ()
            detail = {item.code: item for item in snap.positions_detail}
            assert sorted(detail) == sorted({_code(idx), _code(9)}), (
                f"持仓明细混入了不属于本账户的夹带代码：{sorted(detail)}"
            )
            if idx != 2:
                assert _RefetchSmugglesExtra.EXTRA not in detail, "夹带码出现在别人账户的明细里"
        # 乙自己那条 600002：必须是初批拿到的真实价 11.00，而不是补查夹带的 99.99。
        held = {item.code: item for item in snaps[accounts[2]].positions_detail}
        assert held[_RefetchSmugglesExtra.EXTRA].last_price == Decimal("11.00"), (
            "夹带价覆盖了先前拿到的真实报价"
        )
        assert held[_RefetchSmugglesExtra.EXTRA].market_value == Decimal("1100.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_refetch_exhausted_falls_back_per_account_at_scale() -> None:
    """补查用尽后的逐账户回退：60 户场不再有账户被钱路径误判（增量复评 P2-b）。

    复评用本文件的 `_BatchFragileQuotes` 放大到 60 户实测：每户持「自持码 + 共享码 600099」
    （100 股，last_price 10.00），31..60 户 cash=7950（逐账户实时价 equity=10150、
    return=-0.8985，不触 -0.90）。批量初批 61 码只回前 30 → 补查 31 码回 15 → 补查 16 码
    回 8，**两轮用尽仍缺 8 码**（600054..600060 + 600099）：7 户零覆盖按 last_price 估值
    equity=9950、return=-0.9005，**被巡检误淘汰并写 `contest.eliminated`**，收盘 60/60 行
    净值降级且 7 户落库无痕。修复后（补查用尽 → 逐账户回退只补缺口）两条路径重新一致。

    调用量断言（增量复评要求）：1 次整批（61 码）+ 2 轮补查（31/16 码）+ 8 次逐账户回退
    （回退时仍缺 8 码，每码一次：共享码 600099 被第一户补回后其余户不再重复请求）＝ 11 次。
    """
    tag = f"i316p2bscale-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 60)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        shared = _code(99)
        for idx in range(1, 61):
            await _add_position(accounts[idx], shared)
        for idx in range(31, 61):
            await _set_cash(accounts[idx], Decimal("7950.00"))
        ids = [accounts[idx] for idx in range(1, 61)]

        # 逐账户参考（旧口径）：每户 2 码小批全给 → 全部实时价。
        reference = {}
        for account_id in ids:
            snap = await _trading(_BatchFragileQuotes()).snapshot(account_id)
            assert snap is not None
            reference[account_id] = snap
        assert reference[accounts[54]].equity == Decimal("10150.00")
        assert reference[accounts[54]].stale_codes == ()

        # 巡检：修复前 54..60 共 7 户被误淘汰；修复后无人触线。
        async with session_scope() as session:
            scan = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]),
                _SpyDirectory(),
                _SpyTrading(_BatchFragileQuotes()),
            ).execute()
        my_agents = {r["agent_id"] for r in seeded}
        hit = [item for item in scan["eliminated"] if item["agent_id"] in my_agents]
        assert hit == [], f"规模化半批丢行下仍有账户被误淘汰：{hit}"
        for idx in range(54, 61):
            assert await _eliminated_event_count(contest_id, seeded[idx - 1]["agent_id"]) == 0
            assert await _entry_status(contest_id, seeded[idx - 1]["agent_id"]) == "active"

        # 收盘：60 行全部与逐账户参考一致；没有任何假缺行/假故障 gap。
        market = _BatchFragileQuotes()
        close_trading = _SpyTrading(market)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), close_trading
            ).execute(**close_round_gate())
        assert close_trading.snapshot_calls == []
        rows = {row["agent_id"]: row for row in await _snapshot_rows(contest_id)}
        assert set(rows) == my_agents
        degraded = 0
        for idx in range(1, 61):
            agent_id = seeded[idx - 1]["agent_id"]
            ref = reference[accounts[idx]]
            if rows[agent_id]["equity"] != ref.equity or list(rows[agent_id]["stale_codes"]):
                degraded += 1
            assert rows[agent_id]["equity"] == ref.equity, (
                f"idx{idx} 落库净值 {rows[agent_id]['equity']} != 逐账户参考 {ref.equity}"
            )
            assert rows[agent_id]["stale_codes"] == list(ref.stale_codes) == []
        assert degraded == 0, f"{degraded}/60 行落库净值或降级标记与逐账户口径不一致"
        assert not any(gap.endswith(f"{shared}:quote.missing") for gap in summary["gaps"]), (
            f"共享码被误写成单票停牌：{summary['gaps']}"
        )
        assert "quote.unavailable" not in summary["gaps"]

        # 调用量：1 整批（61 码）+ 2 轮补查（31/16 码）+ 8 次逐账户回退（仍缺 8 码各一次）。
        expected_fallback = sorted([_code(i) for i in range(54, 61)] + [shared])
        assert len(market.calls) == 1 + 2 + len(expected_fallback), (
            f"调用形态不符：[{', '.join(str(len(c)) for c in market.calls)}]"
        )
        assert len(market.calls[0]) == 61
        assert len(market.calls[1]) == 31
        assert len(market.calls[2]) == 16
        assert sorted(call[0] for call in market.calls[3:]) == expected_fallback, (
            f"回退批次应覆盖仍缺的 8 个码：{market.calls[3:]}"
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 护栏 4：归档 / 爆仓语义


async def test_archived_bust_and_suspended_semantics_survive_batching() -> None:
    """五类账户在批量路径下语义不变：归档不写不淘、真爆仓淘汰且事件幂等、停牌排中间。

    夹具（同一场，行情源只对 `_code(3)` 缺行）：
    - idx1 **已归档但报名仍 ACTIVE**（cash / initial_capital 清零）：净值 1100 → 按零算就是
      -0.989 爆仓。收盘不得写它的名次快照、巡检不得淘汰它（审计 P2-12 / roadmap #29），
      两边都只记 gap `agent:{id}.account.archived`。
    - idx2 **真爆仓**（cash 0，两只实时价持仓 → 净值 2200 → -0.978 ≤ -0.90 触线）：被淘汰、
      `contest.eliminated` 事件重放两次也只一条（dedupe_key + 状态不再是 ACTIVE）。
    - idx3 **停牌**（cash 90000 + 缺行那只按 last_price 1000 + 健康那只 1100 = 92100 → -0.079）：
      不出局、按降级价排在中间，快照行带 `stale_codes`。
    - idx4 健康（101100 → +0.011）：排第 1。
    - idx5 **账户缺失**（报名行的 `account_id` 指向不存在的账户）：批量原语对不存在的 id
      映射到 None，与逐账户 `snapshot()` 返回 None 同口径 → 只记
      `agent:{id}.account.missing`，不淘汰、不写快照。
    """
    tag = f"i111semantics-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 5)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3, 4):
            await _add_position(accounts[idx], _code(9))
        await _archive_account(accounts[1])
        await _set_cash(accounts[2], Decimal("0.00"))
        await _set_cash(accounts[3], Decimal("90000.00"))
        # idx5 的报名指向一个不存在的账户（`contest_entry.account_id` 无外键，可直接改）。
        dangling = uuid.uuid4()
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE contest_entry SET account_id = :acc "
                    "WHERE contest_id = :cid AND agent_id = :aid"
                ),
                {"acc": dangling, "cid": contest_id, "aid": seeded[4]["agent_id"]},
            )
            await session.commit()
        missing = _code(3)
        agent_of = {idx: seeded[idx - 1]["agent_id"] for idx in (1, 2, 3, 4, 5)}

        market = _SparseQuotes({missing})
        trading = _SpyTrading(market)
        async with session_scope() as session:
            scan = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), trading
            ).execute()
        assert trading.snapshot_calls == [], "巡检仍逐账户取快照"
        # 巡检回执是**全库**的（扫全部 running 赛事），只截取本场 agent 的淘汰结果——
        # 全量套件里别的用例若留下 running 赛，不能污染这里的断言。
        my_agents = set(agent_of.values())
        hit = [item["agent_id"] for item in scan["eliminated"] if item["agent_id"] in my_agents]
        assert hit == [agent_of[2]], f"只有真爆仓者该被淘汰，实际 {scan['eliminated']}"
        # 归档者不被淘汰、不发事件，只留 gap（批量路径的 equity=0 不得当成正常净值判爆仓）。
        assert agent_of[1] not in hit
        assert f"agent:{agent_of[1]}.account.archived" in scan["gaps"]
        assert await _eliminated_event_count(contest_id, agent_of[1]) == 0
        assert await _entry_status(contest_id, agent_of[1]) == "active"
        # 停牌者按 last_price 估值不出局。
        assert agent_of[3] not in hit
        assert f"{missing}:quote.missing" in scan["gaps"]
        # 账户缺失：批量对不存在的 id 给 None（与逐账户 `snapshot()` 返回 None 同口径），
        # 于是只记 gap——不淘汰、不发事件、不参与判定。
        assert f"agent:{agent_of[5]}.account.missing" in scan["gaps"]
        assert agent_of[5] not in hit
        assert await _eliminated_event_count(contest_id, agent_of[5]) == 0

        # 重放幂等：再扫一次，事件仍只有一条，状态不回摆。
        async with session_scope() as session:
            again = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), _SpyTrading(market)
            ).execute()
        assert [item["agent_id"] for item in again["eliminated"] if item["agent_id"] in my_agents] == []
        assert await _eliminated_event_count(contest_id, agent_of[2]) == 1
        assert await _entry_status(contest_id, agent_of[2]) == "eliminated"

        # 收盘：归档者与已被淘汰者都不写快照；停牌者写且带降级代码、名次在中间。
        close_trading = _SpyTrading(_SparseQuotes({missing}))
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), close_trading
            ).execute(**close_round_gate())
        assert close_trading.snapshot_calls == []
        assert f"agent:{agent_of[1]}.account.archived" in summary["gaps"]
        assert f"agent:{agent_of[5]}.account.missing" in summary["gaps"]
        rows = await _snapshot_rows(contest_id)
        stored = {row["agent_id"]: row for row in rows}
        assert agent_of[1] not in stored, "归档账户被写进名次快照（结算会当 -100% 爆仓）"
        assert agent_of[2] not in stored, "已淘汰报名不该有当日名次快照"
        assert set(stored) == {agent_of[3], agent_of[4]}
        assert stored[agent_of[4]]["rank"] == 1
        assert stored[agent_of[3]]["rank"] == 2
        assert stored[agent_of[3]]["equity"] == Decimal("92100.00")
        assert stored[agent_of[3]]["stale_codes"] == [missing], "停牌代码没随批量路径落库"
        assert stored[agent_of[4]]["stale_codes"] == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_batches_are_cut_per_contest_not_merged_across_contests() -> None:
    """批次粒度按赛事：一场一次 `snapshots_bulk` / `get_many`，不把多场并成一个批次。

    为什么单独钉这条：跨赛事合并能把调用数再降一次，看上去更快，但**一场的行情故障会污染
    其余场次**——`snapshots_bulk` 的故障域收窄到「本账户代码集」（#313 P1-1），前提是同一批
    里只有本场账户；并场后一场全源故障会让其余场次一起退化逐账户重试，回执也分不清是谁的锅。
    夹具：两场各 2 人，断两场拿到**各自独立**的批量调用（互不相交、各覆盖自己两人）。
    """
    tag = f"i111percontest-{uuid.uuid4().hex[:6]}"
    ids: list[int] = []
    try:
        seeded = await _seed_agents(tag, 4)
        group_a, group_b = seeded[:2], seeded[2:]
        contest_a = await _create_contest(f"{tag}A", prize_pool=Decimal("0.00"), running=True)
        contest_b = await _create_contest(f"{tag}B", prize_pool=Decimal("0.00"), running=True)
        ids = [contest_a, contest_b]
        accounts_a = await _insert_entries_accounts(contest_a, group_a, with_accounts=True)
        accounts_b = await _insert_entries_accounts(contest_b, group_b, with_accounts=True)
        mine = {accounts_a[i] for i in (1, 2)} | {accounts_b[i] for i in (3, 4)}
        trading = _SpyTrading(_SparseQuotes(set()))
        directory = _SpyDirectory()
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, ids), directory, trading
            ).execute(**close_round_gate())
        assert trading.snapshot_calls == []
        per_call = [set(call) & mine for call in trading.bulk_calls if set(call) & mine]
        assert len(per_call) == 2, f"两场应各得一次批量，实际 {len(per_call)} 次：{per_call}"
        # 两个批次互不相交（并场合并会在这里红：一批 4 个、另一批 0 个）。
        assert per_call[0].isdisjoint(per_call[1]), "两条作业把不同赛事的账户并进了同一批"
        assert {frozenset(batch) for batch in per_call} == {
            frozenset({accounts_a[1], accounts_a[2]}),
            frozenset({accounts_b[3], accounts_b[4]}),
        }, f"批次没按赛事切：{[sorted(b) for b in per_call]}"
        # 名次快照两场都写满（不并批不影响每人都有行）。
        assert summary["contests"] >= 2
        stored_a = {row["agent_id"] for row in await _snapshot_rows(contest_a)}
        stored_b = {row["agent_id"] for row in await _snapshot_rows(contest_b)}
        assert stored_a == {r["agent_id"] for r in group_a}
        assert stored_b == {r["agent_id"] for r in group_b}
    finally:
        await _cleanup(tag, ids)


# ---------------------------------------------------------------- 护栏 9：淘汰事件 dedupe_key


async def test_bust_elimination_event_dedupe_key_is_pinned() -> None:
    """淘汰事件的 dedupe_key 字面量 + 重评幂等在本片文件里自洽（正确性评审 P3-4）。

    评审的 M-g（把 `elim:{cid}:{aid}` 改成带时间戳）在本片原有护栏下全绿——重放走的是
    「状态已 eliminated → 不再进候选」，没测到 dedupe_key 本身；字面量只被
    `tests/test_competition.py::test_scan_marks_bust_and_emits_once` 钉住。这里补本片自己的钉：

    ① 事件行 `dedupe_key == f"elim:{contest_id}:{agent_id}"`（字面量）；
    ② 把报名状态改回 ACTIVE、重跑巡检——真爆仓会**再次**走到 `emit`，同 dedupe_key 的
       第二次投递必须被事件表幂等挡住（条数仍 1、key 不变）。改 dedupe_key 字面量或去掉
       幂等去重，这两条至少一条转红。

    注：重评时回执 `eliminated[]` 会再列一次该 agent（巡检回执是「本次扫到了谁」，
    不是事件日志）——幂等只约束**事件表**，这是既有语义，一并钉住防误读。
    """
    tag = f"i316p3dedupe-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _set_cash(accounts[1], Decimal("0.00"))  # 0 现金 + 100 股 × 11.00 → -0.989 爆仓
        agent_id = seeded[0]["agent_id"]
        market = _SparseQuotes(set())
        async with session_scope() as session:
            first = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), _SpyTrading(market)
            ).execute()
        assert [i["agent_id"] for i in first["eliminated"] if i["agent_id"] == agent_id] == [agent_id]
        pinned = f"elim:{contest_id}:{agent_id}"
        assert await _eliminated_dedupe_key(contest_id, agent_id) == pinned, (
            "淘汰事件的 dedupe_key 字面量变了（下游按它去重/对账）"
        )
        assert await _eliminated_event_count(contest_id, agent_id) == 1

        # 重评：状态改回 ACTIVE，让同一人再次走到 emit——幂等必须由 dedupe_key 兜住，
        # 而不是靠「状态已淘汰所以跳过」。
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE contest_entry SET status = 'active', eliminated_at = NULL, reason = '' "
                    "WHERE contest_id = :cid AND agent_id = :aid"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
            await session.commit()
        async with session_scope() as session:
            second = await ScanContestBusts(
                _ScopedContestRepository(session, [contest_id]), _SpyDirectory(), _SpyTrading(market)
            ).execute()
        assert [i["agent_id"] for i in second["eliminated"] if i["agent_id"] == agent_id] == [
            agent_id
        ], "夹具前提：重评时该 agent 应再次被判爆仓（才会真正触发第二次 emit）"
        assert await _eliminated_event_count(contest_id, agent_id) == 1, (
            "同 dedupe_key 的第二次淘汰事件没被幂等挡住"
        )
        assert await _eliminated_dedupe_key(contest_id, agent_id) == pinned
        assert await _entry_status(contest_id, agent_id) == "eliminated"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 护栏 5：目录批量等价
async def test_directory_bulk_matches_single_lookup_including_missing_ids() -> None:
    """`get_many` 与逐条 `agent()` 行为等价：查得到的字段一致，查不到的两边都是 None。

    本片不新增 `agents_many` 同义方法，而是用端口上**已有**的批量原语 `get_many`
    （`ports.py` 早已声明、`SqlAgentDirectory` 早已是一条 `id IN (...)` 查询），
    与 `GetLeaderboard` / `SettleContest` 的既有用法保持一致。这条用例把「等价」钉死，
    并覆盖 `None` 分支：作业据此记 `agent:{id}.missing`、不占名次。
    """
    tag = f"i111dir-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        directory = SqlAgentDirectory()
        unknown = uuid.uuid4()
        ids = [seeded[0]["agent_id"], unknown, seeded[1]["agent_id"]]
        bulk = await directory.get_many(ids)
        # 查不到的 id 不在结果里（`.get()` 即 None），且不得被凭空造出一个对象。
        assert unknown not in bulk
        assert bulk.get(unknown) is None
        assert await directory.agent(unknown) is None
        for agent_id in (seeded[0]["agent_id"], seeded[1]["agent_id"]):
            one = await directory.agent(agent_id)
            many = bulk.get(agent_id)
            assert one is not None and many is not None
            assert many.agent_id == one.agent_id
            assert (many.name, many.role, many.principal_id, many.status) == (
                one.name,
                one.role,
                one.principal_id,
                one.status,
            )
        # 空入参（作业里对应「本场无在册报名」）：返回空字典且**一条查询都不发**——
        # 批量原语若退化出一次 `IN ()` 查询或一次会话，这里的 SELECT 数就不是 0。
        async def _empty() -> int:
            found = await directory.get_many([])
            assert found == {}
            return len(found)

        selects, count = await _count_selects(_empty)
        assert count == 0, "空入参应返回空字典"
        assert selects == 0, f"空入参不该发查询（SELECT {selects} 次）"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_close_skips_entry_without_identity_and_keeps_it_out_of_quote_batch() -> None:
    """身份查不到的报名：记 `agent:{id}.missing`、不写名次快照，且其持仓代码不进行情批次。

    与 `GetLeaderboard` 的 PR #313 评审 P3-7 同口径——已删身份却仍持仓的账户不该把代码
    带进全批次行情（会与 P1-1 的故障域叠加）。基线逐账户路径同样先查身份再取快照，
    行为不变；这条钉的是批量化之后别把「身份缺失」的账户顺手算进净值批量里。
    """
    tag = f"i111noident-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    ghost_account: uuid.UUID | None = None
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        ghost_agent = uuid.uuid4()
        ghost_account = uuid.uuid4()
        ghost_principal = seeded[0]["principal_id"]
        ghost_code = _code(77)
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO capital_account "
                    "(id, principal_id, name, source, contest_id, owner_agent_id, "
                    " initial_capital, cash) "
                    "VALUES (:id, :pid, :name, 'contest', :cid, :aid, 100000.00, 100000.00)"
                ),
                {
                    "id": ghost_account,
                    "pid": ghost_principal,
                    "name": f"{contest_id}-ghost",
                    "cid": contest_id,
                    "aid": ghost_agent,
                },
            )
            await session.execute(
                text(
                    "INSERT INTO oms_position "
                    "(account_id, code, qty_total, qty_available, cost_price, last_price) "
                    "VALUES (:acc, :code, 100, 100, 10.0000, 10.000)"
                ),
                {"acc": ghost_account, "code": ghost_code},
            )
            await session.execute(
                text(
                    "INSERT INTO contest_entry (contest_id, agent_id, status, account_id) "
                    "VALUES (:cid, :aid, 'active', :acc)"
                ),
                {"cid": contest_id, "aid": ghost_agent, "acc": ghost_account},
            )
            await session.commit()
        market = _SparseQuotes(set())
        trading = _SpyTrading(market)
        directory = _SpyDirectory()
        async with session_scope() as session:
            summary = await ContestSessionClose(
                _ScopedContestRepository(session, [contest_id]), directory, trading
            ).execute(**close_round_gate())
        assert f"agent:{ghost_agent}.missing" in summary["gaps"]
        stored = await _snapshot_rows(contest_id)
        assert ghost_agent not in {row["agent_id"] for row in stored}, "无身份者不该有名次快照"
        assert seeded[0]["agent_id"] in {row["agent_id"] for row in stored}
        # 无身份账户的持仓代码不得被带进行情批次（P3-7）。
        assert not _batches_touching(market.calls, {ghost_code}), (
            f"身份缺失账户的代码 {ghost_code} 进了行情批次：{market.calls}"
        )
        assert trading.snapshot_calls == []
        mine = [call for call in trading.bulk_calls if ghost_account in call]
        assert mine == [], "身份缺失账户不该被取净值快照"
    finally:
        # 幽灵账户挂在 seeded[0] 的 principal 上，`_cleanup` 按 principal 反向删账户/持仓，
        # 报名行按 contest_id 删，不需要额外收尾。
        await _cleanup(tag, [contest_id] if contest_id else [])
