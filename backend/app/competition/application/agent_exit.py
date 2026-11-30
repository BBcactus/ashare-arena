"""agent 退场时收口它的比赛账户（item 378 补充项）。

删除 agent 是身份领域的动作，但比赛账户活在竞技/交易领域：删完 agent 之后，那些
`active` 的报名还挂着、比赛账户还占着本金池里的钱，就成了没人能动的孤儿（比赛账户
不设默认绑定、又随 agent 一起失去控制权）。

所以删除流程里先调这里：按 `list_entries_by_agent` 清点它在各赛事的报名——

- `active`：走既有收口路径 `release_contest_account`（撤在途委托 → 持仓按最新价折算 →
  归档退绑定 → 本金回本金池），再把报名置 `withdrawn`；
- `pending_approval`：还没建户也没扣费，直接置 `cancelled`。

**不发 `contest.withdrawn` 事件**：那个事件表示「agent 自己决定退赛」，而这里 agent 已
被删除、唤醒队列也已清空，发出去只会让审计里出现一条语义不符的记录。删除本身的
`agent.deleted` 事件 + 路由的 `my.agent.delete` 审计里带上了收口结果，足够追溯。
报名费不退（与 `WithdrawContest` 一致：钱已进奖金池）。
"""
from __future__ import annotations

from uuid import UUID

from app.competition.domain.models import EntryStatus
from app.competition.domain.ports import (
    ContestAccountRelease,
    ContestRepositoryPort,
    TradingAccountPort,
)


class ReleaseContestAccountsOnAgentExit:
    """把该 agent 名下还活着的报名收口；没有 active/pending 报名时是空操作。"""

    def __init__(
        self, repo: ContestRepositoryPort, trading: TradingAccountPort
    ) -> None:
        self.repo = repo
        self.trading = trading

    async def execute(self, *, agent_id: UUID, reason: str = "agent 已删除") -> dict:
        entries = await self.repo.list_entries_by_agent(agent_id)
        released: list[dict] = []
        for entry in entries:
            if entry.status is EntryStatus.ACTIVE:
                release: ContestAccountRelease | None = None
                if entry.account_id is not None:
                    release = await self.trading.release_contest_account(
                        entry.account_id,
                        note=f"contest:{entry.contest_id}:agent_deleted",
                        dedupe_prefix=f"contest:{entry.contest_id}:agent_deleted:{agent_id}",
                    )
                entry.status = EntryStatus.WITHDRAWN
                entry.reason = reason
                await self.repo.save_entry(entry)
                released.append(
                    {
                        "contest_id": entry.contest_id,
                        "entry_id": entry.id,
                        "account_id": entry.account_id,
                        "status": entry.status.value,
                        "capital_returned": (
                            str(release.refunded) if release is not None else "0"
                        ),
                    }
                )
            elif entry.status is EntryStatus.PENDING_APPROVAL:
                entry.status = EntryStatus.CANCELLED
                entry.reason = reason
                await self.repo.save_entry(entry)
                released.append(
                    {
                        "contest_id": entry.contest_id,
                        "entry_id": entry.id,
                        "account_id": None,
                        "status": entry.status.value,
                        "capital_returned": "0",
                    }
                )
        if released:
            await self.repo.commit()
        return {"items": released, "count": len(released)}
