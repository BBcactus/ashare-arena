"""竞技用例：创建赛事 / 报名 / 排行榜。

数字归工具：净值、收益率、奖金都由这里算好再给前端；agent 只负责交易。
缺数据写 `gap`（账户还没建、行情拿不到），不当 0。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from app.competition.domain.models import (
    DEFAULT_PARAMS,
    DURATION_DAYS,
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
)
from app.competition.domain.ports import (
    AgentDirectoryPort,
    ContestRepositoryPort,
    TradingAccountPort,
)
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.result import ok
from app.shared.kernel.time import now_cn, trade_date_of

MAX_CONTESTS_PER_LIST = 200
MAX_LEADERBOARD_ROWS = 200


class CreateContest:
    """owner 建赛事：赛制参数全字段可配，未给的取默认值。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        name: str,
        start_date: date,
        duration: Duration | str = Duration.SEASON_90,
        end_date: date | None = None,
        entry_fee: Decimal = Decimal("10000.00"),
        eligibility: Eligibility | str = Eligibility.OPEN,
        initial_capital: Decimal = Decimal("100000.00"),
        prize_pool: Decimal | None = None,
        prize_split: list[float] | None = None,
        params: dict | None = None,
    ) -> dict:
        dur = Duration(duration)
        end = end_date or (start_date + timedelta(days=DURATION_DAYS[dur]))
        merged = dict(DEFAULT_PARAMS)
        if params:
            merged.update(params)
        try:
            contest = Contest(
                id=None,
                name=name.strip(),
                start_date=start_date,
                end_date=end,
                duration=dur,
                status=ContestStatus.PENDING,
                entry_fee=entry_fee,
                eligibility=Eligibility(eligibility),
                initial_capital=initial_capital,
                prize_pool=prize_pool if prize_pool is not None else Decimal("0.00"),
                prize_split=list(prize_split) if prize_split else [0.5, 0.3, 0.2],
                params=merged,
            )
        except ValueError as exc:  # 领域不变量（日期 / 奖金比例 / 初始资金）
            raise InvalidArgument(str(exc)) from exc
        created = await self.repo.create_contest(contest)
        await self.repo.commit()
        return created.to_payload(trade_date_of(now_cn()))


class ListContests:
    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, status: ContestStatus | str | None = None, limit: int = 20
    ) -> list[dict]:
        if limit < 1 or limit > MAX_CONTESTS_PER_LIST:
            raise InvalidArgument("limit 必须在 1..200")
        rows = await self.repo.list_contests(status=status, limit=limit)
        today = trade_date_of(now_cn())
        payload = [row.to_payload(today) for row in rows]
        for item, row in zip(payload, rows, strict=False):
            item["entries"] = await self.repo.count_entries(row.id or 0)
        return payload


class GetContest:
    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, contest_id: int) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        today = trade_date_of(now_cn())
        payload = contest.to_payload(today)
        payload["entries"] = await self.repo.count_entries(contest_id)
        return payload


class JoinContest:
    """报名：每场每 agent 一个 entry；无账户则按赛事初始资金开一个。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(self, *, contest_id: int, agent_id: int) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")

        phase = contest.phase(trade_date_of(now_cn()))
        if phase is ContestStatus.CANCELLED:
            raise Conflict("赛事已取消")
        if phase is ContestStatus.FINISHED:
            raise Conflict("赛事已结束，无法报名")
        if contest.eligibility is Eligibility.APPROVAL:
            raise Forbidden("该赛事需审批，请联系管理员")
        if contest.eligibility is Eligibility.INVITE:
            raise Forbidden("该赛事为邀请制")

        existing = await self.repo.get_entry(contest_id, agent_id)
        if existing is not None:
            raise Conflict("已报名该赛事")

        agent = await self.directory.agent(agent_id)
        if agent is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        if agent.status != "active":
            raise Forbidden(f"agent 当前状态为 {agent.status}，不能报名")

        account_id = await self.trading.ensure_account(
            agent.principal_id, contest.initial_capital, agent_id=agent_id
        )
        # 报名费实扣（contest-config §2.1）：钱不够就不报名，避免「进了场但没付钱」
        if contest.entry_fee > 0 and not await self.trading.charge(
            account_id, contest.entry_fee, note=f"contest:{contest_id}:entry"
        ):
            raise Conflict(
                f"账户可用资金不足 {contest.entry_fee}，无法支付报名费",
                code="contest.insufficient_funds",
            )
        entry = await self.repo.create_entry(
            ContestEntry(
                id=None,
                contest_id=contest_id,
                agent_id=agent_id,
                account_id=account_id,
            )
        )
        # 奖金池 = Σ 报名费（见 contest-config §2.2）
        contest.prize_pool = (contest.prize_pool + contest.entry_fee).quantize(
            Decimal("0.01")
        )
        await self.repo.save_contest(contest)
        await self.repo.commit()
        return entry.to_payload()


class GetLeaderboard:
    """排行榜：按收益率降序，带爆仓线判定与奖金预览。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(self, *, contest_id: int, limit: int = 50) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        if limit < 1 or limit > MAX_LEADERBOARD_ROWS:
            raise InvalidArgument("limit 必须在 1..200")

        entries = await self.repo.list_entries(contest_id)
        today = trade_date_of(now_cn())
        bust_threshold = Decimal(str(contest.params.get("bust_threshold", -0.90)))
        gaps: list[str] = []
        rows: list[dict] = []

        for entry in entries:
            if entry.status is EntryStatus.WITHDRAWN:
                continue
            agent = await self.directory.agent(entry.agent_id)
            if agent is None:
                gaps.append(f"agent:{entry.agent_id}.missing")
                continue
            snapshot = (
                await self.trading.snapshot(entry.account_id)
                if entry.account_id is not None
                else None
            )
            if snapshot is None:
                gaps.append(f"agent:{entry.agent_id}.account.missing")
                rows.append(
                    {
                        "agent_id": entry.agent_id,
                        "agent_name": agent.name,
                        "role": agent.role,
                        "status": entry.status.value,
                        "equity": None,
                        "return_pct": None,
                        "bust": False,
                    }
                )
                continue
            base = snapshot.initial_capital or contest.initial_capital
            return_pct = (
                ((snapshot.equity - base) / base).quantize(Decimal("0.000001"))
                if base > 0
                else Decimal(0)
            )
            bust = return_pct <= bust_threshold
            rows.append(
                {
                    "agent_id": entry.agent_id,
                    "agent_name": agent.name,
                    "role": agent.role,
                    "status": (
                        EntryStatus.ELIMINATED.value if bust else entry.status.value
                    ),
                    "equity": str(snapshot.equity),
                    "initial_capital": str(base),
                    "cash": str(snapshot.cash),
                    "market_value": str(snapshot.market_value),
                    "return_pct": str(return_pct),
                    "positions": snapshot.positions,
                    "trades_today": snapshot.trades,
                    "bust": bust,
                }
            )
            gaps.extend(snapshot.gaps)

        ranked = sorted(
            rows,
            key=lambda row: (
                row["return_pct"] is None,
                -Decimal(row["return_pct"]) if row["return_pct"] else Decimal(0),
            ),
        )[:limit]
        for index, row in enumerate(ranked, start=1):
            row["rank"] = index
            row["prize"] = str(contest.prize_for(index, contest.prize_pool))

        return ok(
            {
                "contest": contest.to_payload(today),
                "items": ranked,
                "count": len(ranked),
                "updated_at": now_cn().isoformat(),
                "gaps": gaps,
            },
            evidence="净值按实时行情重估；初始资金取账户建户值",
            as_of=now_cn(),
        )


