"""竞技领域（大赛）单测：赛制参数 / 报名 / 排行榜。

盯着三条不可退让的规则：
1. 赛制**参数化**：缺省值来自 contest-config，非法值直接拒；
2. 报名是**幂等的唯一约束**：每场每 agent 一条，状态不对（审批/邀请/已结束）不许进；
3. 排行榜**数字归工具**：收益率、爆仓、奖金都算好；账户或行情缺失写 gap，不当 0。
"""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.competition.application.contests import (
    AnnounceContest,
    ApproveEntry,
    CancelContest,
    CancelEntry,
    CreateContest,
    GetAnnouncementStatus,
    GetContest,
    GetLeaderboard,
    GetMyEntry,
    JoinContest,
    ListContests,
    RejectEntry,
    ScanContestBusts,
    SettleContest,
    TransitionContest,
    UpdateContest,
    WithdrawContest,
)
from app.competition.domain.contest_prompt import CONTEST_PROMPT_VERSION
from app.competition.domain.models import (
    CONTEST_ANNOUNCED_EVENT,
    DEFAULT_PARAMS,
    DURATION_DAYS,
    AgentRecord,
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
)
from app.competition.domain.ports import (
    AccountSnapshot,
    AgentBrief,
    ContestAccountRelease,
    ContestAnnouncement,
    PoolFeeRefund,
    PositionSnapshot,
)
from app.competition.domain.subscription import CONTEST_SUBSCRIPTION_EVENTS
from app.competition.domain.visibility import contest_visibility
from app.marketdata.domain.trading_days import (
    is_trading_day as offline_is_trading_day,
)
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import BadRequest, Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ, now_cn
from tests.calendar_fixtures import FakeCalendarPort, UnavailableCalendarPort


def _today_cn() -> date:
    """赛程相位按 `now_cn()`（东八区）判，测试的日期基准必须同源。

    用 `date.today()` 会在 CI（UTC）里差一天：16:00–24:00 UTC 之间 UTC 还是前一天，
    东八区已经过了零点，「明天开赛」的用例就变成「今天开赛」，相位算成 RUNNING。
    """
    return now_cn().date()


def _prev_non_trading_day(day: date) -> date:
    """`day` 之前最近的休市日（周末/节假日，离线休市表可判定）。"""
    cursor = day - timedelta(days=1)
    while offline_is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


class FakeContestRepo:
    def __init__(self) -> None:
        self.contests: dict[int, Contest] = {}
        self.entries: dict[int, ContestEntry] = {}
        self._next = 1
        self.commits = 0
        self.emitted: list[NewEvent] = []
        self._emitted_keys: set[str] = set()
        self.subscriptions: list[tuple[int, str]] = []
        self.records: list[AgentRecord] = []
        self.rank_snapshots: list[ContestRankRecord] = []
        self.audits: list[AuditRecord] = []

    async def create_contest(self, contest: Contest) -> Contest:
        contest.id = self._next
        self._next += 1
        self.contests[contest.id] = contest
        return contest

    async def get_contest(self, contest_id: int) -> Contest | None:
        return self.contests.get(contest_id)

    async def get_contest_refreshed(self, contest_id: int) -> Contest | None:
        # Fake 的内存 dict 就是「库」：重读等价于读，无需绕过身份映射。
        return self.contests.get(contest_id)

    async def get_contest_for_update(self, contest_id: int) -> Contest | None:
        # 单进程 Fake 没有真行锁；测试串行调用，语义等价于「读当前已提交值」。
        return self.contests.get(contest_id)

    async def save_rank_snapshots(self, records: list[ContestRankRecord]) -> None:
        existing = {(r.contest_id, r.agent_id, r.trade_date) for r in self.rank_snapshots}
        self.rank_snapshots.extend(
            record
            for record in records
            if (record.contest_id, record.agent_id, record.trade_date) not in existing
        )

    async def get_latest_rank_snapshots(
        self, contest_id: int, agent_ids: list[int]
    ) -> dict[int, ContestRankRecord]:
        latest: dict[int, ContestRankRecord] = {}
        for record in self.rank_snapshots:
            if record.contest_id != contest_id or record.agent_id not in agent_ids:
                continue
            current = latest.get(record.agent_id)
            if current is None or record.trade_date >= current.trade_date:
                latest[record.agent_id] = record
        return latest

    async def get_settlement_snapshots(
        self, contest_id: int, end_date: date
    ) -> dict[int, ContestRankRecord]:
        # 与 SQL 实现同口径：每个 agent 取 trade_date <= end_date 的最后一条。
        latest: dict[int, ContestRankRecord] = {}
        for record in self.rank_snapshots:
            if record.contest_id != contest_id or record.trade_date > end_date:
                continue
            current = latest.get(record.agent_id)
            if current is None or record.trade_date >= current.trade_date:
                latest[record.agent_id] = record
        return latest

    async def list_contests(
        self, status: ContestStatus | str | None = None, limit: int = 50
    ) -> list[Contest]:
        rows = list(self.contests.values())
        if status is not None:
            raw = status.value if isinstance(status, ContestStatus) else str(status)
            rows = [row for row in rows if row.status.value == raw]
        # 与 SQL 实现同口径（审计 P2-08）：id 倒序 + limit。Fake 若按插入顺序截断，
        # 「长期赛事被最新赛事挤出窗口」这类缺陷在 Fake 用例里就暴露不出来。
        rows = sorted(rows, key=lambda row: -(row.id or 0))
        return rows[:limit]

    async def list_unsettled_contests(self) -> list[Contest]:
        """与 SQL 实现同口径：未结算且生命周期内，id 升序、无窗口截断。"""
        live = {ContestStatus.APPLYING, ContestStatus.RUNNING, ContestStatus.SETTLING}
        rows = [row for row in self.contests.values() if row.settled_at is None and row.status in live]
        return sorted(rows, key=lambda row: row.id or 0)

    async def save_contest(self, contest: Contest) -> None:
        if contest.id is not None:
            self.contests[contest.id] = contest

    async def create_entry(self, entry: ContestEntry) -> ContestEntry:
        entry.id = self._next
        self._next += 1
        self.entries[entry.id] = entry
        return entry

    async def get_entry(self, contest_id: int, agent_id: int) -> ContestEntry | None:
        for entry in self.entries.values():
            if entry.contest_id == contest_id and entry.agent_id == agent_id:
                return entry
        return None

    async def get_entry_by_id(self, entry_id: int) -> ContestEntry | None:
        return self.entries.get(entry_id)

    async def list_entries(self, contest_id: int) -> list[ContestEntry]:
        return [e for e in self.entries.values() if e.contest_id == contest_id]

    async def count_entries(self, contest_id: int) -> int:
        return len(await self.list_entries(contest_id))

    async def list_announcements(self, contest_id: int) -> list[ContestAnnouncement]:
        # 真实现读事件表；Fake 从已发事件里挑同一口径（type + subject），人人一条。
        return [
            ContestAnnouncement(
                agent_id=int(event.payload["agent_id"]),
                prompt_version=event.payload.get("prompt_version"),
                announced_at=event.as_of,
            )
            for event in self.emitted
            if event.type == CONTEST_ANNOUNCED_EVENT
            and event.subject_id == str(contest_id)
            and event.payload.get("agent_id") is not None
        ]

    async def save_entry(self, entry: ContestEntry) -> None:
        if entry.id is not None:
            self.entries[entry.id] = entry

    async def save_entry_status_if(
        self,
        entry_id: int | None,
        *,
        expected: EntryStatus,
        status: EntryStatus,
        eliminated_at: datetime | None = None,
        reason: str | None = None,
    ) -> int:
        """条件写（评审 F2）：Fake 没有真行锁，按当前内存状态判 `expected`。"""
        stored = self.entries.get(entry_id) if entry_id is not None else None
        if stored is None or stored.status is not expected:
            return 0
        stored.status = status
        stored.eliminated_at = eliminated_at
        stored.reason = reason
        return 1

    async def is_contest_settled(self, contest_id: int) -> bool:
        row = self.contests.get(contest_id)
        return row is not None and row.settled_at is not None

    async def record_audit(self, record: AuditRecord) -> None:
        """审计登记（评审 F1）：真实现随业务事务落库，Fake 只收下来供断言。"""
        self.audits.append(record)

    async def save_agent_records(self, records: list[AgentRecord]) -> int:
        existing = {(r.contest_id, r.agent_id) for r in self.records}
        fresh = [r for r in records if (r.contest_id, r.agent_id) not in existing]
        self.records.extend(fresh)
        return len(fresh)

    async def emit(self, event: NewEvent) -> bool:
        # 真事件中枢按 dedupe_key 幂等；Fake 也照做，否则「重复触发不重复发」测不出来。
        if event.dedupe_key and event.dedupe_key in self._emitted_keys:
            return False
        if event.dedupe_key:
            self._emitted_keys.add(event.dedupe_key)
        self.emitted.append(event)
        return True

    async def ensure_wake_subscription(self, agent_id: int, event_type: str) -> None:
        self.subscriptions.append((agent_id, event_type))

    async def commit(self) -> None:
        self.commits += 1

    @asynccontextmanager
    async def savepoint(self):
        """单场隔离（评审 P2-2）：异常时把赛事状态 / 事件 / 战绩恢复到进入点。

        与 SQL 实现的 SAVEPOINT 语义对齐：只回滚块内的写，`commits` 计数不回退
        （真库的 commit 也不可撤销，测试断言看状态与事件表）。
        """
        contests = {key: copy.copy(row) for key, row in self.contests.items()}
        entries = {key: copy.copy(row) for key, row in self.entries.items()}
        emitted = list(self.emitted)
        emitted_keys = set(self._emitted_keys)
        records = list(self.records)
        snapshots = list(self.rank_snapshots)
        try:
            yield
        except BaseException:
            self.contests = contests
            self.entries = entries
            self.emitted = emitted
            self._emitted_keys = emitted_keys
            self.records = records
            self.rank_snapshots = snapshots
            raise


