"""Transactional membership and per-event acknowledgements for one listener attempt."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.domain.market_feed import MARKET_FEED, feed_settings, same_window, slot_due
from app.shared.events.infrastructure.models import Event, RunRecord, WakePolicy, WakeQueue
from app.shared.events.infrastructure.models import NewsBatchEvent as Member
from app.shared.events.infrastructure.wake_delivery import (
    repoint_wake_delivery,
    sync_wake_status,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn

#: 一个逻辑批次最多带多少条成员（服务端权威上限，含根事件）。超出的留在队列里：
#: 本轮收尾后下一次认领再合并成下一批（明确续批），不拆开 2–5 条的常规场景。
#: listener 侧另有一份上下文预算（`market_bulletin.BATCH_CONTEXT_MAX_CHARS`），
#: 两处一起保证超大批次不会把 prompt 撑爆或吞掉成员。
MAX_BATCH_MEMBERS = 32


def compatible(event: Event) -> bool:
    # Human requests, room threads, schedules and P0s have their own execution contracts.
    return (
        event.severity > 0
        and event.origin in {"scheduler", "rule"}
        and not event.payload.get("room_id")
        and event.type.startswith(("market.", "trading.", "risk."))
    )


async def expire_quotes(session: AsyncSession, agent_id: UUID, now: datetime) -> None:
    rows = (
        await session.execute(
            select(Member, Event.as_of)
            .join(Event, Event.id == Member.event_id)
            .join(WakeQueue, WakeQueue.id == Member.wake_id)
            .where(
                Member.agent_id == agent_id,
                Event.type == MARKET_FEED,
                Member.outcome.is_(None),
                WakeQueue.status == "queued",
            )
            .with_for_update(of=WakeQueue)
        )
    ).all()
    if not rows:
        return
    on = await session.scalar(
        select(WakePolicy.subscribe_on).where(WakePolicy.agent_id == agent_id)
    )
    affected = set()
    for member, slot in rows:
        if MARKET_FEED not in (on or []) or not same_window(slot, now):
            member.outcome = "expired"
            member.summary = "行情时段已结束或已退订"
            affected.add(member.wake_id)
    if affected:
        await session.flush()
        # 只有「整批再没有未收尾成员」的唤醒才落 skipped；仍有在途成员的保持 queued。
        skipped = set(
            (
                await session.execute(
                    update(WakeQueue)
                    .where(
                        WakeQueue.id.in_(affected),
                        ~select(Member.event_id)
                        .where(
                            Member.wake_id == WakeQueue.id, Member.outcome.is_(None)
                        )
                        .exists(),
                    )
                    .values(status="skipped")
                    .returning(WakeQueue.id)
                )
            ).scalars()
        )
        # 过期的行情唤醒没有 agent 回执，账本如实记 skipped（item 425）。
        if skipped:
            await sync_wake_status(
                session, wake_ids=sorted(skipped), status="skipped", now=now
            )


async def freeze_members(session: AsyncSession, wake_id: int, now: datetime) -> bool:
    """Called under the per-agent claim lock. Only absorb never-claimed, ready wakes."""
    root = await session.get(WakeQueue, wake_id)
    assert root is not None
    anchor = await session.get(Event, root.event_id)
    if root.attempts or root.claimed_at is not None or not anchor or not compatible(anchor):
        return True
    existing_ids = set(
        await session.scalars(select(Member.event_id).where(Member.wake_id == root.id))
    )
    # Only combine notifications with the same account scope. All candidates have held access.
    candidates = (
        await session.execute(
            select(WakeQueue, Event)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(
                WakeQueue.agent_id == root.agent_id,
                WakeQueue.status == "queued",
                WakeQueue.attempts == 0,
                WakeQueue.claimed_at.is_(None),
                WakeQueue.run_after <= now,
                Event.severity > 0,
                Event.origin.in_(("scheduler", "rule")),
                func.split_part(Event.type, ".", 1).in_(("market", "trading", "risk")),
            )
            # 队列刻度越大越急（`domain/priority.py`）：先合并最急的那些候选
            .order_by(WakeQueue.priority.desc(), WakeQueue.created_at, WakeQueue.id)
            .limit(MAX_BATCH_MEMBERS + 1)
            .with_for_update(of=WakeQueue)
        )
    ).all()
    roots = {root.id: root}
    member_ids = set(existing_ids) | {root.event_id}
    for candidate, event in candidates:
        if not (
            compatible(event)
            and event.payload.get("account_id") == anchor.payload.get("account_id")
        ):
            continue
        if event.id in member_ids:
            continue
        if len(member_ids) >= MAX_BATCH_MEMBERS:
            # 超上限的候选保持 queued：本轮结束后下一次认领再合并（续批）。
            break
        roots[candidate.id] = candidate
        member_ids.add(event.id)
    # Scheduler and news timers are independent. Briefly wait for the matching slot,
    # but proceed with news if the market collector is unavailable.
    if anchor.type == "market.news_flash" and root.run_after and not root.item_receipts:
        due = to_cn(root.run_after)
        if (
            0 <= (now - due).total_seconds() < 40
            and is_trading_day(due.date())
            and not any(
                e.type == MARKET_FEED
                and to_cn(e.as_of).replace(second=0, microsecond=0)
                == due.replace(second=0, microsecond=0)
                for _, e in candidates
            )
        ):
            policy = await session.get(WakePolicy, root.agent_id)
            if policy and MARKET_FEED in policy.subscribe_on:
                config = feed_settings(policy.budget)
                if slot_due(due, config["minutes"]) and set(config["modules"]) - {"news"}:
                    return False
    if len(roots) == 1 and anchor.type not in (MARKET_FEED, "market.news_flash"):
        return True
    # Move all newsletter members first. Insert singleton anchors only when absent.
    others = set(roots) - {root.id}
    if others:
        await session.execute(
            update(Member).where(Member.wake_id.in_(others)).values(wake_id=root.id)
        )
    await session.execute(
        insert(Member)
        .values(
            [
                {"agent_id": root.agent_id, "event_id": w.event_id, "wake_id": root.id}
                for w in roots.values()
            ]
        )
        .on_conflict_do_nothing()
    )
    if others:
        await session.execute(delete(WakeQueue).where(WakeQueue.id.in_(others)))
        # 被合并的唤醒行会被删，账本行不能跟着丢：把 join key 挪到根唤醒（item 425）。
        await repoint_wake_delivery(
            session, from_wake_ids=sorted(others), wake_id=root.id
        )
    root.item_receipts = True
    await session.flush()
    return True


def aggregate(outcomes: list[str]) -> str:
    values = set(outcomes) - {"expired"}
    if "partial" in values or ("blocked" in values and len(values) > 1):
        return "partial"
    if "blocked" in values:
        return "blocked"
    return "acted" if "acted" in values else "noop"


async def record_results(
    session: AsyncSession, wake: WakeQueue, run_id: int | None, results: list[dict]
):
    run = await session.scalar(
        select(RunRecord)
        .where(RunRecord.agent_id == wake.agent_id, RunRecord.session_id == f"wake:{wake.id}")
        .order_by(RunRecord.id.desc())
        .limit(1)
        .with_for_update()
    )
    if run is None or run_id != run.id or (run.state != "running" and wake.status != "done"):
        raise InvalidArgument("此回执的运行编号已失效")
    members = list(
        await session.scalars(
            select(Member)
            .where(Member.wake_id == wake.id)
            .order_by(Member.event_id)
            .with_for_update()
        )
    )
    by_id = {m.event_id: m for m in members}
    seen = set()
    for item in results:
        eid = item["event_id"]
        if eid in seen or eid not in by_id:
            raise InvalidArgument("回执含重复或不属于本批的事件编号")
        seen.add(eid)
        member = by_id[eid]
        if member.outcome and (
            member.outcome != item["outcome"] or member.summary != item["summary"]
        ):
            raise InvalidArgument("已确认的事件不能改写结果")
        member.outcome, member.summary = item["outcome"], item["summary"]
    await session.flush()
    missing = [m.event_id for m in members if not m.outcome]
    notices = [
        m.summary or f"事件 #{m.event_id} 处理受阻"
        for m in members
        if m.outcome in {"blocked", "partial"} or (m.outcome == "acted" and m.summary)
    ]
    summaries = list(dict.fromkeys(notices))
    return (
        missing,
        aggregate([m.outcome for m in members if m.outcome]),
        "\n".join(summaries)[:4000],
    )
