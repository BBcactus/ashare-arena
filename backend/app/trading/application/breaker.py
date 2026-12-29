"""熔断用例：置位 / 查询 / 人工解除 / 盘中巡检扫账户。

`docs/risk-control.md` §三 要求单日亏损「触及即熔断」，§五 把熔断定为「事故态，人工可解」。
两条入口都会置位：

1. **下单链路**（`place_order`）：本单触发日亏损越权时立刻置位 + 拒单，事件与拒单审计同事务落库；
2. **盘中巡检**（`PulseEngine` 每轮调用 `scan_daily_loss`）：账户没下单也会按行情重估权益，
   亏到线就置位并 P0 唤醒 agent（否则 agent 只能靠自己察觉）。

置位是幂等的（账户 × 交易日 × 种类唯一），事件 dedupe `dailyloss:{account}:{day}`——
同一账户一天只吵一次。**熔断从判定到通知都是账户级**：一个账户出事不连坐 agent 的
其它账户（item 385 前的 dedupe 用 agent 键，第二个账户会被静默吞掉，且通知只印 agent 名）。
解除只能人工（`clear_breaker`），跨日自动失效（`Breaker.is_active`）。

巡检/下单都会先确认「基准是今天的」「权益为正」，否则不判亏损：
- 已归档账户不再参与巡检（归档时余额可能已被清零，旧基准会把 0 权益算成 -100%）；
- `day_start_date != today` 视为没有当日基准（09:20 未跑 / 写基准失败）；
- `equity <= 0` 不是「亏了 100%」，是「无法计算」——记 gap，不置位。
"""
from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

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


def daily_loss_event(
    breaker: Breaker, *, as_of: datetime, account_name: str | None = None
) -> NewEvent:
    """P0 事件：主体仍是 agent（可见性/唤醒按 agent 投递，`events/domain/visibility.py`
    会把 `subject_type="agent"` 的他人事件隐藏掉），但载荷与文案按**账户**说清楚。

    `account_id` 一直是载荷字段；item 385 起补 `account_name`，并把 dedupe 从 agent
    改为账户——否则同一 agent 的第二个账户熔断会被当成重复事件吞掉。
    """
    return NewEvent(
        type=EVENT_DAILY_LOSS,
        subject_type="agent",
        subject_id=str(breaker.agent_id or breaker.principal_id),
        payload={
            "agent_id": breaker.agent_id,
            "principal_id": breaker.principal_id,
            "account_id": breaker.account_id,
            "account_name": account_name,
            "day": breaker.day.isoformat(),
            "loss_pct": str(breaker.loss_pct),
            "limit_pct": str(breaker.limit_pct),
            "equity": str(breaker.equity),
            "day_start_equity": str(breaker.day_start_equity),
            "hint": (
                "该账户当日已熔断：只能平仓，不能开新仓；在「我的·账户」页可自助解除"
                "（权益仍低于阈值时，开仓仍会被当日亏损 mandate 拦下）"
            ),
        },
        dedupe_key=f"dailyloss:{breaker.account_id}:{breaker.day.isoformat()}",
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
    agent_id: UUID | None = None,
    note: str = "",
) -> Breaker | None:
    """亏到线就置位并投 P0 事件；没到线返回 `None`，已置位返回既有记录（不重复投）。

    三道「无法计算」短路，任何一条都不置位：没有**当日**基准（含基准过期）、估值不可信、
    权益非正（零权益被当成 -100% 亏损是 item 385 的另一条误判成因）。
    """
    start = account.day_start_equity
    if start is None or start <= 0 or account.day_start_date != today:
        return None
    if not snapshot.priced or snapshot.equity <= 0:
        return None
    if (start - snapshot.equity) / start < limits.max_daily_loss_pct:
        return None

    existing = await repo.get_breaker(account.id, today)
    if existing is not None:
        return existing

    breaker = Breaker(
        kind=BreakerKind.DAILY_LOSS,
        account_id=account.id,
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
    await repo.emit(daily_loss_event(saved, as_of=now, account_name=account.name))
    return saved


async def active_breaker(
    repo: TradingRepository, account_id: UUID, today: date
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

    巡检的账户范围（item 385）：**已归档账户不参与**。归档时余额可能已被清零，而旧基准
    还停在归档前（09:20 对 `equity<=0` 只记 gap 不写新基准），照旧计算就是「0 权益 vs
    99000 基准 = 亏 100%」，每天开盘都被误熔断一次。基准不是今天的账户同样跳过。
    """
    at = now or now_cn()
    today = trade_date_of(at)
    tripped: list[dict[str, object]] = []
    already = 0
    gaps: list[str] = []
    skipped: list[int] = []
    archived = 0

    for account in await repo.list_accounts():
        if account.archived:
            archived += 1
            continue
        if account.day_start_equity is None or account.day_start_equity <= 0:
            skipped.append(account.id)
            continue
        if account.day_start_date != today:
            # 基准过期 ≠ 当日亏损：09:20 没跑成 / 账户当天才有钱，先记 gap 等基准刷新
            gaps.append(f"account:{account.id}.baseline.stale")
            continue
        positions = await repo.list_positions(account.id)
        snapshot = equity_snapshot(account.cash, positions)
        if not snapshot.priced:
            gaps.append(f"account:{account.id}.quote.missing")
            continue
        if snapshot.equity <= 0:
            # 零权益是「无法计算」，不是亏 100%（清零/刚建户/资金刚划走）
            gaps.append(f"account:{account.id}.equity.not_positive")
            continue

        # 阈值按 agent：账户上有绑定就逐个用各自 mandate；孤儿账户退回 principal 口径
        bindings = await repo.list_bindings_by_account(account.id)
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
        existing = await repo.get_breaker(account.id, today)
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

    if archived:
        gaps.append(f"{archived} 个已归档账户未参与巡检")
    if skipped:
        gaps.append(f"{len(skipped)} 个账户当日无基准权益（未到 09:20 或从未买入）")

    return {
        "date": today.isoformat(),
        "tripped": len(tripped),
        "already": already,
        "archived": archived,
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