class FakeDirectory:
    def __init__(self, agents: dict[int, AgentBrief] | None = None) -> None:
        self.agents = agents or {
            1: AgentBrief(
                agent_id=1, name="alpha", role="aggressive", principal_id=11, status="active"
            ),
            2: AgentBrief(agent_id=2, name="beta", role="steady", principal_id=12, status="active"),
            3: AgentBrief(
                agent_id=3, name="gamma", role="steady", principal_id=13, status="paused"
            ),
        }

    async def agent(self, agent_id: int) -> AgentBrief | None:
        return self.agents.get(agent_id)

    async def get_many(self, agent_ids: list[int]) -> dict[int, AgentBrief]:
        # 与真 adapter 同口径：只返回查得到的 agent，缺失的不在结果里（调用方按 None 处理）。
        return {aid: self.agents[aid] for aid in dict.fromkeys(agent_ids) if aid in self.agents}


class FakeTrading:
    def __init__(self, snapshots: dict[int, AccountSnapshot] | None = None) -> None:
        self.snapshots = snapshots or {}
        self.created: list[tuple[int, Decimal]] = []
        self.cash: dict[int, Decimal] = {}
        self.charged: list[tuple[int, Decimal, str]] = []
        self.credited: list[tuple[int, Decimal, str]] = []
        self.moved: list[dict] = []
        self.archived: list[int] = []
        self._seen: set[str] = set()
        self._account_by_principal: dict[int, int] = {}
        # 用户本金池：默认 100 万，按用户 principal 记
        self.pools: dict[int, Decimal] = {}
        self.allocated: list[tuple[int, int, Decimal]] = []
        #: 业务键 → 已注资金额（重试验资的差额口径，评审 P2-D）
        self.allocated_by_key: dict[str, Decimal] = {}
        # item 371：报名费从本金池扣 / 退回池（不经过比赛账户）
        self.pool_fees: list[tuple[int, Decimal, str]] = []
        self.pool_refunds: list[tuple[int, Decimal, str]] = []
        #: 业务键 → 报名费净额（正 = 已扣未退），item 87 P1-06 的净额幂等
        self.pool_fee_net: dict[str, Decimal] = {}
        # item 275 S3：报名建户时传入的赛制规则快照
        self.rules_specs: list[dict | None] = []
        self.names: list[str] = []
        # item 375：榜单把注入的 now 传给快照（今日成交笔数按同一时点算）
        self.snapshot_calls: list[tuple[int, Any]] = []
        self.snapshot_bulk_calls: list[list[int]] = []

    async def user_principal(self, agent_id: int) -> int | None:
        return 10 + agent_id

    async def ensure_pool_funds(
        self,
        principal_id: int,
        required,
        *,
        breakdown: str = "",
        initial_capital=None,
        entry_fee=None,
        contest_id=None,
        agent_id=None,
    ) -> None:
        available = self.pools.setdefault(principal_id, Decimal("1000000.00"))
        # 与真 adapter 同口径的重试验资（评审 P2-D）：已注资本金、已净扣报名费
        # 不重复要求用户出资——重试命中幂等键时本来就不会再动钱。
        needed = required
        if contest_id is not None and agent_id is not None and initial_capital is not None:
            funded = min(
                self.allocated_by_key.get(
                    f"contest:{contest_id}:capital:{agent_id}", Decimal("0.00")
                ),
                initial_capital,
            )
            fee_paid = min(
                max(
                    self.pool_fee_net.get(
                        f"contest:{contest_id}:entry:{agent_id}", Decimal("0.00")
                    ),
                    Decimal("0.00"),
                ),
                entry_fee or Decimal("0.00"),
            )
            needed = max(Decimal("0.00"), initial_capital - funded) + max(
                Decimal("0.00"), (entry_fee or Decimal("0.00")) - fee_paid
            )
        if available < needed:
            parts = breakdown or "初始资金 + 报名费"
            raise Conflict(
                f"本金池可用 {available}，不足以覆盖报名所需 {needed}（{parts}）",
                code="contest.insufficient_funds",
            )

    async def allocate_capital(
        self,
        principal_id: int,
        account_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        initial_funding: bool = False,
    ) -> None:
        # item 374：比赛账户只有首次注资（initial_funding=True）能进来；这个假实现
        # 不做闸门判定（真闸门在 AllocateCapital，见 test_capital_pool.py）。
        if dedupe_key and dedupe_key in self._seen:
            return
        available = self.pools.setdefault(principal_id, Decimal("1000000.00"))
        if available < amount:
            raise Conflict("本金池不足", code="contest.insufficient_funds")
        self.pools[principal_id] = available - amount
        self.cash[account_id] = self.cash.get(account_id, Decimal("0.00")) + amount
        self.allocated.append((principal_id, account_id, amount))
        if dedupe_key:
            self._seen.add(dedupe_key)
            # 重试验资用：业务键 → 已注资金额（评审 P2-D）
            self.allocated_by_key[dedupe_key] = (
                self.allocated_by_key.get(dedupe_key, Decimal("0.00")) + amount
            )

    async def charge_pool_fee(
        self,
        principal_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        if amount <= 0:
            return True
        # 与真 adapter 同口径：按业务键算净额（FEE 正 / REFUND 负），退款后重试要重新扣。
        net = self.pool_fee_net.get(dedupe_key, Decimal("0.00")) if dedupe_key else Decimal(0)
        if dedupe_key and net >= amount:
            return True
        move = amount - max(net, Decimal(0))
        available = self.pools.setdefault(principal_id, Decimal("1000000.00"))
        if available < move:
            return False
        self.pools[principal_id] = available - move
        self.pool_fees.append((principal_id, amount, note))
        self.moved.append({"kind": "charge_pool_fee", "dedupe_key": dedupe_key, "type": "fee"})
        if dedupe_key:
            self.pool_fee_net[dedupe_key] = net + move
        return True

    async def refund_pool_fee(
        self,
        principal_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> PoolFeeRefund:
        # 与真 adapter 同口径的三态（评审 F-A10）：净额已零=NOOP，动了钱=MOVED。
        if amount <= 0:
            return PoolFeeRefund.NOOP
        net = self.pool_fee_net.get(dedupe_key, Decimal("0.00")) if dedupe_key else Decimal(0)
        if dedupe_key and net <= 0:
            return PoolFeeRefund.NOOP
        move = net if dedupe_key else amount
        available = self.pools.setdefault(principal_id, Decimal("1000000.00"))
        self.pools[principal_id] = available + move
        self.pool_refunds.append((principal_id, amount, note))
        self.moved.append({"kind": "refund_pool_fee", "dedupe_key": dedupe_key, "type": "refund"})
        if dedupe_key:
            self.pool_fee_net[dedupe_key] = Decimal("0.00")
        return PoolFeeRefund.MOVED

    async def charge(
        self,
        account_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if dedupe_key and dedupe_key in self._seen:
            return True
        self.cash.setdefault(account_id, Decimal(100000000))
        if self.cash.get(account_id, Decimal(0)) < amount:
            return False
        self.cash[account_id] = self.cash.get(account_id, Decimal(0)) - amount
        self.charged.append((account_id, amount, note))
        self.moved.append({"kind": "charge", "dedupe_key": dedupe_key, "type": ledger_type})
        if dedupe_key:
            self._seen.add(dedupe_key)
        return True

    async def credit(
        self,
        account_id: int,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if dedupe_key and dedupe_key in self._seen:
            return True
        if account_id not in self.snapshots and account_id not in self.cash:
            self.cash.setdefault(account_id, Decimal(0))
        self.cash[account_id] = self.cash.get(account_id, Decimal(0)) + amount
        self.credited.append((account_id, amount, note))
        self.moved.append({"kind": "credit", "dedupe_key": dedupe_key, "type": ledger_type})
        if dedupe_key:
            self._seen.add(dedupe_key)
        return True

    async def ensure_account(
        self,
        principal_id: int,
        initial_capital: Decimal,
        *,
        agent_id: int | None = None,
        contest_id: int | None = None,
        rules_spec: dict | None = None,
        name: str = "",
        expect_initial_capital: Decimal | None = None,
    ) -> int:
        if principal_id in self._account_by_principal:
            return self._account_by_principal[principal_id]
        account_id = 100 + principal_id
        self.created.append((principal_id, initial_capital))
        self.rules_specs.append(rules_spec)
        self.names.append(name)
        self._account_by_principal[principal_id] = account_id
        self.snapshots.setdefault(
            account_id,
            AccountSnapshot(
                account_id=account_id,
                initial_capital=initial_capital,
                cash=initial_capital,
                market_value=Decimal("0.00"),
                equity=initial_capital,
                positions=0,
                trades=0,
            ),
        )
        return account_id

    async def ensure_personal_account(self, principal_id: int) -> int:
        return self._account_by_principal.setdefault(principal_id, 100 + principal_id)

    async def release_contest_account(
        self,
        account_id: int,
        *,
        note: str = "",
        dedupe_prefix: str | None = None,
    ) -> ContestAccountRelease | None:
        # 假实现只记「哪个账户被收口」并假设账户里全是现金（无持仓可折算）；
        # 现金按 principal 回流本金池，口径与 ArchiveAccount 一致。
        # 与真 adapter 一样幂等：已归档账户再收口是空操作（refunded=0），
        # 重复结算不得重复回流、也不得重复记归档。
        if account_id in self.archived:
            return ContestAccountRelease(
                refunded=Decimal("0.00"), converted=Decimal("0.00"), cancelled_orders=0
            )
        self.archived.append(account_id)
        refunded = self.cash.pop(account_id, Decimal("0.00"))
        principal_id = account_id - 100  # ensure_account 的编号约定
        if principal_id in self.pools:
            self.pools[principal_id] = (self.pools[principal_id] + refunded).quantize(
                Decimal("0.01")
            )
        return ContestAccountRelease(
            refunded=refunded, converted=Decimal("0.00"), cancelled_orders=0
        )

    async def snapshot(self, account_id: int, *, now=None) -> AccountSnapshot | None:
        self.snapshot_calls.append((account_id, now))
        return self.snapshots.get(account_id)

    async def account_archived(self, account_id: int) -> bool:
        # 与真 adapter 同口径：只看账户是否被收口归档（release 记录），不看快照标记——
        # 快照写着 archived、账户其实没归档的形态不算（PR #312 评审 P3-7）。
        return account_id in self.archived

    async def snapshots_bulk(
        self, account_ids: list[int], *, now=None
    ) -> dict[int, AccountSnapshot | None]:
        # 批量净值（审计 P2-10）：委托到单账户 snapshot，既复用同一份快照数据、也让
        # snapshot_calls 记账不变（老用例断言注入的 now 一路传到快照）。
        self.snapshot_bulk_calls.append(list(dict.fromkeys(account_ids)))
        return {aid: await self.snapshot(aid, now=now) for aid in dict.fromkeys(account_ids)}

    async def accounts_archived(self, account_ids: list[int]) -> dict[int, bool]:
        return {aid: (aid in self.archived) for aid in dict.fromkeys(account_ids)}

    async def entry_fee_totals(self, contest_id: int) -> tuple[Decimal, Decimal]:
        # 报名费流水合计：本片用例都是单场，直接汇总假实现的扣费/退款记录。
        charged = sum((amount for _pid, amount, _note in self.pool_fees), Decimal(0))
        refunded = sum((amount for _pid, amount, _note in self.pool_refunds), Decimal(0))
        return charged, refunded

async def _make_contest(repo: FakeContestRepo, **kwargs: Any) -> dict:
    body: dict[str, Any] = {
        "name": "秋季赛",
        "start_date": _today_cn(),
        "duration": Duration.SPRINT_30,
        "initial_capital": Decimal("100000.00"),
    }
    body.update(kwargs)
    return await CreateContest(repo).execute(**body)


def _seed_frozen_rank(
    repo: FakeContestRepo,
    contest_id: int,
    agent_id: int,
    *,
    trade_date: date,
    return_pct: str,
    rank: int = 1,
    equity: str = "100000.00",
) -> None:
    """写一条赛末冻结快照（`leaderboard_snapshot`）：结算与冻结榜单只认它。"""
    repo.rank_snapshots.append(
        ContestRankRecord(
            contest_id=contest_id,
            agent_id=agent_id,
            trade_date=trade_date,
            rank=rank,
            return_pct=Decimal(return_pct),
            equity=Decimal(equity),
        )
    )


def _settle_calendar(repo: FakeContestRepo) -> FakeCalendarPort:
    """结算末日校验的假日历：把本场已造的冻结快照日都视为交易日。

    既有结算用例都让快照落在 `end_date` 当天，`expected == final_date` 即通过；
    需要断言「末日缺失」/「end_date 非交易日」的用例显式传自己的日历。
    """
    return FakeCalendarPort(record.trade_date for record in repo.rank_snapshots)


# ---------------------------------------------------------------- 赛制参数


async def test_create_contest_derives_end_date_and_merges_params() -> None:
    repo = FakeContestRepo()
    payload = await _make_contest(repo, params={"max_position_pct": 0.35})

    assert payload["end_date"] == (_today_cn() + timedelta(days=30)).isoformat()
    assert payload["status"] == ContestStatus.RUNNING.value
    assert payload["params"]["max_position_pct"] == 0.35
    assert payload["params"]["bust_threshold"] == DEFAULT_PARAMS["bust_threshold"]
    assert repo.commits == 1


async def test_create_week_contest_spans_seven_days() -> None:
    """item 367：7 天周赛是合法赛期，end_date 由 duration 推导。"""
    repo = FakeContestRepo()
    payload = await _make_contest(repo, duration=Duration.WEEK_7)

    assert payload["duration"] == "week_7"
    assert payload["end_date"] == (_today_cn() + timedelta(days=7)).isoformat()
    assert DURATION_DAYS[Duration.WEEK_7] == 7


async def test_create_contest_rejects_bad_prize_split() -> None:
    repo = FakeContestRepo()
    with pytest.raises(InvalidArgument, match="奖金分配比例"):
        await _make_contest(repo, prize_split=[0.7, 0.6])


async def test_contest_phase_and_prize_for() -> None:
    today = date(2026, 11, 20)
    contest = Contest(
        id=1,
        name="赛",
        start_date=date(2026, 12, 1),
        end_date=date(2027, 1, 1),
        prize_pool=Decimal("100000.00"),
    )
    assert contest.phase(today) is ContestStatus.APPLYING
    assert contest.phase(date(2026, 12, 5)) is ContestStatus.RUNNING
    assert contest.phase(date(2027, 2, 1)) is ContestStatus.SETTLING
    assert contest.prize_for(1, Decimal("100000.00")) == Decimal("50000.00")
    assert contest.prize_for(3, Decimal("100000.00")) == Decimal("20000.00")
    assert contest.prize_for(4, Decimal("100000.00")) == Decimal("0.00")


async def test_list_and_get_contest() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=created["id"], agent_id=1
    )

    items = await ListContests(repo).execute()
    assert items[0]["entries"] == 1
    detail = await GetContest(repo).execute(created["id"])
    assert detail["name"] == "秋季赛"

    with pytest.raises(InvalidArgument, match="limit"):
        await ListContests(repo).execute(limit=0)
    with pytest.raises(NotFound):
        await GetContest(repo).execute(999)


# ---------------------------------------------------------------- 报名


async def test_join_opens_account_and_bumps_prize_pool() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)

    entry = await join.execute(contest_id=created["id"], agent_id=1)
    assert entry["agent_id"] == 1
    assert entry["account_id"] == 111
    assert trading.created == [(11, Decimal("0.00"))]
    # 初始资金从用户本金池分配进来
    assert trading.allocated == [(11, 111, Decimal("100000.00"))]
    # item 371：报名费从**本金池**扣，比赛账户起手现金仍是完整的初始资金
    assert trading.pool_fees == [(11, Decimal("2000.00"), f"contest:{created['id']}:entry")]
    assert trading.charged == []
    assert trading.cash[111] == Decimal("100000.00")
    assert trading.pools[11] == (Decimal("1000000.00") - Decimal("100000.00") - Decimal("2000.00"))
    assert repo.contests[created["id"]].prize_pool == Decimal("2000.00")

    with pytest.raises(Conflict, match="已报名"):
        await join.execute(contest_id=created["id"], agent_id=1)


async def test_join_rejects_when_eligibility_or_status_blocks() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    approval = await _make_contest(repo, eligibility=Eligibility.APPROVAL)
    invite = await _make_contest(repo, eligibility=Eligibility.INVITE)
    opened = await _make_contest(repo)
    join = JoinContest(repo, FakeDirectory(), trading)

    pending = await join.execute(contest_id=approval["id"], agent_id=1)
    assert pending["status"] == EntryStatus.PENDING_APPROVAL.value
    assert trading.charged == []
    assert trading.pool_fees == []  # 审批制不扣费
    with pytest.raises(Forbidden, match="邀请制"):
        await join.execute(contest_id=invite["id"], agent_id=1)
    with pytest.raises(Forbidden, match="paused"):
        await join.execute(contest_id=opened["id"], agent_id=3)
    with pytest.raises(NotFound, match="agent"):
        await join.execute(contest_id=opened["id"], agent_id=99)


async def test_join_rejects_finished_contest() -> None:
    repo = FakeContestRepo()
    finished = await _make_contest(
        repo,
        start_date=_today_cn() - timedelta(days=10),
        end_date=_today_cn() - timedelta(days=1),
    )
    with pytest.raises(Conflict, match="已结束"):
        await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
            contest_id=finished["id"], agent_id=1
        )


async def test_join_writes_contest_params_as_account_rules() -> None:
    """item 275 S3：报名建户时把赛制四档 / 板块 / 禁买落成账户规则快照。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo,
        params={
            "max_position_pct": 0.30,
            "allow_boards": ["main", "gem"],
            "forbidden": ["ST"],
        },
    )

    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=created["id"], agent_id=1)

    spec = trading.rules_specs[-1]
    assert spec is not None
    # 账户规则统一用 `AccountRules.to_payload()` 的序列化（mandate 是字符串小数）
    assert spec["mandate"]["max_position_pct"] == "0.3"
    assert spec["allowed_boards"] == ["main", "gem"]
    assert spec["forbidden"] == ["ST"]
    # 赛制暂未定义打法白名单 → 空数组（不限）
    assert spec["allowed_playbooks"] == []


async def test_join_defaults_board_from_contest_params() -> None:
    """赛制默认 `allow_boards="all"`：账户规则快照也是全板块，不是只主板。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)

    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=created["id"], agent_id=1)

    assert trading.rules_specs[-1]["allowed_boards"] == ["main", "gem", "star", "bse"]


