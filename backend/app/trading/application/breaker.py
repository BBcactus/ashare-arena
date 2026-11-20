"""熔断用例：置位 / 查询 / 人工解除 / 盘中巡检扫账户。

`docs/risk-control.md` §三 要求单日亏损「触及即熔断」，§五 把熔断定为「事故态，人工可解」。
两条入口都会置位：

1. **下单链路**（`place_order`）：本单触发日亏损越权时立刻置位 + 拒单，事件与拒单审计同事务落库；
2. **盘中巡检**（`PulseEngine` 每轮调用 `scan_daily_loss`）：账户没下单也会按行情重估权益，
   亏到线就置位并 P0 唤醒 agent（否则 agent 只能靠自己察觉）。

置位是幂等的（账户 × 交易日 × 种类唯一），事件 dedupe `dailyloss:{agent}:{day}`——
一天只吵一次。解除只能人工（`clear_breaker`），跨日自动失效（`Breaker.is_active`）。
"""
from __future__ import annotations

from datetime import date, datetime

from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.domain.breaker import Breaker, BreakerKind, loss_ratio
from app.trading.domain.mandate import (
    AgentProfile,
    EquitySnapshot,
    MandateLimits,
    equity_snapshot,
)
from app.trading.domain.models import Account
from app.trading.domain.ports import AgentProfilePort, TradingRepository

#: 事件类型（`docs/event-catalog.md` risk 段，P0）
EVENT_DAILY_LOSS = "risk.daily_loss_limit"


def daily_loss_event(breaker: Breaker, *, as_of: datetime) -> NewEvent:
    return NewEvent(
        type=EVENT_DAILY_LOSS,
        subject_type="agent",
        subject_id=str(breaker.agent_id or breaker.principal_id),
        payload={
            "agent_id": breaker.agent_id,
            "principal_id": breaker.principal_id,
            "account_id": breaker.account_id,
            "day": breaker.day.isoformat(),
            "loss_pct": str(breaker.loss_pct),
            "limit_pct": str(breaker.limit_pct),
            "equity": str(breaker.equity),
            "day_start_equity": str(breaker.day_start_equity),
            "hint": "当日已熔断：只能平仓，不能开新仓；需人工解除",
        },
        dedupe_key=f"dailyloss:{breaker.agent_key}:{breaker.day.isoformat()}",
        origin="rule",
        as_of=as_of,
    )


async def trip_daily_loss(
    repo: TradingRepository,
    *,
    account: Account,
    snapshot: EquitySnapshot,
    limits: MandateLimits,
    today: date,
    now: datetime,
    agent_id: int | None = None,
    note: str = "",
) -> Breaker | None:
    """亏到线就置位并投 P0 事件；没到线返回 `None`，已置位返回既有记录（不重复投）。"""
    start = account.day_start_equity
    if start is None or start <= 0 or not snapshot.priced:
        return None
    if (start - snapshot.equity) / start < limits.max_daily_loss_pct:
        return None

    existing = await repo.get_breaker(account.id, today)
    if existing is not None:
        return existing

    breaker = Breaker(
        kind=BreakerKind.DAILY_LOSS,
        account_id=account.id or 0,
        principal_id=account.principal_id,
        agent_id=agent_id,
        day=today,
        loss_pct=loss_ratio(start, snapshot.equity),
        limit_pct=limits.max_daily_loss_pct,
        equity=snapshot.equity,
        day_start_equity=start,
        triggered_at=now,
        note=note,
    )
    saved = await repo.add_breaker(breaker)
    await repo.emit(daily_loss_event(saved, as_of=now))
    return saved


async def active_breaker(
    repo: TradingRepository, account_id: int, today: date
) -> Breaker | None:
    """当日仍生效的熔断（跨日自动失效，解除后不再返回）。"""
    breaker = await repo.get_breaker(account_id, today)
    if breaker is None or not breaker.is_active(today):
        return None
    return breaker


