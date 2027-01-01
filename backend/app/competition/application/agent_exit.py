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
        # 按赛事分组、逐场「持赛行锁 → 绕身份映射重读 → 本场独立提交」（评审 F-A4，
        # `WithdrawContest` 的 PR #312 P3-5 同判据）：旧形态全程无锁、最后一次提交——
        # 名单读到之后、写回之前并发结算整段落库（entry→finished、写战绩、置 settled_at），
        # 这里会拿陈旧的 ACTIVE 副本把终态静默改回 withdrawn，与刚落的结算事实互相矛盾。
        # 钱本来就是安全的（release 幂等、结算不给非 ACTIVE 发奖），坏的是状态机一致性。
        # 锁内必须用 `get_entry_refreshed` 重读：`get_entry_by_id` 命中的是同一会话
        # 早前 `list_entries_by_agent` 放进身份映射的陈旧对象，看不到并发提交的终态。
        # 逐场提交：中途抛错只留下未处理的赛事，重试按状态过滤空操作。
        targets: dict[int, list[int]] = {}
        for entry in entries:
            if entry.status in (EntryStatus.ACTIVE, EntryStatus.PENDING_APPROVAL):
                targets.setdefault(entry.contest_id, []).append(entry.id or 0)
        for contest_id in sorted(targets):
            if await self.repo.get_contest_for_update(contest_id) is None:
                continue  # 赛事行已不存在（极端删除竞态）：没有可对账的归属，跳过
            changed = False
            for entry_id in targets[contest_id]:
                entry = await self.repo.get_entry_refreshed(entry_id)
                if entry is None:
                    continue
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
                    changed = True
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
                    changed = True
                # 其余状态（finished/cancelled/withdrawn/eliminated）：并发收口已落定，
                # 以库内终态为准，跳过。
            if changed:
                await self.repo.commit()
        return {"items": released, "count": len(released)}