async def test_update_contest_locks_rules_after_entries_exist() -> None:
    """已有报名 = 账户规则已快照：再改四档 / 板块会让同赛 agent 规则分叉，必须拒绝。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=created["id"], agent_id=1)

    update = UpdateContest(repo)
    with pytest.raises(Conflict, match="四档或板块"):
        await update.execute(contest_id=created["id"], params={"max_position_pct": 0.50})
    with pytest.raises(Conflict, match="四档或板块"):
        await update.execute(contest_id=created["id"], params={"allow_boards": ["main"]})
    # 新结构整块同样锁定（item 360：account_rules 是四档 / 板块的唯一写入口）
    with pytest.raises(Conflict, match="四档或板块"):
        await update.execute(
            contest_id=created["id"],
            params={"account_rules": {"allowed_boards": ["main"]}},
        )

    # 与账户规则无关的赛制参数仍可调（如爆仓线）
    changed = await update.execute(contest_id=created["id"], params={"bust_threshold": -0.50})
    assert changed["params"]["bust_threshold"] == -0.50


# ---------------------------------------------------------------- 排行榜


async def test_leaderboard_ranks_by_return_and_flags_bust() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, prize_pool=Decimal("90000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)
    for agent_id in (1, 2):
        await join.execute(contest_id=created["id"], agent_id=agent_id)

    trading.snapshots[111] = AccountSnapshot(
        account_id=111,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("20000.00"),
        market_value=Decimal("100000.00"),
        equity=Decimal("120000.00"),
        positions=2,
        trades=3,
    )
    trading.snapshots[112] = AccountSnapshot(
        account_id=112,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("5000.00"),
        market_value=Decimal("4000.00"),
        equity=Decimal("9000.00"),
        positions=1,
        trades=1,
        gaps=("600000:quote.missing",),
    )

    # 显式钉一个收盘后时刻：盘中代码级 gap 会被 item 375 闸门折叠成无代码标记，
    # 用默认 now 会让本用例随运行时钟漂移（P2-2 增量复评后不复存在「永久可见」的默认）。
    closed = datetime(2026, 11, 30, 15, 30, tzinfo=CN_TZ)
    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(
        contest_id=created["id"], now=closed
    )
    fact = result.fact
    assert [row["agent_name"] for row in fact["items"]] == ["alpha", "beta"]
    assert fact["items"][0]["rank"] == 1
    assert fact["items"][0]["return_pct"] == "0.200000"
    assert fact["items"][0]["prize"] == "55000.00"  # 奖金池 90000 + 2×10000 报名费，第一 50%
    assert fact["items"][1]["bust"] is True
    assert fact["items"][1]["status"] == EntryStatus.ELIMINATED.value
    assert "600000:quote.missing" in fact["gaps"]
    assert result.ok is True


async def test_leaderboard_reports_missing_account_as_gap() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    await repo.create_entry(
        ContestEntry(id=None, contest_id=created["id"], agent_id=1, account_id=None)
    )

    result = await GetLeaderboard(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=created["id"]
    )
    row = result.fact["items"][0]
    assert row["equity"] is None
    # 没有净值就没有名次与奖金（审计 P1-03）：缺失不占名次，只留 gap。
    assert row["rank"] is None
    assert row["prize"] is None
    assert "agent:1.account.missing" in result.fact["gaps"]

    with pytest.raises(NotFound):
        await GetLeaderboard(repo, FakeDirectory(), FakeTrading()).execute(contest_id=999)


# ---------------------------------------------------------------- 可见性（item 375）
#
# 口径（docs/design/contest-lifecycle.md §1.7）：
# - 自己的持仓/成交：实时可见（账户解析只认本人，见 trading 领域）；
# - 别人的持仓：盘中只给数量，收盘后（或赛事已定格）才给明细——否则能照着别人买；
# - 排行榜：盘中照常按实时收益排名（收益是标量，不泄露买了什么）。
# 所有时刻都走注入的 now，测试不依赖跑测当天是不是交易日。


def _visibility_contest(
    *, status: ContestStatus = ContestStatus.APPLYING
) -> Contest:
    """固定赛程（2026-11-30 周一开赛、12-30 收），配固定 now 才有确定相位。"""
    return Contest(
        id=None,
        name="可见性赛",
        start_date=date(2026, 11, 30),
        end_date=date(2026, 12, 30),
        status=status,
    )


def test_visibility_hides_others_positions_intraday() -> None:
    """盘中（09:15–15:00）：别人的持仓只给数量，不给明细。"""
    visibility = contest_visibility(
        _visibility_contest(), datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)
    )

    assert visibility.others_positions_visible is False
    assert visibility.to_payload() == {
        "others_positions_visible": False,
        "reason": "market.intraday",
    }


def test_visibility_exposes_others_positions_after_close() -> None:
    """收盘后（15:00 之后）：当天持仓已定格，给明细不构成抄作业。"""
    visibility = contest_visibility(
        _visibility_contest(), datetime(2026, 11, 30, 15, 30, tzinfo=CN_TZ)
    )

    assert (visibility.others_positions_visible, visibility.reason) == (
        True,
        "market.closed",
    )


def test_visibility_exposes_others_positions_outside_trading_window() -> None:
    """非交易日 / 盘前：市场不能成交，没有抄作业窗口。"""
    weekend = contest_visibility(
        _visibility_contest(), datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ)
    )
    assert (weekend.others_positions_visible, weekend.reason) == (
        True,
        "market.non_trading_day",
    )

    pre_open = contest_visibility(
        _visibility_contest(), datetime(2026, 11, 30, 9, 0, tzinfo=CN_TZ)
    )
    assert (pre_open.others_positions_visible, pre_open.reason) == (
        True,
        "market.pre_market",
    )


@pytest.mark.parametrize(
    "status",
    [ContestStatus.FINISHED, ContestStatus.ARCHIVED, ContestStatus.CANCELLED],
)
def test_visibility_exposes_others_positions_when_contest_settled(
    status: ContestStatus,
) -> None:
    """赛事已结束/归档/取消：盘中也算定格，不受交易时段约束。"""
    visibility = contest_visibility(
        _visibility_contest(status=status),
        datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ),
    )

    assert (visibility.others_positions_visible, visibility.reason) == (
        True,
        f"contest.{status.value}",
    )


def _board_repo_with_position() -> tuple[FakeContestRepo, Contest, FakeTrading]:
    """一场比赛 + 一个带持仓的账户快照（不跑报名，避开真实时钟的相位判断）。"""
    repo = FakeContestRepo()
    contest = _visibility_contest()
    contest.id = 1
    repo.contests[contest.id] = contest
    repo.entries[1] = ContestEntry(
        id=1, contest_id=contest.id, agent_id=1, account_id=111
    )
    trading = FakeTrading()
    trading.snapshots[111] = AccountSnapshot(
        account_id=111,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("88000.00"),
        market_value=Decimal("12000.00"),
        equity=Decimal("100000.00"),
        positions=1,
        trades=1,
        positions_detail=(
            PositionSnapshot(
                code="600000",
                name="浦发银行",
                qty=1000,
                cost_price=Decimal("10.00"),
                last_price=Decimal("12.00"),
                market_value=Decimal("12000.00"),
            ),
        ),
    )
    return repo, contest, trading


async def test_leaderboard_hides_positions_detail_intraday() -> None:
    """盘中榜单：收益照常排名，持仓只给数量，明细为 None。"""
    repo, contest, trading = _board_repo_with_position()
    moment = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(
        contest_id=contest.id, now=moment
    )

    row = result.fact["items"][0]
    assert row["positions"] == 1
    assert row["positions_detail"] is None
    assert row["return_pct"] == "0.000000"
    assert result.fact["visibility"] == {
        "others_positions_visible": False,
        "reason": "market.intraday",
    }
    assert result.fact["updated_at"] == moment.isoformat()
    # 注入的 now 一路传到快照（今日成交笔数按同一时点算），不是各算各的
    assert trading.snapshot_calls[-1][1] is moment


async def test_leaderboard_exposes_positions_detail_after_close() -> None:
    """收盘后榜单：同一份数据补上持仓明细（代码/数量/成本/市值）。"""
    repo, contest, trading = _board_repo_with_position()

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(
        contest_id=contest.id, now=datetime(2026, 11, 30, 15, 30, tzinfo=CN_TZ)
    )

    assert result.fact["visibility"]["reason"] == "market.closed"
    assert result.fact["items"][0]["positions_detail"] == [
        {
            "code": "600000",
            "name": "浦发银行",
            "qty": 1000,
            "cost_price": "10.00",
            "last_price": "12.00",
            "market_value": "12000.00",
            # 该持仓有行情（快照未标降级），明细里的 stale 为 False（审计 P2-15）。
            "stale": False,
        }
    ]


async def test_contest_detail_carries_visibility_window() -> None:
    """详情与榜单同源：agent 开赛前就知道此刻别人的持仓可不可见。"""
    repo = FakeContestRepo()
    created = await _make_contest(
        repo, start_date=date(2026, 11, 30), duration=Duration.WEEK_7
    )

    detail = await GetContest(repo).execute(
        created["id"], now=datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)
    )

    assert detail["visibility"] == {
        "others_positions_visible": False,
        "reason": "market.intraday",
    }


async def test_join_charges_entry_fee_from_pool_and_rejects_when_short() -> None:
    """item 371：报名费从本金池扣，比赛账户起手现金 == initial_capital。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)

    await join.execute(contest_id=created["id"], agent_id=1)
    # 报名费走池子，不碰比赛账户
    assert trading.pool_fees == [(11, Decimal("2000.00"), f"contest:{created['id']}:entry")]
    assert trading.charged == []
    assert trading.cash[111] == Decimal("100000.00")

    broke = FakeTrading()
    # 池子钱不够覆盖「初始资金 + 报名费」→ 在开账户之前拒绝
    broke.pools[12] = Decimal("10.00")
    with pytest.raises(Conflict, match="报名费"):
        await JoinContest(repo, FakeDirectory(), broke).execute(
            contest_id=created["id"], agent_id=2
        )
    assert broke.created == []
    assert broke.pool_fees == []  # 验资失败不落任何池流水
    assert repo.contests[created["id"]].prize_pool == Decimal("2000.00")  # 失败不动奖金池