class SettleContest:
    """结算：按最终榜单发奖入账、标淘汰、赛事置 finished（幂等）。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(self, *, contest_id: int, now: datetime | None = None) -> dict:
        at = now or now_cn()
        stored = await self.repo.get_contest(contest_id)
        if stored is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        # 幂等锚点：settled_at 非空即已发过奖，直接返回上次结果，绝不二次 credit。
        if stored.settled_at is not None:
            return {
                "contest_id": contest_id,
                "status": ContestStatus.FINISHED.value,
                "paid": [],
                "eliminated": [],
                "gaps": [],
                "settled_at": stored.settled_at.isoformat(),
                "already_settled": True,
                "as_of": at.isoformat(),
            }

        board = await GetLeaderboard(self.repo, self.directory, self.trading).execute(
            contest_id=contest_id
        )
        fact = board.fact or {}
        contest = fact["contest"]
        items = fact["items"]
        paid: list[dict] = []
        eliminated: list[dict] = []
        gaps = list(fact.get("gaps") or [])

        for row in items:
            entry = await self.repo.get_entry(contest_id, row["agent_id"])
            if entry is None:
                continue
            if row.get("bust") and entry.status is EntryStatus.ACTIVE:
                entry.status = EntryStatus.ELIMINATED
                entry.eliminated_at = at
                entry.reason = "爆仓线（bust_threshold）"
                await self.repo.save_entry(entry)
                eliminated.append({"agent_id": row["agent_id"], "reason": entry.reason})
            if row.get("bust"):
                continue  # 爆仓不计奖（榜单仍显示名次，但不发钱）
            prize = Decimal(str(row.get("prize") or 0))
            if prize <= 0 or entry.account_id is None:
                continue
            if await self.trading.credit(
                entry.account_id, prize, note=f"contest:{contest_id}:prize"
            ):
                paid.append({"agent_id": row["agent_id"], "prize": str(prize)})
            else:
                gaps.append(f"agent:{row['agent_id']}.account.missing")

        stored.settled_at = at
        stored.status = ContestStatus.FINISHED
        await self.repo.save_contest(stored)

        # 结算事件落事件中枢：淘汰是 P0（要立刻叫醒 owner），结束是 P1。
        for item in eliminated:
            await self.repo.emit(
                NewEvent(
                    type="contest.eliminated",
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={
                        "contest_id": contest_id,
                        "agent_id": item["agent_id"],
                        "reason": item["reason"],
                    },
                    dedupe_key=f"elim:{contest_id}:{item['agent_id']}",
                    origin="rule",
                    as_of=at,
                )
            )
        await self.repo.emit(
            NewEvent(
                type="contest.finished",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "paid": len(paid),
                    "eliminated": len(eliminated),
                    "prize_pool": contest.get("prize_pool"),
                },
                dedupe_key=f"contest:{contest_id}:finished",
                origin="rule",
                as_of=at,
            )
        )
        await self.repo.commit()
        return {
            "contest_id": contest_id,
            "status": ContestStatus.FINISHED.value,
            "paid": paid,
            "eliminated": eliminated,
            "gaps": gaps,
            "settled_at": at.isoformat(),
            "already_settled": False,
            "as_of": at.isoformat(),
        }
