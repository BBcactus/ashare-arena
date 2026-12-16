"""Transactional membership and per-event acknowledgements for one listener attempt."""

import json
from dataclasses import dataclass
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
    repoint_event_delivery,
    repoint_wake_delivery,
    sync_wake_status,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn

#: 一个逻辑批次最多带多少条成员（服务端权威上限，含根事件）。超出的成员在冻结前
#: 就被移到新的排队批次（真实续批），本轮收尾后下一次认领再合并成下一批；不拆开
#: 2–5 条的常规场景。listener 侧另有一份 prompt 上下文预算
#: （`market_bulletin.BATCH_CONTEXT_MAX_CHARS`）：成员数达标不等于正文一定放得下，
#: 超渲染预算的部分在 prompt 里只列 event_id，由 `event_list(event_ids=...)` 取详情。
MAX_BATCH_MEMBERS = 32

#: 一个批次正文的字符预算（紧凑 JSON，与 `payload_chars` 同口径）。根事件、批里
#: 已有成员、候选自带的成员**共用一个**预算：超过预算的成员留在队列里作为下一批
#: （真实续批），而不是塞进 prompt 后只显示 ID。单个事件自身就超预算时照常单独成批，
#: 详情走 `event_list(event_ids=...)`。
MAX_BATCH_PAYLOAD_CHARS = 10_000


def compatible(event: Event) -> bool:
    # Human requests, room threads, schedules and P0s have their own execution contracts.
    return (
        event.severity > 0
        and event.origin in {"scheduler", "rule"}
        and not event.payload.get("room_id")
        and event.type.startswith(("market.", "trading.", "risk."))
    )


@dataclass(frozen=True)
class BatchUsage:
    """一个批次的实际成员快照：成员事件 ID → payload（含根事件）。

    成员数、正文预算都从这一份快照算，保证「根、已有成员、候选自带成员」同一口径。
    """

    payloads: dict[int, dict]

    @property
    def member_ids(self) -> set[int]:
        return set(self.payloads)

    @property
    def payload_chars(self) -> int:
        """与 `MAX_BATCH_PAYLOAD_CHARS` 同口径的正文占用。"""
        return sum(payload_chars(payload) for payload in self.payloads.values())


async def batch_usage(
    session: AsyncSession, *, wake_id: int, root_event_id: int
) -> BatchUsage:
    """按实际成员算一个批次的占用；根事件即使还没进成员表也算一条。

    根事件在 `insert(Member)` 落表之前查不到成员行，只统计成员就会把
    「根 + 32 个候选」这种批算少一格（review 指出的正是这类少算）。
    """
    payloads = dict((await _member_payloads(session, [wake_id])).get(wake_id) or {})
    if root_event_id not in payloads:
        event = await session.get(Event, root_event_id)
        payloads[root_event_id] = (event.payload if event is not None else None) or {}
    return BatchUsage(payloads)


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


async def _member_payloads(
    session: AsyncSession, wake_ids: list[int]
) -> dict[int, dict[int, dict]]:
    """按 wake 取回已有成员的 payload；成员数/预算都以这份实际快照为准。"""
    if not wake_ids:
        return {}
    rows = (
        await session.execute(
            select(Member.wake_id, Member.event_id, Event.payload)
            .join(Event, Event.id == Member.event_id)
            .where(Member.wake_id.in_(wake_ids))
        )
    ).all()
    out: dict[int, dict[int, dict]] = {wake_id: {} for wake_id in wake_ids}
    for wake_id, event_id, payload in rows:
        out.setdefault(wake_id, {})[event_id] = payload or {}
    return out