async def test_settle_pays_prizes_eliminates_bust_and_finishes() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    # 报名后再把赛期推成「已结束」：结算只允许发生在赛末。
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("1000.00")
    # agent 1 赚钱、agent 2 爆仓——结算只认赛末冻结快照（leaderboard_snapshot），
    # 不读实时行情（审计 P1-07：赛末之后的波动不能改排名与奖金）。
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=end, return_pct="-0.95", rank=2)

    result = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert result["status"] == "finished"
    assert [p["agent_id"] for p in result["paid"]] == [1]
    assert Decimal(result["paid"][0]["prize"]) == Decimal("500.00")  # 第一名 50%
    assert result["eliminated"][0]["agent_id"] == 2
    busted = next(e for e in repo.entries.values() if e.agent_id == 2)
    assert busted.status.value == "eliminated"
    assert repo.contests[cid].status.value == "finished"


async def test_settle_is_idempotent_and_emits_events_once() -> None:
    """重复 settle 不得二次发奖；淘汰/结束事件各发一次（dedupe_key 可审计）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    # 报名后再把赛期推成「已结束」：结算只允许发生在赛末。
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("1000.00")
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=end, return_pct="-0.95", rank=2)

    first = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)
    assert first["already_settled"] is False
    assert repo.contests[cid].settled_at is not None
    assert [p["agent_id"] for p in first["paid"]] == [1]
    assert len(trading.credited) == 1
    assert trading.moved == [
        {
            "kind": "credit",
            "dedupe_key": f"contest:{cid}:prize:1",
            "type": "contest_prize",
        }
    ]

    second = await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert second["already_settled"] is True
    assert second["paid"] == [] and second["eliminated"] == []
    assert len(trading.credited) == 1  # 没有第二次入账
    kinds = [event.type for event in repo.emitted]
    assert kinds.count("contest.finished") == 1
    assert kinds.count("contest.eliminated") == 1
    settle_events = [
        event for event in repo.emitted if event.type in {"contest.finished", "contest.eliminated"}
    ]
    assert {event.dedupe_key for event in settle_events} == {
        f"elim:{cid}:2",
        f"contest:{cid}:finished",
    }


async def test_settle_writes_agent_records_once() -> None:
    """结算同事务写单场战绩：盈利=胜、爆仓=1；重复结算不重复写。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=end, return_pct="-0.95", rank=2)

    await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert len(repo.records) == 2
    top, bust = sorted(repo.records, key=lambda r: r.rank)
    assert (top.agent_id, top.rank) == (1, 1)
    assert top.return_pct == Decimal("0.2000")
    assert (top.win_rate, top.bust_rate) == (Decimal("1.0000"), Decimal("0.0000"))
    assert (bust.agent_id, bust.rank) == (2, 2)
    assert bust.return_pct == Decimal("-0.9500")
    assert (bust.win_rate, bust.bust_rate) == (Decimal("0.0000"), Decimal("1.0000"))
    assert trading.archived == [111, 112]  # 赛末归档各自比赛账户

    await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)
    assert len(repo.records) == 2  # 短路，不重复写
    assert trading.archived == [111, 112]  # 归档也不重复


