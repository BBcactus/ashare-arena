"""赛期内不可取消的比赛事件订阅（item 378）。

报名成功（entry `active`）时平台替 agent 订阅 `CONTEST_SUBSCRIPTION_EVENTS`；只要
比赛还在赛期内（`applying` / `running` / `settling`），这批类型就不许被取消——否则
agent 退订之后「被淘汰 / 赛事取消 / 结算完成」这些事件只落库不进唤醒队列，它会一直
以为比赛还在跑。

**为什么读在 infrastructure**：判据是 `contest_entry` + `contest` 两张本领域表，算完
只是一个「哪些类型锁着 + 为什么」的值对象；`shared/events` 那边只接收这个值对象，
不 import 竞技领域（跨域写只能发事件，跨域只读由 api 层组合，见 `subscription_routes`）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.competition.domain.models import (
    CONTEST_LOCKED_PHASES,
    ContestStatus,
    EntryStatus,
    contest_phase,
)
from app.competition.domain.subscription import CONTEST_SUBSCRIPTION_EVENTS
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.models import ContestEntry as EntryRow
from app.shared.kernel.time import now_cn, trade_date_of


@dataclass(frozen=True, slots=True)
class ContestSubscriptionLock:
    """一条「赛期内必订」记录：比赛 + 相位 + 锁住的类型。"""

    contest_id: int
    contest: str
    phase: str
    event_types: tuple[str, ...] = CONTEST_SUBSCRIPTION_EVENTS

    def to_detail(self) -> dict[str, object]:
        # 键名与 `trading.application.contest_gate.contest_binding_lock` 保持一致：
        # 前端对「比赛相位」只认 `contest_phase` 一个名字。
        return {
            "contest_id": self.contest_id,
            "contest": self.contest,
            "contest_phase": self.phase,
            "event_types": list(self.event_types),
        }


async def live_contest_subscription_locks(
    session: AsyncSession,
    agent_id: UUID,
    *,
    today: date | None = None,
) -> list[ContestSubscriptionLock]:
    """该 agent 当前赛期内必订的比赛（无 active 报名 / 已赛完返回空列表）。

    只认 `active`：审批中的报名还没有比赛账户、也还没扣费，退订不算违约；
    已退赛 / 已淘汰 / 已结算的报名同样不加锁——赛后订阅保留但可以自行取消
    （item 378 的选择：不自动删订阅行，删了会连用户自己加的那条一起删掉，
    而且 `wake_policy` 没有「谁加的」记录）。
    """
    day = today or trade_date_of(now_cn())
    rows = (
        await session.execute(
            select(
                EntryRow.contest_id,
                ContestRow.name,
                ContestRow.status,
                ContestRow.start_date,
                ContestRow.end_date,
                ContestRow.settled_at,
            )
            .join(ContestRow, ContestRow.id == EntryRow.contest_id)
            .where(
                EntryRow.agent_id == agent_id,
                EntryRow.status == EntryStatus.ACTIVE.value,
            )
            .order_by(EntryRow.contest_id)
        )
    ).all()

    locks: list[ContestSubscriptionLock] = []
    for row in rows:
        phase = contest_phase(
            ContestStatus(row.status),
            row.start_date,
            row.end_date,
            row.settled_at,
            day,
        )
        if phase not in CONTEST_LOCKED_PHASES:
            continue
        locks.append(
            ContestSubscriptionLock(
                contest_id=int(row.contest_id),
                contest=str(row.name),
                phase=phase.value,
            )
        )
    return locks
