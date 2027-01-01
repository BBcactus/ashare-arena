"""`ContestRepositoryPort` 的 PostgreSQL 实现。只做行 ↔ 领域对象搬运。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.competition.domain.models import (
    CONTEST_ANNOUNCED_EVENT,
    AgentRecord,
    AgentRecordSummary,
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
    canonical_stale_codes,
)
from app.competition.domain.ports import ContestAnnouncement
from app.competition.infrastructure.models import AgentRecordRow, LeaderboardSnapshot
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.models import ContestEntry as EntryRow
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import match_type
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.infrastructure.models import Event
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.kernel.uuid_values import optional_uuid


def _record(row: AgentRecordRow) -> AgentRecord:
    return AgentRecord(
        agent_id=row.agent_id,
        contest_id=row.contest_id,
        return_pct=Decimal(str(row.return_pct)),
        rank=row.rank,
        win_rate=Decimal(str(row.win_rate)),
        bust_rate=Decimal(str(row.bust_rate)),
    )


def _summary(row) -> AgentRecordSummary:
    """把 `GROUP BY agent_id` 的聚合行搬成领域值对象；AVG 已在 SQL 里算完。"""

    def dec(value: object, default: Decimal = Decimal(0)) -> Decimal:
        return Decimal(str(value)) if value is not None else default

    return AgentRecordSummary(
        agent_id=row.agent_id,
        contests=int(row.contests),
        wins=int(row.wins),
        busts=int(row.busts),
        avg_return_pct=dec(row.avg_return_pct),
        win_rate=dec(row.win_rate),
        bust_rate=dec(row.bust_rate),
        best_rank=int(row.best_rank) if row.best_rank is not None else None,
    )


def _aggregate_columns() -> tuple:
    """跨场聚合列：计数用 FILTER，平均值交给 PostgreSQL（不在 Python 里算）。"""
    return (
        AgentRecordRow.agent_id.label("agent_id"),
        func.count().label("contests"),
        func.count().filter(AgentRecordRow.win_rate == 1).label("wins"),
        func.count().filter(AgentRecordRow.bust_rate == 1).label("busts"),
        func.avg(AgentRecordRow.return_pct).label("avg_return_pct"),
        func.avg(AgentRecordRow.win_rate).label("win_rate"),
        func.avg(AgentRecordRow.bust_rate).label("bust_rate"),
        func.min(AgentRecordRow.rank).label("best_rank"),
    )


def _summary_order() -> tuple:
    """§2.2 排序：胜率降 → 爆仓率升 → 平均收益降；agent_id 兜底保证翻页稳定。"""
    return (
        func.avg(AgentRecordRow.win_rate).desc(),
        func.avg(AgentRecordRow.bust_rate).asc(),
        func.avg(AgentRecordRow.return_pct).desc(),
        AgentRecordRow.agent_id.asc(),
    )


def _contest(row: ContestRow) -> Contest:
    return Contest(
        id=row.id,
        name=row.name,
        start_date=row.start_date,
        end_date=row.end_date,
        duration=Duration(row.duration),
        status=ContestStatus(row.status),
        entry_fee=Decimal(row.entry_fee),
        eligibility=Eligibility(row.eligibility),
        initial_capital=Decimal(row.initial_capital),
        prize_pool=Decimal(row.prize_pool),
        prize_split=[float(x) for x in (row.prize_split or [])],
        params=dict(row.params or {}),
        created_at=row.created_at,
        settled_at=row.settled_at,
        prompt_version=row.prompt_version,
        prompt_text=row.prompt_text,
    )


def _entry(row: EntryRow) -> ContestEntry:
    return ContestEntry(
        id=row.id,
        contest_id=row.contest_id,
        agent_id=row.agent_id,
        account_id=row.account_id,
        status=EntryStatus(row.status),
        joined_at=row.joined_at,
        eliminated_at=row.eliminated_at,
        reason=row.reason,
    )


class SqlContestRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------ 赛事

    async def create_contest(self, contest: Contest) -> Contest:
        row = ContestRow(
            name=contest.name,
            status=contest.status.value,
            duration=contest.duration.value,
            start_date=contest.start_date,
            end_date=contest.end_date,
            entry_fee=contest.entry_fee,
            eligibility=contest.eligibility.value,
            initial_capital=contest.initial_capital,
            prize_pool=contest.prize_pool,
            prize_split=list(contest.prize_split),
            params=dict(contest.params),
            prompt_version=contest.prompt_version,
            prompt_text=contest.prompt_text,
        )
        self.session.add(row)
        await self.session.flush()
        contest.id = row.id
        contest.created_at = row.created_at
        return contest

    async def get_contest(self, contest_id: int) -> Contest | None:
        row = await self.session.get(ContestRow, contest_id)
        return _contest(row) if row is not None else None

    async def get_contest_refreshed(self, contest_id: int) -> Contest | None:
        # 同 get_entry_refreshed（评审 P3-2）：`session.get` 命中身份映射就不发
        # SELECT，`expire_on_commit=False` 下返回的是内存副本；必须新查询 +
        # populate_existing 才拿到库值。不加行锁——串行化由调用方自己决定。
        stmt = (
            select(ContestRow)
            .where(ContestRow.id == contest_id)
            .execution_options(populate_existing=True)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _contest(row) if row is not None else None

    async def get_contest_for_update(self, contest_id: int) -> Contest | None:
        """锁读赛事行（`FOR UPDATE` + `populate_existing`，锁持有到事务提交）。

        结算/取消/报名/审批都先拿这把独占锁再读值：谁先拿到谁先完成，彻底消掉
        「结算看不到新报名 / 报名看不到已结算」的窗口（审计 P1-04）。报名与审批
        还会写 `prize_pool`，独占锁同时消掉并发报名的奖金池丢更新。
        """
        stmt = (
            select(ContestRow)
            .where(ContestRow.id == contest_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _contest(row) if row is not None else None

    async def list_contests(
        self, status: ContestStatus | str | None = None, limit: int = 50
    ) -> list[Contest]:
        stmt = select(ContestRow).order_by(ContestRow.id.desc()).limit(limit)
        if status is not None:
            raw = status.value if isinstance(status, ContestStatus) else str(status)
            stmt = stmt.where(ContestRow.status == raw)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_contest(row) for row in rows]

    #: 未结算作业候选的库内状态集合（审计 P2-08）：draft/published 还没进赛期，
    #: finished/archived/cancelled 是终态，作业都不碰；settling 留在集合里——
    #: 「已结算」以 `settled_at` 为准，不靠状态。
    _UNSETTLED_STATUSES = (
        ContestStatus.APPLYING.value,
        ContestStatus.RUNNING.value,
        ContestStatus.SETTLING.value,
    )

    async def list_unsettled_contests(self) -> list[Contest]:
        """全部「未结算且在生命周期内」的赛事（无窗口；小集合全表扫 + 排序）。

        不加 limit：未结算赛事由结算/取消收敛，天然是小集合——`settled_at IS NULL`
        不在 `ix_contest_status_start` 里，执行计划是小表 Seq Scan + Sort，代价随
        未结算场数线性（评审 P3-3 实测 1200 行 <1ms）；真要收紧再补
        `(status, settled_at)` 部分索引。过去的「最新 200 场」截窗让更早创建的
        长期赛事静默漏跑（审计 P2-08）。
        """
        stmt = (
            select(ContestRow)
            .where(
                ContestRow.settled_at.is_(None),
                ContestRow.status.in_(self._UNSETTLED_STATUSES),
            )
            .order_by(ContestRow.id.asc())
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_contest(row) for row in rows]

    async def save_contest(self, contest: Contest) -> None:
        if contest.id is None:
            return
        row = await self.session.get(ContestRow, contest.id)
        if row is None:
            return
        row.status = contest.status.value
        row.name = contest.name
        row.start_date = contest.start_date
        row.end_date = contest.end_date
        row.entry_fee = contest.entry_fee
        row.eligibility = contest.eligibility.value
        row.initial_capital = contest.initial_capital
        row.prize_pool = contest.prize_pool
        row.prize_split = list(contest.prize_split)
        row.params = dict(contest.params)
        row.settled_at = contest.settled_at
        row.prompt_version = contest.prompt_version
        row.prompt_text = contest.prompt_text
        await self.session.flush()

    # ------------------------------------------------------------------ 报名

    async def create_entry(self, entry: ContestEntry) -> ContestEntry:
        row = EntryRow(
            contest_id=entry.contest_id,
            agent_id=entry.agent_id,
            account_id=entry.account_id,
            status=entry.status.value,
            reason=entry.reason,
        )
        self.session.add(row)
        await self.session.flush()
        entry.id = row.id
        entry.joined_at = row.joined_at
        return entry

    async def get_entry(self, contest_id: int, agent_id: UUID) -> ContestEntry | None:
        stmt = select(EntryRow).where(
            EntryRow.contest_id == contest_id, EntryRow.agent_id == agent_id
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _entry(row) if row is not None else None

    async def get_entry_by_id(self, entry_id: int) -> ContestEntry | None:
        row = await self.session.get(EntryRow, entry_id)
        return None if row is None else _entry(row)

    async def get_entry_refreshed(self, entry_id: int) -> ContestEntry | None:
        # 身份映射里可能已有早先加载的陈旧对象（`session.get` 不发 SQL）；这里必须
        # 用新 SELECT + populate_existing 拿到当前事务视角下已提交的行（评审 F-A4）。
        stmt = (
            select(EntryRow)
            .where(EntryRow.id == entry_id)
            .execution_options(populate_existing=True)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _entry(row)

    async def list_entries(self, contest_id: int) -> list[ContestEntry]:
        stmt = (
            select(EntryRow)
            .where(EntryRow.contest_id == contest_id)
            .order_by(EntryRow.id.asc())
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_entry(row) for row in rows]

    async def count_entries(self, contest_id: int) -> int:
        stmt = select(func.count()).select_from(EntryRow).where(
            EntryRow.contest_id == contest_id
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def list_entries_by_agent(self, agent_id: UUID) -> list[ContestEntry]:
        """该 agent 的全部报名（含历史状态），退赛 / 删除时按它清点比赛账户。"""
        stmt = (
            select(EntryRow)
            .where(EntryRow.agent_id == agent_id)
            .order_by(EntryRow.contest_id.asc())
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_entry(row) for row in rows]

    async def list_announcements(self, contest_id: int) -> list[ContestAnnouncement]:
        """读回 `contest.announced` 事件：事件 id 升序，下发状态由用例按人取最近一次。

        `subject_id` 是文本列，用 `str(contest_id)` 命中 `(subject_type, subject_id)` 索引。
        """
        stmt = (
            select(Event)
            .where(
                Event.type == CONTEST_ANNOUNCED_EVENT,
                Event.subject_type == "contest",
                Event.subject_id == str(contest_id),
            )
            .order_by(Event.id.asc())
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        announcements = []
        for row in rows:
            agent_id = optional_uuid((row.payload or {}).get("agent_id"))
            if agent_id is None:  # 没有 agent_id 就不是「逐人下发」，不当成已下发
                continue
            announcements.append(
                ContestAnnouncement(
                    agent_id=agent_id,
                    prompt_version=(row.payload or {}).get("prompt_version"),
                    announced_at=row.as_of,
                )
            )
        return announcements

    async def save_entry(self, entry: ContestEntry) -> None:
        if entry.id is None:
            return
        row = await self.session.get(EntryRow, entry.id)
        if row is None:
            return
        row.status = entry.status.value
        row.account_id = entry.account_id
        row.eliminated_at = entry.eliminated_at
        row.reason = entry.reason
        await self.session.flush()

    async def save_entry_status_if(
        self,
        entry_id: int | None,
        *,
        expected: EntryStatus,
        status: EntryStatus,
        eliminated_at: datetime | None = None,
        reason: str | None = None,
    ) -> int:
        """条件更新报名行（评审 F2）：只有库内状态仍等于 `expected` 才写。

        用原生 UPDATE 而不是 ORM 整行写，判据与写入是同一条 SQL 的原子动作——
        巡检读到的报名副本可能已被结算/取消收口（finished / cancelled），无条件
        整行写回会把终态覆盖回 eliminated 并多发一条 `contest.eliminated` 幽灵事件。
        返回受影响行数：0 表示状态已变，调用方跳过事件投递。写成功后本事务持有
        该行锁到提交，调用方可安全地把内存实体同步成新值。
        """
        if entry_id is None:
            return 0
        result = await self.session.execute(
            text(
                "UPDATE contest_entry "
                "SET status = :status, eliminated_at = :eliminated_at, reason = :reason "
                "WHERE id = :id AND status = :expected"
            ),
            {
                "status": status.value,
                "eliminated_at": eliminated_at,
                "reason": reason,
                "id": entry_id,
                "expected": expected.value,
            },
        )
        await self.session.flush()
        return int(result.rowcount or 0)

    async def is_contest_settled(self, contest_id: int) -> bool:
        """标量重读 `settled_at`（评审 F2）：不经 ORM 身份映射，重读才会看到并发提交。"""
        row = (
            await self.session.execute(
                text("SELECT settled_at IS NOT NULL FROM contest WHERE id = :id"),
                {"id": contest_id},
            )
        ).first()
        return bool(row[0]) if row is not None else False

    async def record_audit(self, record: AuditRecord) -> None:
        """在用例事务内落一条审计（不 commit，与业务状态同事务提交，评审 F1）。"""
        await audit_record(self.session, record)

    async def save_agent_records(self, records: list[AgentRecord]) -> int:
        """批量写战绩；同 (contest_id, agent_id) 已存在则跳过，返回新插入行数。"""
        if not records:
            return 0
        stmt = (
            insert(AgentRecordRow)
            .values(
                [
                    {
                        "agent_id": record.agent_id,
                        "contest_id": record.contest_id,
                        "return_pct": record.return_pct,
                        "rank": record.rank,
                        "win_rate": record.win_rate,
                        "bust_rate": record.bust_rate,
                    }
                    for record in records
                ]
            )
            .on_conflict_do_nothing(index_elements=["contest_id", "agent_id"])
        )
        result = await self.session.execute(stmt)
        await self.session.flush()
        return int(result.rowcount or 0)

    async def aggregate_agent_records(
        self, *, limit: int, offset: int
    ) -> tuple[list[AgentRecordSummary], int]:
        """跨场聚合：只统计 `win_rate IS NOT NULL` 的场次（退赛/无账户不进胜率分母）。"""
        scored = AgentRecordRow.win_rate.is_not(None)
        rows = (
            await self.session.execute(
                select(*_aggregate_columns())
                .where(scored)
                .group_by(AgentRecordRow.agent_id)
                .order_by(*_summary_order())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        total = await self.session.scalar(
            select(func.count(func.distinct(AgentRecordRow.agent_id))).where(scored)
        )
        return [_summary(row) for row in rows], int(total or 0)

    async def agent_record_summary(self, agent_id: UUID) -> AgentRecordSummary | None:
        row = (
            await self.session.execute(
                select(*_aggregate_columns())
                .where(
                    AgentRecordRow.agent_id == agent_id,
                    AgentRecordRow.win_rate.is_not(None),
                )
                .group_by(AgentRecordRow.agent_id)
            )
        ).first()
        return _summary(row) if row is not None else None

    async def list_agent_records(
        self, *, agent_id: UUID, limit: int, offset: int
    ) -> tuple[list[AgentRecord], int]:
        where = AgentRecordRow.agent_id == agent_id
        rows = (
            (
                await self.session.execute(
                    select(AgentRecordRow)
                    .where(where)
                    .order_by(
                        AgentRecordRow.contest_id.desc(), AgentRecordRow.id.desc()
                    )
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        total = await self.session.scalar(
            select(func.count()).select_from(AgentRecordRow).where(where)
        )
        return [_record(row) for row in rows], int(total or 0)

    async def commit(self) -> None:
        await self.session.commit()

    def savepoint(self):
        """单场 SAVEPOINT（评审 P2-2）：块内异常回滚到进入点，外层事务不受影响。"""
        return self.session.begin_nested()

    async def save_rank_snapshots(self, records: list[ContestRankRecord]) -> None:
        """写当日名次快照（item 377）；同 (contest, agent, trade_date) 已存在则跳过。"""
        if not records:
            return
        stmt = (
            insert(LeaderboardSnapshot)
            .values(
                [
                    {
                        "contest_id": record.contest_id,
                        "agent_id": record.agent_id,
                        "trade_date": record.trade_date,
                        "rank": record.rank,
                        "return_pct": record.return_pct,
                        "equity": record.equity,
                        # 当日无行情、按 last_price 估值的代码（审计 P2-15）：结算与冻结榜
                        # 只读这张表，降级痕迹必须随行落库才追得回来。
                        "stale_codes": list(
                            canonical_stale_codes(record.stale_codes)
                        ),
                    }
                    for record in records
                ]
            )
            .on_conflict_do_nothing(index_elements=["contest_id", "agent_id", "trade_date"])
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def get_latest_rank_snapshots(
        self, contest_id: int, agent_ids: list[UUID]
    ) -> dict[UUID, ContestRankRecord]:
        """每个 agent 最近一次名次快照（跨所有交易日），用于 `contest.rank_moved` 前后对比。

        用 `max(id)` 取每人最新一行（`trade_date` 只会增，id 单调递增）；首日从未
        落过快照的 agent 不在结果里——首日没有基线，也就不发名次变化。
        """
        if not agent_ids:
            return {}
        latest = (
            select(func.max(LeaderboardSnapshot.id).label("latest_id"))
            .where(
                LeaderboardSnapshot.contest_id == contest_id,
                LeaderboardSnapshot.agent_id.in_(list(agent_ids)),
            )
            .group_by(LeaderboardSnapshot.agent_id)
            .subquery()
        )
        stmt = select(LeaderboardSnapshot).join(
            latest, LeaderboardSnapshot.id == latest.c.latest_id
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return {
            row.agent_id: ContestRankRecord(
                contest_id=row.contest_id,
                agent_id=row.agent_id,
                trade_date=row.trade_date,
                rank=row.rank,
                return_pct=Decimal(str(row.return_pct)),
                equity=Decimal(str(row.equity)),
                # 读回随行存下的降级代码（审计 P2-15），规范形态见 canonical_stale_codes。
                stale_codes=canonical_stale_codes(row.stale_codes or []),
            )
            for row in rows
        }

    async def get_settlement_snapshots(
        self, contest_id: int, end_date: date
    ) -> dict[UUID, ContestRankRecord]:
        """每个 agent 在 `trade_date <= end_date` 的最后一条名次快照（结算冻结排名）。

        按 `(agent_id, trade_date desc, id desc)` 排序后每个 agent 取第一行——
        等价于 `DISTINCT ON (agent_id)`，但不依赖方言扩展。结算在应用层再取
        「这些行里最大的 trade_date」作为赛末冻结日。
        """
        stmt = (
            select(LeaderboardSnapshot)
            .where(
                LeaderboardSnapshot.contest_id == contest_id,
                LeaderboardSnapshot.trade_date <= end_date,
            )
            .order_by(
                LeaderboardSnapshot.agent_id,
                LeaderboardSnapshot.trade_date.desc(),
                LeaderboardSnapshot.id.desc(),
            )
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        latest: dict[UUID, ContestRankRecord] = {}
        for row in rows:
            if row.agent_id in latest:
                continue
            latest[row.agent_id] = ContestRankRecord(
                contest_id=row.contest_id,
                agent_id=row.agent_id,
                trade_date=row.trade_date,
                rank=row.rank,
                return_pct=Decimal(str(row.return_pct)),
                equity=Decimal(str(row.equity)),
                # 读回随行存下的降级代码（审计 P2-15），规范形态见 canonical_stale_codes。
                stale_codes=canonical_stale_codes(row.stale_codes or []),
            )
        return latest

    async def emit(self, event: NewEvent) -> bool:
        """在结算事务里投事件（不 commit，由调用方收口）。"""
        receipt = await PublishEvent(SqlEventStore(self.session)).execute(
            event, commit=False
        )
        return receipt.created

    async def ensure_wake_subscription(self, agent_id: UUID, event_type: str) -> None:
        """参赛即订阅：只往 `wake_policy.subscribe_on` 里加 pattern，不动原有 where/预算。

        agent 默认订阅不含 `contest.*`，不补这一条比赛通知只会落事件、不会进唤醒队列。
        已有订阅行按原值合并；没有行时按 P2 默认档建一条只订该类型的。
        """
        store = SqlEventStore(self.session)
        policies = await store.list_policies(agent_ids=[agent_id])
        current = policies[0] if policies else None
        if current is not None and any(
            match_type(pattern, event_type) for pattern in current.subscribe_on
        ):
            return
        await store.upsert_policy(
            WakePolicyRecord(
                agent_id=agent_id,
                subscribe_on=[*(current.subscribe_on if current else []), event_type],
                subscribe_where=dict(current.subscribe_where) if current else {},
                priority=current.priority if current else 2,
                budget=dict(current.budget) if current else {},
            )
        )