async def test_settle_skips_agent_without_snapshot() -> None:
    """无快照 = 没数据，不写战绩行；但 ACTIVE 缺末日快照必须先 409，豁免后才跳过。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    # 只有 agent 1 有赛末冻结快照；agent 2 的账户被归档/未建 → 没有快照。
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.1", rank=1)
    entry2 = await repo.get_entry(cid, 2)
    assert entry2 is not None
    entry2.account_id = None

    with pytest.raises(Conflict) as caught:
        await SettleContest(
            repo, FakeDirectory(), trading, _settle_calendar(repo)
        ).execute(contest_id=cid)
    assert caught.value.code == "settlement.active_snapshot_missing"
    assert caught.value.detail["entries"] == 1

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, _settle_calendar(repo)
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="agent2 快照漏采人工确认",
    )

    assert "settlement.active_snapshot_waived" in receipt["gaps"]
    assert [r.agent_id for r in repo.records] == [1]
    assert repo.records[0].rank == 1


class _LeakySnapshotRepo(FakeContestRepo):
    """模拟数据异常：结算读回一条晚于 `end_date` 的快照（SQL 侧已过滤，正常不可达）。"""

    async def get_settlement_snapshots(
        self, contest_id: int, end_date: date
    ) -> dict[int, ContestRankRecord]:
        latest: dict[int, ContestRankRecord] = {}
        for record in self.rank_snapshots:
            if record.contest_id != contest_id:
                continue
            current = latest.get(record.agent_id)
            if current is None or record.trade_date >= current.trade_date:
                latest[record.agent_id] = record
        return latest


async def test_settle_rejects_snapshot_after_expected_trade_day() -> None:
    """final_date 晚于交易日历给出的末日（非交易日快照/数据异常）→ 独立码拒绝。"""
    repo = _LeakySnapshotRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    _seed_frozen_rank(
        repo, cid, 1, trade_date=end + timedelta(days=1), return_pct="0.1", rank=1
    )

    with pytest.raises(Conflict) as caught:
        await SettleContest(
            repo, FakeDirectory(), trading, FakeCalendarPort([end])
        ).execute(contest_id=cid)

    assert caught.value.code == "settlement.calendar_behind_end_date"
    detail = caught.value.detail
    assert detail["expected_trade_date"] == end.isoformat()
    assert detail["final_date"] == (end + timedelta(days=1)).isoformat()
    # entries 统一为「在册合格报名中最新快照日 != expected 的人数」。
    assert detail["entries"] == 1
    assert repo.contests[cid].settled_at is None
    assert trading.credited == []


async def test_settle_entries_counts_every_eligible_off_expected_day() -> None:
    """3 报名（final / expected / 更早）→ calendar_behind 的 entries 必须是 2（G5）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    directory = FakeDirectory(
        {
            1: AgentBrief(
                agent_id=1, name="alpha", role="aggressive", principal_id=11, status="active"
            ),
            2: AgentBrief(
                agent_id=2, name="beta", role="steady", principal_id=12, status="active"
            ),
            3: AgentBrief(
                agent_id=3, name="gamma", role="steady", principal_id=13, status="active"
            ),
        }
    )
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    for agent_id in (1, 2, 3):
        await JoinContest(repo, directory, trading).execute(
            contest_id=cid, agent_id=agent_id
        )
    end = _prev_non_trading_day(_today_cn())
    expected = previous_trading_day(end)
    earlier = previous_trading_day(expected)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.3", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=expected, return_pct="0.2", rank=2)
    _seed_frozen_rank(repo, cid, 3, trade_date=earlier, return_pct="0.1", rank=3)

    with pytest.raises(Conflict) as caught:
        await SettleContest(
            repo, directory, trading, FakeCalendarPort([expected])
        ).execute(contest_id=cid)

    assert caught.value.code == "settlement.calendar_behind_end_date"
    assert caught.value.detail["entries"] == 2
    assert caught.value.detail["expected_trade_date"] == expected.isoformat()
    assert caught.value.detail["final_date"] == end.isoformat()
    assert repo.contests[cid].settled_at is None


class _EndDateChangingRepo(FakeContestRepo):
    """预读后、取锁时把 end_date 改掉：模拟 TOCTOU（G6）。"""

    def __init__(self) -> None:
        super().__init__()
        self._pre_read = False

    async def get_contest(self, contest_id: int):
        contest = await super().get_contest(contest_id)
        if contest is None:
            return None
        self._pre_read = True
        return copy.copy(contest)

    async def get_contest_for_update(self, contest_id: int):
        contest = await super().get_contest_for_update(contest_id)
        if contest is not None and self._pre_read:
            contest.end_date = contest.end_date - timedelta(days=1)
        return contest


async def test_settle_rejects_end_date_change_without_lock_calendar_io() -> None:
    """锁内只复核日期，不一致 → contest_changed；日历恰好只取一次（G6）。"""
    repo = _EndDateChangingRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    stale = end - timedelta(days=2)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.1", rank=1)
    calendar = FakeCalendarPort([stale, end])

    with pytest.raises(Conflict) as caught:
        await SettleContest(repo, FakeDirectory(), trading, calendar).execute(
            contest_id=cid
        )

    assert caught.value.code == "settlement.contest_changed"
    assert caught.value.detail["expected_end_date"] == end.isoformat()
    new_end = end - timedelta(days=1)
    assert caught.value.detail["current_end_date"] == new_end.isoformat()
    assert calendar.calls == 1
    assert repo.contests[cid].settled_at is None


async def test_settle_missing_final_day_logs_context(caplog) -> None:
    """硬拒时结构化告警带 contest/end/expected/final/entries（评审 F7）。"""
    import logging

    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    stale = end - timedelta(days=1)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.1", rank=1)

    with (
        caplog.at_level(logging.WARNING, logger="app.competition.application.contests"),
        pytest.raises(Conflict),
    ):
        await SettleContest(
            repo, FakeDirectory(), trading, FakeCalendarPort([stale, end])
        ).execute(contest_id=cid)

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "结算末日快照缺失" in text
    assert f"contest={cid}" in text
    assert f"expected={end}" in text
    assert f"final={stale}" in text
    assert "entries=1" in text