async def _split_overflow(
    session: AsyncSession, root: WakeQueue, usage: BatchUsage
) -> BatchUsage:
    """把未领取的超限批次收敛回上限内：超出的成员移到新的排队批次（真实续批）。

    只在 `freeze_members` 的「从未被认领」路径上调用，所以不会动正在租约里执行的
    run 的成员。根事件永远留在本批（它是本轮 run 的归属，也是 run_id 的来源），其余
    成员按事件 ID（= 入库顺序）保留到装得下为止；装不下的（含单条就超预算的大
    payload）成为下一批的根，下一轮单独前进，prompt 里也能按 ID 取详情。
    不截断、不丢成员、不提前写回执。
    """
    members = usage.payloads
    keep = [root.event_id]
    used = payload_chars(members.get(root.event_id, {}))
    tail: list[int] = []
    for event_id in sorted(members):
        if event_id == root.event_id:
            continue
        cost = payload_chars(members[event_id])
        if tail or len(keep) >= MAX_BATCH_MEMBERS or used + cost > MAX_BATCH_PAYLOAD_CHARS:
            tail.append(event_id)
            continue
        keep.append(event_id)
        used += cost
    if not tail:
        return usage
    wake_id = await session.scalar(
        insert(WakeQueue)
        .values(
            event_id=tail[0],
            agent_id=root.agent_id,
            priority=root.priority,
            status="queued",
            attempts=0,
            run_after=root.run_after,
            item_receipts=True,
        )
        .on_conflict_do_nothing(index_elements=[WakeQueue.event_id, WakeQueue.agent_id])
        .returning(WakeQueue.id)
    )
    if wake_id is None:
        # 尾部事件已经有自己的唤醒行（发布侧已入队）：成员不能悬空，整批保持原样，
        # 交给 prompt 的渲染预算按 ID 展开（`event_list(event_ids=...)` 取详情）。
        return usage
    await session.execute(
        update(Member)
        .where(Member.wake_id == root.id, Member.event_id.in_(tail))
        .values(wake_id=wake_id)
    )
    # 成员还在同一份投递账本里，只是 join key 换成了续批的根唤醒；不重指的话本批
    # 收尾会把还没送出去的成员一起标成 acked（账本上等于丢事件）。
    await repoint_event_delivery(session, event_ids=tail, wake_id=wake_id)
    await session.flush()
    return BatchUsage({event_id: members[event_id] for event_id in keep})


async def freeze_members(session: AsyncSession, wake_id: int, now: datetime) -> bool:
    """Called under the per-agent claim lock. Only absorb never-claimed, ready wakes."""
    root = await session.get(WakeQueue, wake_id)
    assert root is not None
    anchor = await session.get(Event, root.event_id)
    if root.attempts or root.claimed_at is not None or not anchor or not compatible(anchor):
        return True
    # 目标批次可能已经是一个资讯批（`append_to_news_batch` 静默期没有上限地累积）：
    # 冻结前先按**实际成员**收敛到成员上限与正文预算内，超出的成员真实续批。
    # 同理，下面的候选也可能自带成员（一个 queued 资讯批），合入时要把它们一起算进来，
    # 否则「根 + 1」会突破 MAX_BATCH_MEMBERS，prompt 里也被悄悄截掉。
    usage = await batch_usage(session, wake_id=root.id, root_event_id=root.event_id)
    if (
        len(usage.payloads) > MAX_BATCH_MEMBERS
        or usage.payload_chars > MAX_BATCH_PAYLOAD_CHARS
    ):
        usage = await _split_overflow(session, root, usage)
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
    member_ids = set(usage.payloads)
    used_chars = usage.payload_chars
    # 候选批次自带的成员（queued 资讯批）也要算进成员数、payload 预算；先一次查回，
    # 避免循环里逐候选查库。
    candidate_ids = [candidate.id for candidate, _ in candidates if candidate.id != root.id]
    candidate_payloads = await _member_payloads(session, candidate_ids) if candidate_ids else {}
    for candidate, event in candidates:
        if not (
            compatible(event)
            and event.payload.get("account_id") == anchor.payload.get("account_id")
        ):
            continue
        if event.id in member_ids:
            continue
        cand_members = dict(candidate_payloads.get(candidate.id) or {})
        cand_members.setdefault(event.id, event.payload)
        new_ids = set(cand_members) - member_ids
        cost = sum(payload_chars(cand_members[event_id]) for event_id in new_ids)
        if used_chars + cost > MAX_BATCH_PAYLOAD_CHARS:
            # 超预算的候选保持 queued：本轮结束后下一次认领再合并（真实续批）。
            break
        if len(member_ids) + len(new_ids) > MAX_BATCH_MEMBERS:
            # 超上限的候选保持 queued：本轮结束后下一次认领再合并（续批）。
            break
        roots[candidate.id] = candidate
        member_ids |= new_ids
        used_chars += cost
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


def payload_chars(payload: object) -> int:
    try:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return 0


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