async def scan_daily_loss(
    repo: TradingRepository,
    profiles: AgentProfilePort | None,
    *,
    default_limits: MandateLimits,
    now: datetime | None = None,
) -> dict[str, object]:
    """巡检所有账户：重估权益 → 亏到线就置位（P0 事件一天只投一次）。

    阈值取该 agent 的 mandate；查不到 agent（孤儿账户）用平台默认阈值并记 gap。
    """
    at = now or now_cn()
    today = trade_date_of(at)
    tripped: list[dict[str, object]] = []
    already = 0
    gaps: list[str] = []
    skipped: list[int] = []

    for account in await repo.list_accounts():
        if account.day_start_equity is None or account.day_start_equity <= 0:
            skipped.append(account.id or 0)
            continue
        positions = await repo.list_positions(account.id or 0)
        snapshot = equity_snapshot(account.cash, positions)
        if not snapshot.priced:
            gaps.append(f"account:{account.id}.quote.missing")
            continue

        # 阈值按 agent：账户上有绑定就逐个用各自 mandate；孤儿账户退回 principal 口径
        bindings = await repo.list_bindings_by_account(account.id or 0)
        candidates: list[tuple[int | None, MandateLimits]] = []
        if bindings:
            for binding in bindings:
                profile: AgentProfile | None = None
                if profiles is not None:
                    profile = await profiles.profile_of_agent(binding.agent_id)
                    if profile is None:
                        # fail-closed：绑定指向的 agent 档案缺失，不给默认阈值开口子
                        gaps.append(f"agent:{binding.agent_id}.profile.missing")
                        continue
                candidates.append(
                    (
                        binding.agent_id,
                        profile.limits if profile is not None else default_limits,
                    )
                )
        else:
            profile = None
            if profiles is not None:
                profile = await profiles.profile_of_principal(account.principal_id)
                if profile is None:
                    gaps.append(f"principal:{account.principal_id}.agent.missing")
            candidates.append(
                (
                    profile.agent_id if profile is not None else None,
                    profile.limits if profile is not None else default_limits,
                )
            )

        loss = loss_ratio(account.day_start_equity, snapshot.equity)
        breaching = [
            (agent_id, limits)
            for agent_id, limits in candidates
            if loss >= limits.max_daily_loss_pct
        ]
        if not breaching:
            continue
        # 归因确定化：取阈值最紧的 agent（并列取 agent_id 小者）
        trigger_agent, trigger_limits = min(
            breaching, key=lambda pair: (pair[1].max_daily_loss_pct, pair[0] or 0)
        )
        existing = await repo.get_breaker(account.id or 0, today)
        breaker = await trip_daily_loss(
            repo,
            account=account,
            snapshot=snapshot,
            limits=trigger_limits,
            today=today,
            now=at,
            agent_id=trigger_agent,
            note=f"盘中巡检置位（触发 agent={trigger_agent}）",
        )
        if breaker is not None and existing is not None:
            already += 1
        elif breaker is not None:
            tripped.append(
                {
                    "breaker_id": breaker.id,
                    "account_id": breaker.account_id,
                    "agent_id": breaker.agent_id,
                    "loss_pct": str(breaker.loss_pct),
                }
            )

    if skipped:
        gaps.append(f"{len(skipped)} 个账户当日无基准权益（未到 09:20 或从未买入）")

    return {
        "date": today.isoformat(),
        "tripped": len(tripped),
        "already": already,
        "items": tripped,
        "gaps": gaps,
    }


async def clear_breaker(
    repo: TradingRepository, breaker_id: int, *, by: str, note: str = "", now: datetime | None = None
) -> Breaker:
    """人工解除（owner 通道）：留痕 `cleared_by/cleared_at`，不删行。"""
    return await repo.clear_breaker(
        breaker_id, by=by, now=now or now_cn(), note=note
    )