async def test_settle_waives_stale_final_day_with_reason() -> None:
    """管理员显式豁免：按旧日正常发奖/收口，回执/事件都带 reason（F8）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    stale = end - timedelta(days=1)
    repo.contests[cid].end_date = end
    repo.contests[cid].prize_pool = Decimal("1000.00")
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=stale, return_pct="0.1", rank=2)

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, FakeCalendarPort([stale, end])
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="运营确认末日快照缺失",
    )

    assert receipt["already_settled"] is False
    assert "settlement.final_day_waived" in receipt["gaps"]
    assert "settlement.final_day_snapshot_missing" not in receipt["gaps"]
    assert receipt["final_day_waived"] == "运营确认末日快照缺失"
    assert receipt["waiver_reason"] == "运营确认末日快照缺失"
    assert receipt["expected_trade_date"] == end.isoformat()
    assert receipt["final_date"] == stale.isoformat()
    assert receipt["entries"] == 2
    assert repo.contests[cid].settled_at is not None
    assert [item["agent_id"] for item in receipt["paid"]] == [1, 2]
    finished = next(e for e in repo.emitted if e.type == "contest.finished")
    assert finished.payload["final_day_waived"] == "运营确认末日快照缺失"
    assert finished.payload["reason"] == "运营确认末日快照缺失"
    assert finished.payload["expected_trade_date"] == end.isoformat()
    assert finished.payload["final_date"] == stale.isoformat()
    assert finished.payload["entries"] == 2


async def test_settle_calendar_unknown_waiver_records_expected_and_code() -> None:
    """日历故障豁免也要记「按哪一天发奖」：expected/final/entries + 机器判定码（N1/P3-4）。

    日历端口坏掉时 expected 由离线休市表独立算出，不依赖日历；否则审计只能看到
    end_date 与报名数，无法事后确认实际按停早的 final_date 发了奖。
    """
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    end = previous_trading_day(_today_cn())
    stale = previous_trading_day(end)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.2", rank=1)
    _seed_frozen_rank(repo, cid, 2, trade_date=stale, return_pct="0.1", rank=2)

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, UnavailableCalendarPort()
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="日历源故障人工确认",
    )

    assert receipt["calendar_unknown_waived"] is True
    assert receipt["expected_trade_date"] == end.isoformat()
    assert receipt["final_date"] == stale.isoformat()
    assert receipt["calendar_code"] == "settlement.calendar_unavailable"
    assert receipt["entries"] == 2
    assert "expected_unavailable_reason" not in receipt
    finished = next(e for e in repo.emitted if e.type == "contest.finished")
    assert finished.payload["expected_trade_date"] == end.isoformat()
    assert finished.payload["final_date"] == stale.isoformat()
    assert finished.payload["calendar_code"] == "settlement.calendar_unavailable"


async def test_settle_calendar_unknown_waiver_marks_uncomputable_expected(
    monkeypatch,
) -> None:
    """连离线表都算不出 expected 时显式 null + 原因，而不是字段漏写（N1）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    stale = previous_trading_day(end)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.1", rank=1)

    def _broken(self, end_date):
        raise ValueError("休市表越界")

    monkeypatch.setattr(SettleContest, "_expected_final_date", _broken)

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, UnavailableCalendarPort()
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="离线表异常人工确认",
    )

    assert receipt["calendar_unknown_waived"] is True
    assert receipt["expected_trade_date"] is None
    assert receipt["expected_unavailable_reason"] == "offline_calendar_out_of_range"
    assert receipt["final_date"] == stale.isoformat()
    finished = next(e for e in repo.emitted if e.type == "contest.finished")
    assert finished.payload["expected_trade_date"] is None
    assert finished.payload["expected_unavailable_reason"] == "offline_calendar_out_of_range"


async def test_settle_waiver_without_any_snapshot_records_expected() -> None:
    """「无任何合格快照」豁免同样记 expected；final_date 结构性不存在故不写（P3-1）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, FakeCalendarPort([end])
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="运营确认快照全缺",
    )

    assert "settlement.final_day_waived" in receipt["gaps"]
    assert receipt["expected_trade_date"] == end.isoformat()
    assert "final_date" not in receipt
    assert receipt["entries"] == 1
    assert receipt["final_day_waived"] == "运营确认快照全缺"


async def test_settle_waiver_requires_reason() -> None:
    """缺 reason / 不足 4 字符 → 400，且不写任何结算事实（F8/G4）。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    with pytest.raises(BadRequest) as caught:
        await SettleContest(
            repo, FakeDirectory(), FakeTrading(), FakeCalendarPort()
        ).execute(contest_id=cid, accept_final_day_anomaly=True, reason="  短 ")
    assert caught.value.code == "settlement.waiver_reason_required"
    assert caught.value.http_status == 400
    assert repo.contests[cid].settled_at is None


async def test_settle_waiver_reason_rejects_invisible_or_too_long() -> None:
    """零宽/格式字符凑数、超长 reason 一律 400；不写任何结算事实（G4）。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    for bad in ("\u200b" * 4, "‌‍⁠﻿", "a" * 10000):
        with pytest.raises(BadRequest) as caught:
            await SettleContest(
                repo, FakeDirectory(), FakeTrading(), FakeCalendarPort()
            ).execute(
                contest_id=cid, accept_final_day_anomaly=True, reason=bad
            )
        assert caught.value.code == "settlement.waiver_reason_required"
    assert repo.contests[cid].settled_at is None


async def test_settle_waiver_reason_rejects_symbols_only() -> None:
    """纯符号 reason 可见但无信息量，一律 400（P3-2）。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    for bad in ("!!!!", "…………", "----"):
        with pytest.raises(BadRequest) as caught:
            await SettleContest(
                repo, FakeDirectory(), FakeTrading(), FakeCalendarPort()
            ).execute(
                contest_id=cid, accept_final_day_anomaly=True, reason=bad
            )
        assert caught.value.code == "settlement.waiver_reason_required"
    assert repo.contests[cid].settled_at is None


async def test_settle_waiver_reason_is_sanitized() -> None:
    """`"  abcd  "` 通过并只存清洗后的 `"abcd"`（G4）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    stale = previous_trading_day(end)
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=stale, return_pct="0.1", rank=1)

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, FakeCalendarPort([stale, end])
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="  abcd  ",
    )

    assert receipt["final_day_waived"] == "abcd"
    assert receipt["waiver_reason"] == "abcd"
    assert receipt["expected_trade_date"] == end.isoformat()
    assert receipt["final_date"] == stale.isoformat()
    assert receipt["entries"] == 1


async def test_settle_waiver_not_applied_when_final_day_present() -> None:
    """`final_date >= expected`：传了豁免参数也不产生 waiver gap（F8）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    end = previous_trading_day(_today_cn())
    repo.contests[cid].end_date = end
    _seed_frozen_rank(repo, cid, 1, trade_date=end, return_pct="0.1", rank=1)

    receipt = await SettleContest(
        repo, FakeDirectory(), trading, FakeCalendarPort([end])
    ).execute(
        contest_id=cid,
        accept_final_day_anomaly=True,
        reason="这是一段合法理由",
    )

    assert "settlement.final_day_waived" not in receipt["gaps"]
    assert "final_day_waived" not in receipt
    assert repo.contests[cid].settled_at is not None


async def test_update_contest_locks_end_date_after_settling() -> None:
    """SETTLING 起禁止改 end_date（F6）；其他字段不受影响。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - timedelta(days=10)
    repo.contests[cid].end_date = end
    repo.contests[cid].status = ContestStatus.SETTLING

    with pytest.raises(InvalidArgument) as caught:
        await UpdateContest(repo).execute(
            contest_id=cid, end_date=end + timedelta(days=1)
        )
    assert caught.value.code == "contest.end_date_locked"
    assert caught.value.detail["phase"] == "settling"
    assert caught.value.detail["end_date"] == end.isoformat()
    assert caught.value.detail["requested_end_date"] == (
        end + timedelta(days=1)
    ).isoformat()

    renamed = await UpdateContest(repo).execute(contest_id=cid, name="改个名")
    assert renamed["name"] == "改个名"
    assert renamed["end_date"] == end.isoformat()


async def test_update_contest_locks_end_date_when_cancelled() -> None:
    """CANCELLED 也是终态：改 end_date → 422（F-A12）；名称等其余字段照常可改。

    已取消赛事的榜单按 `trade_date <= end_date` 读冻结快照，终态后改 end_date
    等于改写「定格榜单能看到哪些快照」，与 F6 锁 SETTLING/FINISHED/ARCHIVED 同源。
    """
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    end = previous_trading_day(_today_cn())
    repo.contests[cid].start_date = end - timedelta(days=10)
    repo.contests[cid].end_date = end
    repo.contests[cid].status = ContestStatus.CANCELLED

    with pytest.raises(InvalidArgument) as caught:
        await UpdateContest(repo).execute(
            contest_id=cid, end_date=end + timedelta(days=1)
        )
    assert caught.value.code == "contest.end_date_locked"
    assert caught.value.detail["phase"] == "cancelled"

    renamed = await UpdateContest(repo).execute(contest_id=cid, name="取消后改名")
    assert renamed["name"] == "取消后改名"
    assert renamed["end_date"] == end.isoformat()


async def test_update_contest_can_still_change_end_date_while_running() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    new_end = _today_cn() + timedelta(days=40)

    updated = await UpdateContest(repo).execute(contest_id=cid, end_date=new_end)

    assert updated["end_date"] == new_end.isoformat()


async def test_scan_marks_bust_and_emits_once() -> None:
    """巡检只标出局 + 发事件：重复扫不会重复淘汰/重复发事件。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    trading.snapshots[111] = AccountSnapshot(
        account_id=111,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("110000.00"),
        market_value=Decimal(0),
        equity=Decimal("110000.00"),
        positions=0,
        trades=1,
    )
    trading.snapshots[112] = AccountSnapshot(
        account_id=112,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("5000.00"),
        market_value=Decimal(0),
        equity=Decimal("5000.00"),
        positions=0,
        trades=1,
    )

    repo.emitted.clear()  # 报名事件不参与本断言
    out = await ScanContestBusts(repo, FakeDirectory(), trading).execute()

    assert out["scanned_contests"] == 1
    # 回执带估值降级字段（审计 P2-15）：本例持仓有行情，故 stale=False，但键必须在，
    # 让「爆仓依据的净值是否含停牌价」在结果里可核对。
    assert out["eliminated"] == [
        {
            "contest_id": cid,
            "agent_id": 2,
            "return_pct": "-0.950000",
            "stale": False,
            "stale_codes": [],
        }
    ]
    entry2 = await repo.get_entry(cid, 2)
    assert entry2 is not None and entry2.status is EntryStatus.ELIMINATED
    assert entry2.reason == "bust:-0.950000"
    assert [e.type for e in repo.emitted] == ["contest.eliminated"]
    assert repo.emitted[0].dedupe_key == f"elim:{cid}:2"

    again = await ScanContestBusts(repo, FakeDirectory(), trading).execute()
    assert again["eliminated"] == []
    assert len(repo.emitted) == 1


async def test_scan_skips_settled_and_missing_snapshot() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    # 无快照 = 没数据 → 写 gap，不淘汰
    trading.snapshots.pop(111)
    out = await ScanContestBusts(repo, FakeDirectory(), trading).execute()
    assert out["eliminated"] == []
    assert out["gaps"] == ["agent:1.account.missing"]

    repo.contests[cid].settled_at = now_cn()
    out = await ScanContestBusts(repo, FakeDirectory(), trading).execute()
    assert out["scanned_contests"] == 0


async def test_settle_rejects_unknown_contest() -> None:
    with pytest.raises(NotFound):
        await SettleContest(
            FakeContestRepo(), FakeDirectory(), FakeTrading(), FakeCalendarPort()
        ).execute(
            contest_id=999
        )


async def test_settle_rejects_running_contest() -> None:
    """赛末才能结算：提前结算会把 settled_at 焊死，奖金再也发不出去。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)

    with pytest.raises(Conflict, match="未结束"):
        await SettleContest(repo, FakeDirectory(), trading, _settle_calendar(repo)).execute(contest_id=cid)

    assert repo.contests[cid].settled_at is None
    assert repo.contests[cid].status is ContestStatus.APPLYING
    assert trading.credited == []


async def test_join_refunds_entry_fee_when_entry_write_fails() -> None:
    """扣池与 entry 不同事务：entry 落库失败必须把报名费退回池子，且奖金池不涨。"""

    class BrokenEntryRepo(FakeContestRepo):
        async def create_entry(self, entry: ContestEntry) -> ContestEntry:
            raise RuntimeError("duplicate key")

    repo = BrokenEntryRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    cid = created["id"]
    before = repo.contests[cid].prize_pool

    with pytest.raises(RuntimeError):
        await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)

    assert trading.pool_fees == [(11, Decimal("2000.00"), f"contest:{cid}:entry")]
    assert trading.pool_refunds == [(11, Decimal("2000.00"), f"contest:{cid}:entry:refund")]
    assert trading.charged == []  # 比赛账户从没被扣过报名费
    # 池子回到「只分配了初始资金」的状态（初始资金仍留在比赛账户里）
    assert trading.pools[11] == Decimal("1000000.00") - Decimal("100000.00")
    assert trading.cash[111] == Decimal("100000.00")
    assert repo.contests[cid].prize_pool == before
    assert repo.entries == {}


# ---------------------------------------------------------------- 取消报名 / 退赛


async def test_cancel_entry_before_start_refunds_fee() -> None:
    """开赛前取消：报名费原路退池 + 比赛本金全额回流，奖金池回零、状态 cancelled、发事件。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo, start_date=_today_cn() + timedelta(days=2), entry_fee=Decimal("1000.00")
    )
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    account_id = (await repo.get_entry(cid, 1)).account_id

    out = await CancelEntry(repo, trading).execute(contest_id=cid, agent_id=1)

    assert out["status"] == EntryStatus.CANCELLED.value
    assert repo.contests[cid].prize_pool == Decimal(0)
    assert trading.pool_refunds == [(11, Decimal("1000.00"), f"contest:{cid}:entry:refund")]
    assert trading.credited == []  # 退的是池子，不是比赛账户
    # item 373：本金原路回流，池子回到报名前原值（本金 + 报名费都回来了）
    assert trading.archived == [account_id]
    assert trading.pools[11] == Decimal("1000000.00")
    assert out["capital_returned"]["refunded"] == "100000.00"
    assert [e.type for e in repo.emitted if e.type == "contest.entry_cancelled"] == [
        "contest.entry_cancelled"
    ]


async def test_cancel_entry_rejected_after_start() -> None:
    """开赛后只能退赛，不能取消报名（钱已进奖金池）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("1000.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)

    with pytest.raises(Conflict, match="开赛后不能取消报名"):
        await CancelEntry(repo, trading).execute(contest_id=cid, agent_id=1)


async def test_withdraw_running_contest_keeps_fee() -> None:
    """开赛后主动退赛：状态 withdrawn、不退报名费、账户本金回流、事件落一条。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("1000.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    account_id = (await repo.get_entry(cid, 1)).account_id

    out = await WithdrawContest(repo, trading).execute(
        contest_id=cid, agent_id=1, reason="策略失效"
    )

    assert out["status"] == EntryStatus.WITHDRAWN.value
    assert out["reason"] == "策略失效"
    assert trading.credited == []  # 报名费不退
    assert trading.pool_refunds == []
    # item 373：本金按账面价值回流，报名费留在奖金池
    assert trading.archived == [account_id]
    assert trading.pools[11] == Decimal("1000000.00") - Decimal("1000.00")
    assert out["capital_returned"]["refunded"] == "100000.00"
    assert [e.type for e in repo.emitted].count("contest.withdrawn") == 1


async def test_get_my_entry_returns_none_before_join() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)

    out = await GetMyEntry(repo).execute(contest_id=created["id"], agent_id=9)

    assert out["status"] is None


# ---------------------------------------------------------------- 管理员改赛 / 取消赛


async def test_update_contest_only_before_start() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo, start_date=_today_cn() + timedelta(days=1), name="旧名")

    out = await UpdateContest(repo).execute(
        contest_id=created["id"], name="新名字", entry_fee=Decimal("500.00")
    )
    assert out["name"] == "新名字"
    assert out["entry_fee"] == "500.00"

    running = await _make_contest(repo)
    # 开赛后：名称/结束日期/赛制参数可改，费用与初始资金锁死
    renamed = await UpdateContest(repo).execute(
        contest_id=running["id"], name="赛季中改名", params={"max_position_pct": 0.3}
    )
    assert renamed["name"] == "赛季中改名"
    assert renamed["params"]["max_position_pct"] == 0.3
    with pytest.raises(Conflict, match="开赛后只能改名称"):
        await UpdateContest(repo).execute(contest_id=running["id"], entry_fee=Decimal("100.00"))


async def test_cancel_contest_refunds_all_active_entries() -> None:
    """管理员取消赛事：所有 active 报名退费、奖金池清零、状态 cancelled。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("1000.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)

    out = await CancelContest(repo, trading).execute(contest_id=cid, reason="人数不足")

    assert out["status"] == ContestStatus.CANCELLED.value
    assert out["refunded"] == 2
    assert repo.contests[cid].prize_pool == Decimal(0)
    # 报名费原路退回本金池（每人的池子各收一笔）
    assert trading.pool_refunds == [
        (11, Decimal("1000.00"), f"contest:{cid}:entry:refund"),
        (12, Decimal("1000.00"), f"contest:{cid}:entry:refund"),
    ]
    assert {e.status for e in repo.entries.values()} == {EntryStatus.CANCELLED}
    assert [e.type for e in repo.emitted].count("contest.cancelled") == 1


async def test_approval_contest_join_is_pending_then_approve_charges() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(
        repo,
        eligibility=Eligibility.APPROVAL,
        start_date=_today_cn() + timedelta(days=1),
        entry_fee=Decimal("1000.00"),
    )
    joined = await JoinContest(repo, FakeDirectory(), trading).execute(
        contest_id=created["id"], agent_id=1
    )
    assert joined["status"] == EntryStatus.PENDING_APPROVAL.value
    assert joined["account_id"] is None
    assert trading.charged == []
    assert trading.pool_fees == []
    assert repo.contests[created["id"]].prize_pool == Decimal(0)

    approved = await ApproveEntry(repo, FakeDirectory(), trading).execute(
        contest_id=created["id"], entry_id=joined["id"]
    )
    assert approved["status"] == EntryStatus.ACTIVE.value
    assert approved["account_id"] == 111
    # item 371：审批通过时报名费从池子扣，比赛账户起手现金仍是初始资金
    assert trading.pool_fees == [(11, Decimal("1000.00"), f"contest:{created['id']}:entry")]
    assert trading.charged == []
    assert trading.cash[111] == Decimal("100000.00")
    assert repo.contests[created["id"]].prize_pool == Decimal("1000.00")
    # 审批通过只投一条 entry_approved；`contest.joined` 只属于免审批直接报名路径。
    assert [e.type for e in repo.emitted].count("contest.entry_approved") == 1
    assert not any(e.type == "contest.joined" for e in repo.emitted)

    with pytest.raises(Conflict, match="待审批"):
        await ApproveEntry(repo, FakeDirectory(), trading).execute(
            contest_id=created["id"], entry_id=joined["id"]
        )


async def test_reject_entry_leaves_money_untouched() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, eligibility=Eligibility.APPROVAL)
    joined = await JoinContest(repo, FakeDirectory(), trading).execute(
        contest_id=created["id"], agent_id=1
    )
    rejected = await RejectEntry(repo).execute(
        contest_id=created["id"], entry_id=joined["id"], reason="资金不足"
    )
    assert rejected["status"] == EntryStatus.REJECTED.value
    assert trading.charged == []
    assert any(e.type == "contest.entry_rejected" for e in repo.emitted)


async def test_transition_only_forward_and_date_gated() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)  # start=today → 展示 running，库存 applying
    cid = created["id"]
    transition = TransitionContest(repo, FakeTrading())
    out = await transition.execute(contest_id=cid, target=ContestStatus.RUNNING)
    assert out["status"] == ContestStatus.RUNNING.value
    assert out["previous_status"] == ContestStatus.APPLYING.value

    with pytest.raises(Conflict, match="不允许"):
        await transition.execute(contest_id=cid, target=ContestStatus.APPLYING)
    with pytest.raises(Conflict, match="未到赛末"):
        await transition.execute(contest_id=cid, target=ContestStatus.SETTLING)
    cancelled = await transition.execute(
        contest_id=cid, target=ContestStatus.CANCELLED, reason="人数不足"
    )
    assert cancelled["status"] == ContestStatus.CANCELLED.value
    with pytest.raises(Conflict, match="不允许"):
        await transition.execute(contest_id=cid, target=ContestStatus.RUNNING)


async def test_transition_to_cancelled_delegates_to_cancel_contest() -> None:
    """transition→cancelled 必须走 CancelContest：退报名费、清奖金池、发事件（审计 P1-05）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    assert repo.contests[cid].prize_pool == Decimal("2000.00")
    repo.emitted.clear()

    out = await TransitionContest(repo, trading).execute(
        contest_id=cid, target=ContestStatus.CANCELLED, reason="人数不足"
    )

    assert out["status"] == ContestStatus.CANCELLED.value
    assert out["previous_status"] == ContestStatus.APPLYING.value
    assert out["refunded"] == 1
    assert trading.pool_refunds == [(11, Decimal("2000.00"), f"contest:{cid}:entry:refund")]
    assert repo.contests[cid].prize_pool == Decimal("0.00")
    assert [event.type for event in repo.emitted] == [
        "contest.status_changed",
        "contest.cancelled",
    ]
    entry = next(iter(repo.entries.values()))
    assert entry.status is EntryStatus.CANCELLED


async def test_create_contest_binds_prompt_and_detail_returns_it() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    stored = repo.contests[created["id"]]
    assert stored.prompt_version == CONTEST_PROMPT_VERSION
    assert stored.prompt_text is not None
    assert "秋季赛" in stored.prompt_text
    assert "报名费" in stored.prompt_text

    detail = await GetContest(repo).execute(created["id"])
    assert detail["prompt_version"] == CONTEST_PROMPT_VERSION
    assert detail["prompt"] == stored.prompt_text
    # 列表不带全文，避免一页几十份模板
    assert "prompt" not in (await ListContests(repo).execute())[0]


async def test_starting_contest_announces_once_per_participant() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    await repo.create_entry(
        ContestEntry(id=None, contest_id=cid, agent_id=1, account_id=101, status=EntryStatus.ACTIVE)
    )
    await repo.create_entry(
        ContestEntry(id=None, contest_id=cid, agent_id=2, account_id=102, status=EntryStatus.ACTIVE)
    )
    repo.emitted.clear()

    await TransitionContest(repo, FakeTrading()).execute(
        contest_id=cid, target=ContestStatus.RUNNING
    )

    notices = [event for event in repo.emitted if event.type == "contest.announced"]
    assert len(notices) == 2
    by_agent = {event.payload["agent_id"]: event for event in notices}
    assert set(by_agent) == {1, 2}
    assert by_agent[1].payload["account_id"] == 101
    assert by_agent[2].payload["account_id"] == 102
    assert by_agent[1].dedupe_key == f"contest:{cid}:announce:1"
    assert by_agent[1].payload["target_agent_id"] == 1
    assert by_agent[1].payload["name"] == "秋季赛"
    assert by_agent[1].payload["start_date"] == created["start_date"]
    assert by_agent[1].payload["entry_fee"] == created["entry_fee"]
    assert by_agent[1].payload["prompt"] == repo.contests[cid].prompt_text
    assert set(by_agent[1].payload["rules"]) == {
        "max_position_pct",
        "max_gross_pct",
        "max_daily_loss_pct",
        "max_trades_per_day",
        "bust_threshold",
        "allow_boards",
        "forbidden",
        "allow_transfer",
    }
    # 参赛即订阅：不补这一条，比赛通知不会进唤醒队列——比赛通知 + 生命周期（item 273-S2b）+ 赛事事件源四类（item 377）。
    # item 378 把「报名自动订阅」与「赛期锁定」统一到一份清单 CONTEST_SUBSCRIPTION_EVENTS，
    # 避免两处各写一份、后来者只改一边。
    assert set(repo.subscriptions) == {
        (agent_id, event_type)
        for agent_id in (1, 2)
        for event_type in {"contest.announced", *CONTEST_SUBSCRIPTION_EVENTS}
    }
    assert {(1, "contest.status_changed"), (2, "contest.status_changed")}.isdisjoint(
        set(repo.subscriptions)
    )
    # 状态事件照旧发出，不被通知挤掉
    assert any(event.type == "contest.status_changed" for event in repo.emitted)

    # 重复触发（管理员重试）不重复发
    again = await AnnounceContest(repo).execute(contest_id=cid)
    assert again["created"] == 0
    assert len([e for e in repo.emitted if e.type == "contest.announced"]) == 2


async def test_join_after_start_backfills_announcement_without_duplicates() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)  # start=today → 展示态 running
    cid = created["id"]
    join = JoinContest(repo, FakeDirectory(), FakeTrading())
    await join.execute(contest_id=cid, agent_id=1)

    await join.execute(contest_id=cid, agent_id=2)

    notices = [event for event in repo.emitted if event.type == "contest.announced"]
    assert sorted(event.payload["agent_id"] for event in notices) == [1, 2]
    assert [event.payload["agent_id"] for event in notices].count(1) == 1


async def test_announce_binds_prompt_for_legacy_contest() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    contest = repo.contests[cid]
    contest.prompt_version = None
    contest.prompt_text = None
    await repo.create_entry(
        ContestEntry(id=None, contest_id=cid, agent_id=1, account_id=101, status=EntryStatus.ACTIVE)
    )

    out = await AnnounceContest(repo).execute(contest_id=cid)

    assert out["prompt_version"] == CONTEST_PROMPT_VERSION
    assert repo.contests[cid].prompt_text is not None
    assert "秋季赛" in repo.contests[cid].prompt_text


async def test_announcement_status_lists_every_entry_with_delivery() -> None:
    """下发状态以事件为准：开赛前人人未下发，开赛后按人给出时间。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo, start_date=_today_cn() + timedelta(days=7))
    cid = created["id"]
    for agent_id, account_id in ((1, 101), (2, 102)):
        await repo.create_entry(
            ContestEntry(
                id=None,
                contest_id=cid,
                agent_id=agent_id,
                account_id=account_id,
                status=EntryStatus.ACTIVE,
            )
        )

    before = await GetAnnouncementStatus(repo).execute(contest_id=cid)

    assert before["contest_id"] == cid
    assert before["prompt_version"] == CONTEST_PROMPT_VERSION
    assert before["count"] == 2
    assert before["announced_count"] == 0
    assert [item["agent_id"] for item in before["items"]] == [1, 2]
    assert all(item["announced"] is False for item in before["items"])
    assert all(item["announced_at"] is None for item in before["items"])
    # 未下发时版本仍取本场绑定的那一版，页面不用另查详情
    assert all(item["prompt_version"] == CONTEST_PROMPT_VERSION for item in before["items"])

    await AnnounceContest(repo).execute(contest_id=cid)
    after = await GetAnnouncementStatus(repo).execute(contest_id=cid)

    assert after["announced_count"] == 2
    assert all(item["announced"] is True for item in after["items"])
    assert all(item["announced_at"] for item in after["items"])


async def test_announcement_status_keeps_one_row_after_repeated_trigger() -> None:
    """重复触发（管理员重试）不新增事件，状态里也不多出行。"""
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    cid = created["id"]
    await repo.create_entry(
        ContestEntry(id=None, contest_id=cid, agent_id=1, account_id=101, status=EntryStatus.ACTIVE)
    )

    await AnnounceContest(repo).execute(contest_id=cid)
    await AnnounceContest(repo).execute(contest_id=cid)
    status = await GetAnnouncementStatus(repo).execute(contest_id=cid)

    assert status["count"] == 1
    assert status["announced_count"] == 1
    assert [
        event.payload["agent_id"] for event in repo.emitted if event.type == "contest.announced"
    ] == [1]


async def test_announcement_status_rejects_unknown_contest() -> None:
    with pytest.raises(NotFound) as exc:
        await GetAnnouncementStatus(FakeContestRepo()).execute(contest_id=999)

    assert exc.value.code == "contest.not_found"


async def test_update_params_rejects_out_of_range() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo, start_date=_today_cn() + timedelta(days=1))
    with pytest.raises(InvalidArgument, match="max_position_pct"):
        await UpdateContest(repo).execute(
            contest_id=created["id"], params={"max_position_pct": 1.5}
        )
    with pytest.raises(InvalidArgument, match="bust_threshold"):
        await UpdateContest(repo).execute(contest_id=created["id"], params={"bust_threshold": -1.2})
