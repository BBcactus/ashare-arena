"""`EventStorePort` 的 PostgreSQL 实现（事件中枢）。

只做「领域对象 ↔ ORM 行」搬运与并发原语，不写业务判断：
- 幂等：`event.dedupe_key` unique + `ON CONFLICT DO NOTHING RETURNING`，
  冲突时回查已存在行（at-least-once 投递，重复发布不重复入队）；
- 认领：`FOR UPDATE SKIP LOCKED`，多 worker 并发不重复投递；
- 事务边界由调用方控制（`commit()`）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    case,
    column,
    delete,
    exists,
    func,
    or_,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.budget import billed
from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.liveness import RUN_LIVENESS_CAPABILITY
from app.shared.events.domain.models import (
    DeliveryItem,
    DeliveryRecord,
    EventRecord,
    NewDelivery,
    NewEvent,
    RunRecord,
    RunState,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.events.domain.quiet_backlog import (
    QUIET_BACKLOG_EXCLUDED_TYPES,
    QuietBacklog,
    QuietBacklogItem,
    backlog_item,
)
from app.shared.events.domain.quiet_news import (
    QUIET_HOURS_SKIP_REASON,
    QuietNewsDigest,
    QuietNewsItem,
)
from app.shared.events.domain.render import first_sentence
from app.shared.events.domain.usage import TokenUsage, UsageSummary
from app.shared.events.domain.visibility import visible_to_agent
from app.shared.events.infrastructure.batch_delivery import (
    MAX_BATCH_MEMBERS,
    MAX_BATCH_PAYLOAD_CHARS,
    batch_usage,
    expire_quotes,
    freeze_members,
    payload_chars,
)
from app.shared.events.infrastructure.models import (
    Event,
    EventDelivery,
    NewsBatchEvent,
    SubscriptionSkip,
    WakePolicy,
    WakeQueue,
)
from app.shared.events.infrastructure.models import (
    RunRecord as RunRecordRow,
)
from app.shared.events.infrastructure.wake_delivery import (
    record_wake_delivery,
    sync_wake_status,
)
from app.shared.kernel.time import now_utc
from app.shared.kernel.trace import ensure_trace_id
from app.shared.kernel.uuid_values import uuid_strings


def _event(row: Event) -> EventRecord:
    return EventRecord(
        id=row.id,
        type=row.type,
        severity=int(row.severity),
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        payload=dict(row.payload or {}),
        dedupe_key=row.dedupe_key,
        origin=row.origin,
        trace_id=row.trace_id or "",
        as_of=row.as_of,
        created_at=row.created_at,
    )


def _quiet_news_item(row: Event) -> QuietNewsItem:
    """新闻事件行 → 摘要条目（标题缺失时退回摘要首句，`news_id` 认不出就留空）。"""
    payload = row.payload or {}
    title = str(payload.get("title") or "").strip()
    if not title:
        title = str(payload.get("summary") or "").strip()
    news_id: int | None = None
    raw_id = payload.get("news_id")
    try:
        if raw_id is not None:
            news_id = int(raw_id)
    except (TypeError, ValueError):
        news_id = None
    return QuietNewsItem(
        event_id=row.id,
        news_id=news_id,
        as_of=row.as_of,
        title=title,
        source=str(payload.get("source") or ""),
        severity=int(row.severity),
    )


def _policy(row: WakePolicy) -> WakePolicyRecord:
    on = row.subscribe_on
    return WakePolicyRecord(
        agent_id=row.agent_id,
        subscribe_on=list(on) if isinstance(on, list) else [],
        subscribe_where=dict(row.subscribe_where or {}),
        priority=int(row.priority),
        budget=dict(row.budget or {}),
    )


def _wake(row: WakeQueue) -> WakeItem:
    return WakeItem(
        id=row.id,
        agent_id=row.agent_id,
        event_id=row.event_id,
        priority=int(row.priority),
        status=row.status,
        attempts=int(row.attempts),
        run_after=row.run_after,
        claimed_at=row.claimed_at,
        item_receipts=row.item_receipts,
        created_at=row.created_at,
    )


def _delivery(row: EventDelivery) -> DeliveryRecord:
    return DeliveryRecord(
        id=row.id,
        event_id=row.event_id,
        consumer_kind=row.consumer_kind,
        consumer_id=row.consumer_id,
        mode=row.mode,
        status=row.status,
        payload=dict(row.payload or {}),
        attempts=int(row.attempts),
        gate=row.gate,
        external_ref=row.external_ref,
        last_error=row.last_error,
        wake_id=row.wake_id,
        run_id=row.run_id,
        delivered_at=row.delivered_at,
        claimed_at=row.claimed_at,
        consumed_at=row.consumed_at,
        acked_at=row.acked_at,
    )


def _run(row: RunRecordRow) -> RunRecord:
    return RunRecord(
        id=row.id,
        agent_id=row.agent_id,
        session_id=row.session_id,
        state=row.state,
        outcome=row.outcome,
        failure_reason=row.failure_reason,
        token_used=int(row.token_used),
        started_at=row.started_at,
        ended_at=row.ended_at,
        origin=row.origin or "",
        access=row.access or "held",
        last_heartbeat_at=row.last_heartbeat_at,
        token_measured=bool(row.token_measured),
        token_input=int(row.token_input or 0),
        token_output=int(row.token_output or 0),
        token_cache_read=int(row.token_cache_read or 0),
        token_cache_write=int(row.token_cache_write or 0),
        token_billed=int(row.token_billed or 0),
        token_live=int(row.token_live or 0),
        usage_source=row.usage_source or "",
        context_used=row.context_used,
        context_size=row.context_size,
        context_source=row.context_source,
        context_updated_at=row.context_updated_at,
        room_id=row.room_id,
        trigger_event_id=row.trigger_event_id,
    )


# `agent` 表归 identity 域：跨域刻意不加 FK，也不 import 对方的 ORM，
# 只按表名引用 id 列——孤儿判据的 SQL 留在事件中枢这一处。
_AGENT_IDS = table("agent", column("id"))

# 产出（笔记 / 计划 / 议程）归 agent 域：后台闭环视图要「这一轮时间窗内落了什么」，
# 同样只按表名只读，不把 agent 的 ORM 拖进 shared。列名与 `agent` 域的写入侧一致。
_AGENT_NOTES = table(
    "note",
    column("id"),
    column("agent_id"),
    column("subject"),
    column("claim"),
    column("created_at"),
)
_AGENT_PLANS = table(
    "plan",
    column("plan_id"),
    column("agent_id"),
    column("thesis"),
    column("created_at"),
)
_AGENT_AGENDA = table(
    "agenda_item",
    column("id"),
    column("agent_id"),
    column("question"),
    column("created_at"),
)

#: 产出标题里正文的截断长度（与 agent 域动态流同一口径，一行放得下）
_OUTPUT_TITLE_CHARS = 40


def _output_title(kind: str, value: str) -> str:
    text = " ".join((value or "").split())
    if len(text) > _OUTPUT_TITLE_CHARS:
        text = text[:_OUTPUT_TITLE_CHARS] + "…"
    return f"{kind} · {text}" if text else kind

# `bridge_channel` 同样归 identity 域：不 import 对方 ORM，只按表名引用。
# `(agent_id, kind)` **没有唯一约束**（`docs/agent-listener.md` §15.1 记过并发首次心跳
# 插出重复行），所以「最新一条 listener 通道」必须用 LATERAL + `ORDER BY id DESC LIMIT 1`
# 取；普通 JOIN 会让一个 run 变成多行，reaper 重复处理同一个 run。
_BRIDGE_CHANNEL = table(
    "bridge_channel",
    column("id"),
    column("agent_id"),
    column("kind"),
    column("capabilities"),
)

#: listener 自报「我会报活在跑的 run」的能力标记。老 listener 没这条，走硬上限。
_RUN_LIVENESS_CAPABILITY = text(f"""'["{RUN_LIVENESS_CAPABILITY}"]'::jsonb""")


def _latest_listener_channel() -> Any:
    """该 run 所属 agent 的最新 listener 通道（LATERAL 子查询，每个 run 算一行）。"""
    return (
        select(
            _BRIDGE_CHANNEL.c.agent_id,
            _BRIDGE_CHANNEL.c.capabilities,
        )
        .where(
            _BRIDGE_CHANNEL.c.agent_id == RunRecordRow.agent_id,
            _BRIDGE_CHANNEL.c.kind == "listener",
        )
        .order_by(_BRIDGE_CHANNEL.c.id.desc())
        .limit(1)
        .lateral("latest_listener_channel")
    )


def _orphan_where(model: Any, agent_column: Any) -> ColumnElement[bool]:
    """`NOT EXISTS (SELECT 1 FROM agent WHERE agent.id = <table>.agent_id)`。

    **不能只看软删**（`status='disabled'` 或未来的 `deleted_at`）：软删的 agent 行还在，
    它的唤醒仍可能被 listener 认领后自己发现「agent 已删」再走 `agent.deleted` 流程；
    只有行真的没了才是孤儿。

    `wake_queue` / `wake_policy` / `run_record` 共用这一份判据（见 `_ORPHAN_TABLES`）：
    三张表都挂在 agent 上，判据分叉就会出现「队列清了、订阅还在」的半清状态。
    `model` 只用于让调用点对齐「判据属于哪张表」，子查询本身只引用 `agent_column`。
    """
    return ~exists(select(_AGENT_IDS.c.id).where(_AGENT_IDS.c.id == agent_column))


# 挂在 agent 上、agent 行没了就该清的三张表。key 是脚本与自检里的表名口径。
_ORPHAN_TABLES: tuple[tuple[str, Any, Any], ...] = (
    ("wake_queue", WakeQueue, WakeQueue.agent_id),
    ("wake_policy", WakePolicy, WakePolicy.agent_id),
    ("run_record", RunRecordRow, RunRecordRow.agent_id),
)


def _batch_member_count() -> ColumnElement[int]:
    """批次里**实际**成员数的 SQL 版（含根事件，根事件不一定已在成员表里）。

    只用于「挑一只有空位的批次」这一层预筛；权威判定在 `batch_usage()`
    （同一口径：成员表 + 根事件，按事件 ID 去重），两者对同一行给出同一个数，
    不会出现「SQL 说还有空位、冻结时才发现超限」的分叉。
    """
    member_count = (
        select(func.count(NewsBatchEvent.event_id))
        .where(NewsBatchEvent.wake_id == WakeQueue.id)
        .correlate(WakeQueue)
        .scalar_subquery()
    )
    root_member = exists(
        select(NewsBatchEvent.event_id).where(
            NewsBatchEvent.wake_id == WakeQueue.id,
            NewsBatchEvent.event_id == WakeQueue.event_id,
        )
    )
    return member_count + case((root_member, 0), else_=1)


def _purge_agent_wakes_stmt(agent_id: UUID):
    """删该 agent 的全部唤醒项（所有状态：queued/claimed/running/done/dead）。"""
    return delete(WakeQueue).where(WakeQueue.agent_id == agent_id)


def _purge_agent_policy_stmt(agent_id: UUID):
    """删该 agent 的订阅声明（`wake_policy` 一个 agent 一行）。"""
    return delete(WakePolicy).where(WakePolicy.agent_id == agent_id)


def _purge_agent_runs_stmt(agent_id: UUID):
    """删该 agent 的唤醒运行账。"""
    return delete(RunRecordRow).where(RunRecordRow.agent_id == agent_id)


def _count_orphan_stmt(model: Any, agent_column: Any):
    """数一张表的孤儿行；判据与 `_purge_orphan_stmt` 同一个函数，测试可直接对 sqlite 跑。"""
    return select(func.count()).select_from(model).where(
        _orphan_where(model, agent_column)
    )


def _purge_orphan_stmt(model: Any, agent_column: Any):
    """删一张表的孤儿行。"""
    return delete(model).where(_orphan_where(model, agent_column))


def _admin_event_where(
    *,
    types: Sequence[str] | None = None,
    severities: Sequence[int] | None = None,
    agent_id: UUID | None = None,
    trace_id: str | None = None,
    dedupe_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> ColumnElement[bool] | None:
    """后台检索的 where（一个维度都没给就是 `None` = 全表）。

    `find_events` 的 count 与数据页共用它；`agent_id` 走 `wake_queue` 子查询
    （「投递给该 agent 的事件」），不对 `event` 表做 join，避免一条事件多行。
    """
    conditions: list[ColumnElement[bool]] = []
    if types:
        conditions.append(Event.type.in_(list(types)))
    if severities:
        conditions.append(Event.severity.in_(list(severities)))
    if agent_id is not None:
        conditions.append(
            Event.id.in_(
                select(WakeQueue.event_id).where(WakeQueue.agent_id == agent_id).union_all(
                    select(NewsBatchEvent.event_id).where(NewsBatchEvent.agent_id == agent_id)
                )
            )
        )
    if trace_id:
        conditions.append(Event.trace_id == trace_id)
    if dedupe_key:
        conditions.append(Event.dedupe_key == dedupe_key)
    if since:
        conditions.append(Event.created_at >= since)
    if until:
        conditions.append(Event.created_at <= until)
    if not conditions:
        return None
    return and_(*conditions)


def _reapable_runs_stmt(*, grace_before: datetime, hard_cap_before: datetime) -> Any:
    """存活判定的唯一判据。

    新 listener（channel 带 `run_liveness`）：`last_heartbeat_at` 早于 `grace_before`
    才收；老 listener 没有能力标记，`or_` 的第一个分支不成立，只走 `hard_cap_before`。
    心跳分支必须同时满足「能力标记」和「心跳过期」——只按时间会把正常长任务误杀，
    只看心跳会把老 listener 的 run 90 秒杀掉。

    `coalesce(last_heartbeat_at, started_at)`：认领后还没打上第一次心跳就死掉的
    listener，列是 NULL——直接比较会让这个 run 等到 6 小时硬上限才被收。缺失的心跳
    按 `started_at` 算，宽限期从开跑算起。
    """
    latest = _latest_listener_channel()
    return (
        select(RunRecordRow)
        .outerjoin(latest, latest.c.agent_id == RunRecordRow.agent_id)
        .where(
            RunRecordRow.state == "running",
            or_(
                and_(
                    latest.c.capabilities.op("@>")(_RUN_LIVENESS_CAPABILITY),
                    func.coalesce(
                        RunRecordRow.last_heartbeat_at, RunRecordRow.started_at
                    )
                    < grace_before,
                ),
                RunRecordRow.started_at < hard_cap_before,
            ),
        )
    )


class SqlEventStore:
    def __init__(self, session: AsyncSession, *, event_receipts: bool = False) -> None:
        self.session = session
        self.event_receipts = event_receipts

    async def commit(self) -> None:
        await self.session.commit()

    # ------------------------------------------------------------------ 事件

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        stmt = (
            pg_insert(Event)
            .values(
                type=event.type,
                severity=(
                    event.severity
                    if event.severity is not None
                    else severity_of(event.type)
                ),
                subject_type=event.subject_type,
                subject_id=event.subject_id,
                payload=uuid_strings(event.payload),
                dedupe_key=event.dedupe_key,
                origin=event.origin,
                # 审计要求「全程带 trace_id」（docs/observability.md）：没给就生成一个，
                # 不写 null（event.trace_id 是 NOT NULL）。
                trace_id=event.trace_id or ensure_trace_id(),
                as_of=event.as_of or now_utc(),
            )
            .on_conflict_do_nothing(index_elements=[Event.dedupe_key])
            .returning(Event)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is not None:
            return _event(row), True
        existing = await self.session.execute(
            select(Event).where(Event.dedupe_key == event.dedupe_key)
        )
        return _event(existing.scalar_one()), False

    async def get_event(self, event_id: int) -> EventRecord | None:
        row = await self.session.get(Event, event_id)
        return _event(row) if row is not None else None

    async def add_deliveries(self, items: Sequence[NewDelivery]) -> int:
        """写投递账本；唯一键冲突静默跳过（重放 / hook 重入都不产生重复行）。"""
        if not items:
            return 0
        now = now_utc()
        values = []
        for item in items:
            # 内部通道在规划时就走完生命周期：直接写终态 acked，不留给 dispatcher 再推。
            terminal = item.status == "acked"
            values.append(
                {
                    "event_id": item.event_id,
                    "consumer_kind": item.consumer_kind,
                    "consumer_id": item.consumer_id,
                    "mode": item.mode,
                    "pattern": item.pattern,
                    "gate": item.gate,
                    "status": item.status,
                    "outcome": item.outcome,
                    "payload": uuid_strings(item.payload),
                    "attempts": item.attempts,
                    "max_attempts": item.max_attempts,
                    "external_ref": item.external_ref,
                    "wake_id": item.wake_id,
                    "run_id": item.run_id,
                    "delivered_at": now,
                    "consumed_at": now if terminal else None,
                    "acked_at": now if terminal else None,
                }
            )
        stmt = (
            pg_insert(EventDelivery)
            .values(values)
            .on_conflict_do_nothing(
                index_elements=[
                    EventDelivery.event_id,
                    EventDelivery.consumer_kind,
                    EventDelivery.consumer_id,
                    EventDelivery.mode,
                ]
            )
            .returning(EventDelivery.id)
        )
        result = await self.session.execute(stmt)
        return len(result.all())

    async def claim_deliveries(
        self,
        *,
        kinds: Sequence[str],
        now: datetime,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[DeliveryItem]:
        """认领待投递行：同一条 UPDATE 里置 claimed + 续租 + attempts+1。

        可认领的三种行与设计 §4.5 一致：
        - `delivered`（刚规划，还没发过）；
        - `failed` 且退避到点（`next_attempt_at` 非空且 <= now；终态行为空，永不重试）；
        - `claimed` 且租约过期（dispatcher 发到一半崩了，不能永远占着）。
        """
        if not kinds or limit <= 0:
            return []
        due = or_(
            and_(
                EventDelivery.status == "delivered",
                or_(
                    EventDelivery.next_attempt_at.is_(None),
                    EventDelivery.next_attempt_at <= now,
                ),
            ),
            and_(
                EventDelivery.status == "failed",
                EventDelivery.next_attempt_at.is_not(None),
                EventDelivery.next_attempt_at <= now,
            ),
            and_(
                EventDelivery.status == "claimed",
                or_(EventDelivery.lease_until.is_(None), EventDelivery.lease_until < now),
            ),
        )
        pick = (
            select(EventDelivery.id)
            .where(EventDelivery.consumer_kind.in_(list(kinds)), due)
            .order_by(EventDelivery.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        ids = list((await self.session.execute(pick)).scalars())
        if not ids:
            return []
        claim = (
            update(EventDelivery)
            .where(EventDelivery.id.in_(ids))
            .values(
                status="claimed",
                claimed_at=now,
                lease_until=now + timedelta(seconds=lease_seconds),
                attempts=EventDelivery.attempts + 1,
                updated_at=now,
            )
            .returning(
                EventDelivery.id,
                EventDelivery.event_id,
                EventDelivery.consumer_kind,
                EventDelivery.consumer_id,
                EventDelivery.mode,
                EventDelivery.payload,
                EventDelivery.attempts,
                EventDelivery.max_attempts,
            )
        )
        rows = (await self.session.execute(claim)).all()
        return sorted(
            (
                DeliveryItem(
                    id=row.id,
                    event_id=row.event_id,
                    consumer_kind=row.consumer_kind,
                    consumer_id=row.consumer_id,
                    mode=row.mode,
                    payload=dict(row.payload or {}),
                    attempts=row.attempts,
                    max_attempts=row.max_attempts,
                )
                for row in rows
            ),
            key=lambda item: item.id,
        )

    async def finish_delivery(
        self,
        delivery_id: int,
        *,
        status: str,
        now: datetime,
        external_ref: str | None = None,
        last_error: str | None = None,
        next_attempt_at: datetime | None = None,
        outcome: str | None = None,
    ) -> bool:
        """推进回执；`WHERE status='claimed'` 是租约栅栏，避免覆盖别人已写的结果。"""
        values: dict[str, Any] = {
            "status": status,
            "updated_at": now,
            "lease_until": None,
            "last_error": last_error,
            "next_attempt_at": next_attempt_at,
            "outcome": outcome,
        }
        if status == "acked":
            values["consumed_at"] = now
            values["acked_at"] = now
            values["external_ref"] = external_ref
        elif external_ref is not None:
            values["external_ref"] = external_ref
        stmt = (
            update(EventDelivery)
            .where(EventDelivery.id == delivery_id, EventDelivery.status == "claimed")
            .values(**values)
            .returning(EventDelivery.id)
        )
        return len((await self.session.execute(stmt)).all()) == 1

    async def delete_terminal_deliveries_before(
        self, cutoff: datetime, *, limit: int
    ) -> int:
        """删一批终态的过期投递账本行（`ctid` 定向删，同 throttle 清扫的批删写法）。

        终态谓词与 `PurgeEventDeliveries` 的 evidence 一致：可重试的 `failed`
        （`next_attempt_at` 非空）不算终态，不能被清掉。
        """
        if limit <= 0:
            return 0
        stmt = text(
            "DELETE FROM event_delivery WHERE ctid IN ("
            "  SELECT ctid FROM event_delivery"
            "   WHERE updated_at < :cutoff"
            "     AND (status IN ('acked', 'consumed', 'skipped')"
            "          OR (status = 'failed' AND next_attempt_at IS NULL))"
            "   LIMIT :limit"
            ")"
        )
        result = await self.session.execute(stmt, {"cutoff": cutoff, "limit": limit})
        return int(getattr(result, "rowcount", 0) or 0)

    async def list_events(
        self,
        *,
        types: Sequence[str] | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        after_id: int | None = None,
        ids: Sequence[int] | None = None,
        viewer_agent_id: UUID | None = None,
        viewer_room_ids: Sequence[int] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EventRecord]:
        stmt = select(Event).order_by(Event.id.desc())
        if types:
            stmt = stmt.where(Event.type.in_(list(types)))
        if subject_type:
            stmt = stmt.where(Event.subject_type == subject_type)
        if subject_id:
            stmt = stmt.where(Event.subject_id == subject_id)
        if since:
            stmt = stmt.where(Event.created_at >= since)
        if until:
            stmt = stmt.where(Event.created_at <= until)
        if after_id is not None:
            stmt = stmt.where(Event.id > after_id)
        if ids is not None:
            stmt = stmt.where(Event.id.in_(list(ids)))
        if viewer_agent_id is not None:
            # agent 只该看到「与自己有关」的事件（`docs/agent-bridge.md` §4）：
            # subject 是别的 agent、或 payload.agent_id 是别人的，都不返回。
            # `payload->>'agent_id'` 对 int / 数字字符串都返回同一个文本，两边都覆盖到。
            # 房间事件（subject_type='room'）带聊天全文：只放行读者所在房间
            # （item 92 P2-2），成员集为空时不返回任何房间事件。
            mine = str(viewer_agent_id)
            room_ids = [str(room_id) for room_id in (viewer_room_ids or ())]
            stmt = stmt.where(
                or_(
                    and_(Event.subject_type == "agent", Event.subject_id == mine),
                    and_(
                        Event.subject_type == "room",
                        Event.subject_id.in_(room_ids),
                    ),
                    and_(
                        Event.subject_type != "agent",
                        Event.subject_type != "room",
                    ),
                ),
                or_(
                    Event.payload["agent_id"].astext.is_(None),
                    Event.payload["agent_id"].astext == mine,
                ),
            )
        rows = (await self.session.execute(stmt.limit(limit).offset(offset))).scalars()
        records = [_event(r) for r in rows]
        if viewer_agent_id is None:
            return records
        # SQL 已在库里过滤（分页不能被别人的事件占满），这里再按领域口径过一遍：
        # 规则只有 `visible_to_agent` 一份，SQL 是它的索引化实现，漏写条件时也不会串号。
        room_ids = frozenset(viewer_room_ids or ())
        return [
            record
            for record in records
            if visible_to_agent(record, viewer_agent_id, room_ids=room_ids)
        ]

    async def list_events_by_ids(self, ids: Sequence[int]) -> list[EventRecord]:
        if not ids:
            return []
        stmt = select(Event).where(Event.id.in_(list(ids))).order_by(Event.id.desc())
        rows = (await self.session.execute(stmt)).scalars()
        return [_event(r) for r in rows]

    async def list_events_by_trace(self, trace_id: str, limit: int = 100) -> list[EventRecord]:
        if not trace_id:
            return []
        stmt = select(Event).where(Event.trace_id == trace_id).order_by(Event.id.asc()).limit(limit)
        rows = (await self.session.execute(stmt)).scalars()
        return [_event(r) for r in rows]

    async def count_events(
        self,
        *,
        types: Sequence[str] | None = None,
        origin: str | None = None,
        since: datetime | None = None,
        room_id: int | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Event)
        if types:
            stmt = stmt.where(Event.type.in_(list(types)))
        if origin:
            stmt = stmt.where(Event.origin == origin)
        if since:
            stmt = stmt.where(Event.created_at >= since)
        if room_id is not None:
            # payload 里的 room_id 既有 int 也有历史遗留的字符串，按文本比一次收口
            stmt = stmt.where(Event.payload["room_id"].astext == str(room_id))
        return int((await self.session.execute(stmt)).scalar_one())

    async def find_events(
        self,
        *,
        types: Sequence[str] | None = None,
        severities: Sequence[int] | None = None,
        agent_id: UUID | None = None,
        trace_id: str | None = None,
        dedupe_key: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[EventRecord]]:
        # 一条 where 同时用于 count 与数据页：两份各自拼是 total 与翻页对不上的经典来源
        where = _admin_event_where(
            types=types,
            severities=severities,
            agent_id=agent_id,
            trace_id=trace_id,
            dedupe_key=dedupe_key,
            since=since,
            until=until,
        )
        count_stmt = select(func.count()).select_from(Event)
        if where is not None:
            count_stmt = count_stmt.where(where)
        total = int((await self.session.execute(count_stmt)).scalar_one())

        stmt = select(Event)
        if where is not None:
            stmt = stmt.where(where)
        stmt = stmt.order_by(Event.created_at.desc(), Event.id.desc()).limit(limit).offset(offset)
        rows = (await self.session.execute(stmt)).scalars()
        return total, [_event(r) for r in rows]

    # ------------------------------------------------------------------ 订阅
    async def lock_publish_quota(self, *, key: str) -> None:
        """发布配额/限流的「计数 → 插入」串行化（item 92 P2-1）。

        事务级 advisory lock：锁持有到本次事务提交，并发请求的计数一定能看到前一个
        请求已提交的事件行；多进程/多 worker 共享同一把 DB 锁。
        """
        await self.session.execute(select(func.pg_advisory_xact_lock(
            func.hashtextextended(key, 0)
        )))

    async def lock_subscription_edit(self, agent_id: UUID) -> None:
        # 首次订阅还没有行可以 FOR UPDATE。所有订阅编辑入口共用同一事务锁。
        await self.session.execute(select(func.pg_advisory_xact_lock(
            func.hashtextextended(f"subscription-edit:{agent_id}", 0)
        )))

    async def list_policies(
        self, *, agent_ids: Sequence[UUID] | None = None
    ) -> list[WakePolicyRecord]:
        stmt = select(WakePolicy)
        if agent_ids:
            stmt = stmt.where(WakePolicy.agent_id.in_(list(agent_ids)))
        rows = (await self.session.execute(stmt)).scalars()
        return [_policy(r) for r in rows]

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        stmt = (
            pg_insert(WakePolicy)
            .values(
                agent_id=policy.agent_id,
                subscribe_on=policy.subscribe_on,
                subscribe_where=policy.subscribe_where,
                priority=policy.priority,
                budget=policy.budget,
            )
            .on_conflict_do_update(
                index_elements=[WakePolicy.agent_id],
                set_={
                    "on": policy.subscribe_on,
                    "where": policy.subscribe_where,
                    "priority": policy.priority,
                    "budget": policy.budget,
                },
            )
            .returning(WakePolicy)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return _policy(row)

    # ------------------------------------------------------------------ 队列

    async def attach_ready_market_event(
        self, agent_id: UUID, event: EventRecord, due: datetime, priority: int,
    ) -> tuple[bool, bool]:
        capabilities = await self.session.scalar(select(_BRIDGE_CHANNEL.c.capabilities).where(
            _BRIDGE_CHANNEL.c.agent_id == agent_id, _BRIDGE_CHANNEL.c.kind == "listener"
        ).order_by(_BRIDGE_CHANNEL.c.id.desc()).limit(1))
        if "event_receipts" not in (capabilities or []):
            return False, False
        # Lock the same policy row as the news producer before reserving the last daily slot.
        await self.session.execute(select(WakePolicy.agent_id).where(WakePolicy.agent_id == agent_id).with_for_update())
        scope = Event.payload["account_id"].astext
        account = event.payload.get("account_id")
        wake = await self.session.scalar(select(WakeQueue).join(Event, Event.id == WakeQueue.event_id).where(
            WakeQueue.agent_id == agent_id, WakeQueue.status == "queued", WakeQueue.attempts == 0,
            WakeQueue.claimed_at.is_(None), WakeQueue.run_after <= due,
            Event.origin.in_(("scheduler", "rule")), Event.severity > 0, Event.payload["room_id"].astext.is_(None),
            func.split_part(Event.type, ".", 1).in_(("market", "trading", "risk")),
            scope.is_(None) if account is None else scope == str(account),
            # 已满员的批次不再接收新成员：事件落新队列，下一轮续批（不吞成员）。
            # 成员数与正文预算都走 `batch_usage`（含根事件、按事件 ID 去重），
            # 与认领时的冻结口径同一份，不再这里另算一份。
            _batch_member_count() + 1 <= MAX_BATCH_MEMBERS,
        ).order_by(WakeQueue.priority.desc(), WakeQueue.id).limit(1).with_for_update(of=WakeQueue))
        if wake is None:
            return True, False
        usage = await batch_usage(self.session, wake_id=wake.id, root_event_id=wake.event_id)
        cost = payload_chars(event.payload)
        if usage.payload_chars + cost > MAX_BATCH_PAYLOAD_CHARS:
            # 既有批次已经装不下：这条落新队列，下一轮独立成批（续批）。
            return True, False
        await self.session.execute(pg_insert(NewsBatchEvent).values(
            wake_id=wake.id, agent_id=agent_id, event_id=wake.event_id).on_conflict_do_nothing())
        await self._add_news_member(wake.id, agent_id, event.id)
        # 事件并入既有唤醒批次：账本行挂到同一个 wake 上（item 425）。
        await record_wake_delivery(
            self.session,
            event_id=event.id,
            agent_ids=[agent_id],
            wake_id=wake.id,
            now=now_utc(),
        )
        # 队列刻度越大越急：合并取两者中更急的那个（旧刻度是 P 级，才用 min）
        wake.priority = max(priority, wake.priority)
        wake.item_receipts = True
        await self.session.flush()
        return True, True

    async def append_to_news_batch(
        self, agent_id: UUID, event_id: int, due: datetime, *, merge_pending: bool = False,
    ) -> int:
        # 两个发布者不能各自创建同一窗口的首条唤醒；认领与追加则通过队列行锁互斥。
        await self.session.execute(
            select(WakePolicy.agent_id).where(WakePolicy.agent_id == agent_id).with_for_update()
        )
        # 静默累计跨窗口合并：静默开始前那个窗口的批（due 早于本次静默结束）还没被领走时，
        # 把静默期资讯并进去，否则窗口结束时要投两次。非静默仍只认同一个 due。
        due_match = WakeQueue.run_after <= due if merge_pending else WakeQueue.run_after == due
        wake_id = await self.session.scalar(
            select(WakeQueue.id)
            .join(
                NewsBatchEvent,
                and_(
                    NewsBatchEvent.wake_id == WakeQueue.id,
                    NewsBatchEvent.event_id == WakeQueue.event_id,
                ),
            )
            .join(Event, Event.id == WakeQueue.event_id)
            .where(
                Event.type == "market.news_flash",
                WakeQueue.agent_id == agent_id,
                due_match,
                WakeQueue.status == "queued",
                WakeQueue.claimed_at.is_(None),
                WakeQueue.attempts == 0,
            )
            .order_by(WakeQueue.run_after, WakeQueue.id)
            .limit(1)
            .with_for_update(of=WakeQueue)
        )
        if wake_id is None:
            return 0
        await self._add_news_member(wake_id, agent_id, event_id)
        # 事件并入静默期资讯批：账本行记到批次根唤醒上（item 425）。
        await record_wake_delivery(
            self.session,
            event_id=event_id,
            agent_ids=[agent_id],
            wake_id=wake_id,
            now=now_utc(),
        )
        # 返回并入后的成员数：静默期累计用它记「这一批攒了几条」。
        return int(await self.session.scalar(
            select(func.count()).select_from(NewsBatchEvent).where(NewsBatchEvent.wake_id == wake_id)
        ) or 0)

    async def _add_news_member(self, wake_id: int, agent_id: UUID, event_id: int) -> None:
        await self.session.execute(pg_insert(NewsBatchEvent).values(
            wake_id=wake_id, agent_id=agent_id, event_id=event_id,
        ))

    async def news_batch_events(self, wake_id: int) -> list[EventRecord]:
        rows = await self.session.scalars(
            select(Event).join(NewsBatchEvent, NewsBatchEvent.event_id == Event.id)
            .where(NewsBatchEvent.wake_id == wake_id, NewsBatchEvent.outcome.is_(None)).order_by(Event.as_of, Event.id)
        )
        return [_event(row) for row in rows]

    async def claim_quiet_news_digest(
        self, agent_id: UUID, *, now: datetime, limit: int,
    ) -> QuietNewsDigest | None:
        # 「静默期没成批投递」的判据就两条：发布时记了 reason='quiet_hours' 的跳过行、
        # 还没补过摘要。走部分索引 `ix_subscription_skip_quiet_pending`，不扫普通跳过行。
        pending = and_(
            SubscriptionSkip.agent_id == agent_id,
            SubscriptionSkip.reason == QUIET_HOURS_SKIP_REASON,
            SubscriptionSkip.digest_delivered_at.is_(None),
            Event.type == "market.news_flash",
        )
        total, range_start, range_end = (
            await self.session.execute(
                select(func.count(), func.min(Event.as_of), func.max(Event.as_of))
                .select_from(SubscriptionSkip)
                .join(Event, Event.id == SubscriptionSkip.event_id)
                .where(pending)
            )
        ).one()
        if not total:
            return None
        rows = (
            await self.session.scalars(
                select(Event)
                .join(SubscriptionSkip, SubscriptionSkip.event_id == Event.id)
                .where(pending)
                # 重要度从高到低（0=P0 先），同档按发生时间正序
                .order_by(Event.severity, Event.as_of, Event.id)
                .limit(max(0, limit))
            )
        ).all()
        # 标记已补投：**全部**待补行（含没展示出来的），否则下次唤醒会把同一窗口再弹一遍。
        # 认领侧已按 agent 加 advisory lock，同一 agent 的并发认领串行，不会重复摘。
        await self.session.execute(
            update(SubscriptionSkip)
            .where(
                SubscriptionSkip.agent_id == agent_id,
                SubscriptionSkip.reason == QUIET_HOURS_SKIP_REASON,
                SubscriptionSkip.digest_delivered_at.is_(None),
                SubscriptionSkip.event_id.in_(
                    select(Event.id).where(Event.type == "market.news_flash")
                ),
            )
            .values(digest_delivered_at=now)
        )
        return QuietNewsDigest(
            range_start=range_start,
            range_end=range_end,
            total=int(total),
            items=tuple(_quiet_news_item(row) for row in rows),
        )

    async def scan_quiet_backlog(
        self, agent_id: UUID, *, limit: int, scan_limit: int
    ) -> QuietBacklog | None:
        """静默期普通事件补看：只读扫描，不写任何状态（认领/结算见下面两个方法）。"""
        if limit <= 0 or scan_limit <= 0:
            return None
        # 同一 agent 已有一轮 running 的 run 带着未结算的补看账：别把同一批未读再挂给
        # 另一轮。等它收尾（成功标已读 / 失败清空）后下一轮再判断。
        in_flight = await self.session.scalar(
            select(RunRecordRow.id)
            .where(
                RunRecordRow.agent_id == agent_id,
                RunRecordRow.state == RunState.RUNNING.value,
                RunRecordRow.quiet_backlog.is_not(None),
            )
            .limit(1)
        )
        if in_flight is not None:
            return None
        pending = and_(
            SubscriptionSkip.agent_id == agent_id,
            SubscriptionSkip.reason == QUIET_HOURS_SKIP_REASON,
            SubscriptionSkip.digest_delivered_at.is_(None),
            Event.type.not_in(list(QUIET_BACKLOG_EXCLUDED_TYPES)),
            Event.severity > 0,
            Event.payload["room_id"].astext.is_(None),
            # 已被管理员重放 / 重新入队的事件回到正常投递链，不再算「静默暂缓未读」。
            ~exists(
                select(WakeQueue.id).where(
                    WakeQueue.event_id == SubscriptionSkip.event_id,
                    WakeQueue.agent_id == agent_id,
                )
            ),
        )
        total, range_start, range_end, retrieve_since, retrieve_until = (
            await self.session.execute(
                select(
                    func.count(),
                    func.min(Event.as_of),
                    func.max(Event.as_of),
                    func.min(Event.created_at),
                    func.max(Event.created_at),
                )
                .select_from(SubscriptionSkip)
                .join(Event, Event.id == SubscriptionSkip.event_id)
                .where(pending)
            )
        ).one()
        if not total:
            return None
        rows = (
            await self.session.scalars(
                select(Event)
                .join(SubscriptionSkip, SubscriptionSkip.event_id == Event.id)
                .where(pending)
                .order_by(Event.severity, Event.as_of, Event.id)
                .limit(scan_limit)
            )
        ).all()
        if not rows:
            return None
        items: tuple[QuietBacklogItem, ...] = tuple(
            backlog_item(
                row.id, row.type, row.payload or {},
                as_of=row.as_of, severity=int(row.severity),
            )
            for row in rows[:limit]
        )
        return QuietBacklog(
            range_start=range_start,
            range_end=range_end,
            total=int(total),
            items=items,
            # 只有 prompt 里真正逐条给出的前 `limit` 条才算送达；扫描窗口里的
            # 其余行保持未读，下一次唤醒继续补看（不能没展示就标已读）。
            pending_event_ids=tuple(row.id for row in rows[:limit]),
            retrieve_since=retrieve_since,
            retrieve_until=retrieve_until,
        )

    async def claim_quiet_backlog_for_run(
        self,
        run_id: int,
        *,
        agent_id: UUID,
        event_ids: Sequence[int],
        now: datetime,
    ) -> None:
        ids = [int(event_id) for event_id in event_ids]
        if not ids:
            return
        payload = {
            "event_ids": ids,
            "claimed_at": now.isoformat(),
        }
        await self.session.execute(
            update(RunRecordRow)
            .where(
                RunRecordRow.id == run_id,
                RunRecordRow.agent_id == agent_id,
                RunRecordRow.state == RunState.RUNNING.value,
            )
            .values(quiet_backlog=payload)
        )

    async def settle_quiet_backlog(self, run_id: int, *, now: datetime) -> int:
        row = (
            await self.session.execute(
                select(
                    RunRecordRow.quiet_backlog,
                    RunRecordRow.agent_id,
                    RunRecordRow.state,
                )
                .where(RunRecordRow.id == run_id)
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            return 0
        payload, agent_id, state = row
        if state != RunState.OK.value or not isinstance(payload, dict):
            await self.session.execute(
                update(RunRecordRow)
                .where(RunRecordRow.id == run_id)
                .values(quiet_backlog=None)
            )
            return 0
        if payload.get("settled_at"):
            return 0
        raw_ids = payload.get("event_ids") or []
        ids = [int(item) for item in raw_ids if isinstance(item, int) and not isinstance(item, bool)]
        marked = 0
        if ids:
            result = await self.session.execute(
                update(SubscriptionSkip)
                .where(
                    SubscriptionSkip.agent_id == agent_id,
                    SubscriptionSkip.reason == QUIET_HOURS_SKIP_REASON,
                    SubscriptionSkip.digest_delivered_at.is_(None),
                    SubscriptionSkip.event_id.in_(ids),
                )
                .values(digest_delivered_at=now)
            )
            marked = int(getattr(result, "rowcount", 0) or 0)
        # 保留运行账（这次到底给了模型哪些未读 + 何时入账），供管理端 / 运行记录追溯。
        await self.session.execute(
            update(RunRecordRow)
            .where(RunRecordRow.id == run_id)
            .values(
                quiet_backlog={
                    **payload,
                    "settled_at": now.isoformat(),
                    "marked_count": marked,
                }
            )
        )
        return marked

    async def discard_quiet_backlog(self, run_id: int) -> None:
        await self.session.execute(
            update(RunRecordRow)
            .where(RunRecordRow.id == run_id)
            .values(quiet_backlog=None)
        )

    async def list_skips_for_event(self, event_id: int) -> dict[UUID, str]:
        """这条事件发布时「有资格但没单独唤醒」的 agent → 跳过原因。

        `subscription_skip` 只记落表的七种原因；未订阅 / 定向排除 / 级别上限 /
        主角收敛**从来没有行**，所以这里返回空不代表「没人被跳过」。
        """
        rows = await self.session.execute(
            select(SubscriptionSkip.agent_id, SubscriptionSkip.reason).where(
                SubscriptionSkip.event_id == event_id
            )
        )
        return {agent_id: reason for agent_id, reason in rows}

    async def list_runs_by_session_ids(
        self, session_ids: Sequence[str]
    ) -> list[RunRecord]:
        """一次取完多个会话的运行账（`wake:{id}` → run），不逐行 `get_run_by_session`。

        同一会话可能攒了多条 run（超时重投），全给出来由调用方按 `ended_at` 组时间窗。
        """
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return []
        rows = (
            await self.session.execute(
                select(RunRecordRow)
                .where(RunRecordRow.session_id.in_(ids))
                .order_by(RunRecordRow.id)
            )
        ).scalars()
        return [_run(row) for row in rows]

    async def list_agent_outputs(
        self, agent_ids: Sequence[UUID], *, since: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """窗口内这些 agent 落库的记忆产出（笔记 / 计划 / 议程）。

        产出没有事件外键，只能按时间窗近似归属到某一次运行；`agent_id` 原样带回，
        由上层按每个 run 自己的窗口再切。
        """
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return []
        items: list[dict[str, Any]] = []

        notes = (
            await self.session.execute(
                select(
                    _AGENT_NOTES.c.agent_id,
                    _AGENT_NOTES.c.id,
                    _AGENT_NOTES.c.subject,
                    _AGENT_NOTES.c.claim,
                    _AGENT_NOTES.c.created_at,
                ).where(
                    _AGENT_NOTES.c.agent_id.in_(ids),
                    _AGENT_NOTES.c.created_at >= since,
                    _AGENT_NOTES.c.created_at <= until,
                )
            )
        ).all()
        items.extend(
            {
                "agent_id": row.agent_id,
                "kind": "note",
                "id": row.id,
                # 判断在 claim 里（subject 只是标题）：一行要能直接读出结论
                "title": _output_title("笔记", first_sentence(row.claim or row.subject)),
                "at": row.created_at,
            }
            for row in notes
        )

        plans = (
            await self.session.execute(
                select(
                    _AGENT_PLANS.c.agent_id,
                    _AGENT_PLANS.c.plan_id,
                    _AGENT_PLANS.c.thesis,
                    _AGENT_PLANS.c.created_at,
                ).where(
                    _AGENT_PLANS.c.agent_id.in_(ids),
                    _AGENT_PLANS.c.created_at >= since,
                    _AGENT_PLANS.c.created_at <= until,
                )
            )
        ).all()
        items.extend(
            {
                "agent_id": row.agent_id,
                "kind": "plan",
                "id": row.plan_id,
                "title": _output_title("计划", row.thesis),
                "at": row.created_at,
            }
            for row in plans
        )

        agenda = (
            await self.session.execute(
                select(
                    _AGENT_AGENDA.c.agent_id,
                    _AGENT_AGENDA.c.id,
                    _AGENT_AGENDA.c.question,
                    _AGENT_AGENDA.c.created_at,
                ).where(
                    _AGENT_AGENDA.c.agent_id.in_(ids),
                    _AGENT_AGENDA.c.created_at >= since,
                    _AGENT_AGENDA.c.created_at <= until,
                )
            )
        ).all()
        items.extend(
            {
                "agent_id": row.agent_id,
                "kind": "agenda",
                "id": row.id,
                "title": _output_title("议程", row.question),
                "at": row.created_at,
            }
            for row in agenda
        )
        return sorted(items, key=lambda item: item["at"])

    async def receipts_for_event(self, event_id: int) -> dict[UUID, dict]:
        """这条事件在资讯批里的**事件级结果**（`news_batch_event` 全库唯一的回执）。

        只返回已落 outcome 的行：NULL 代表这一批还没收尾，不是「没做」。
        """
        rows = await self.session.execute(
            select(
                NewsBatchEvent.agent_id, NewsBatchEvent.outcome, NewsBatchEvent.summary
            ).where(
                NewsBatchEvent.event_id == event_id,
                NewsBatchEvent.outcome.is_not(None),
            )
        )
        return {
            agent_id: {"outcome": outcome, "summary": summary}
            for agent_id, outcome, summary in rows
        }

    async def event_receipts_for(self, agent_id: UUID, events: Sequence[int]) -> dict[int, dict]:
        rows = await self.session.execute(
            select(NewsBatchEvent.event_id, NewsBatchEvent.outcome, NewsBatchEvent.summary).where(
                NewsBatchEvent.agent_id == agent_id, NewsBatchEvent.event_id.in_(events)
            )
        )
        return {
            eid: {"outcome": outcome, "summary": summary}
            for eid, outcome, summary in rows
            if outcome
        }

    async def completed_news_ids(self, session_id: str, agent_id: UUID) -> list[int]:
        prefix, _, value = session_id.partition(":")
        if prefix != "wake" or not value.isascii() or not value.isdecimal():
            return []
        ids = await self.session.scalars(
            select(NewsBatchEvent.event_id)
            .join(WakeQueue, WakeQueue.id == NewsBatchEvent.wake_id)
            .where(
                NewsBatchEvent.wake_id == int(value),
                NewsBatchEvent.agent_id == agent_id,
                WakeQueue.status == "done",
                NewsBatchEvent.outcome.is_distinct_from("expired"),
            )
            .order_by(NewsBatchEvent.event_id)
        )
        return list(ids)

    async def record_subscription_skips(self, event_id: int, reasons: Mapping[UUID, str]) -> None:
        await self.session.execute(
            pg_insert(SubscriptionSkip)
            .values(
                [
                    {"agent_id": agent_id, "event_id": event_id, "reason": reason}
                    for agent_id, reason in reasons.items()
                ]
            )
            .on_conflict_do_nothing()
        )

    async def has_recent_wake(self, agent_id: UUID, event_type: str, since: datetime) -> bool:
        await self.session.execute(
            select(WakePolicy.agent_id).where(WakePolicy.agent_id == agent_id).with_for_update()
        )
        stmt = (
            select(WakeQueue.id)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(
                WakeQueue.agent_id == agent_id,
                WakeQueue.created_at > since,
                Event.type == event_type,
            )
            .limit(1)
        )
        return (await self.session.scalar(stmt)) is not None

    async def subscription_history(
        self,
        agent_id: UUID,
        event_type: str,
        *,
        before_id: int | None,
        limit: int,
        delivery: str = "all",
    ) -> list[tuple[EventRecord, WakeItem | None, str | None, int, datetime | None]]:
        # 只读实际的匹配凭据。旧唤醒、人工重放也可回查；重放后的队列状态优先于跳过记录。
        stmt = (
            select(
                Event,
                WakeQueue,
                SubscriptionSkip.reason,
                SubscriptionSkip.digest_delivered_at,
                NewsBatchEvent.wake_id,
            )
            .outerjoin(
                NewsBatchEvent,
                and_(
                    NewsBatchEvent.event_id == Event.id,
                    NewsBatchEvent.agent_id == agent_id,
                ),
            )
            .outerjoin(
                WakeQueue,
                and_(
                    WakeQueue.agent_id == agent_id,
                    or_(WakeQueue.id == NewsBatchEvent.wake_id, WakeQueue.event_id == Event.id),
                ),
            )
            .outerjoin(
                SubscriptionSkip,
                and_(SubscriptionSkip.event_id == Event.id, SubscriptionSkip.agent_id == agent_id),
            )
            .where(
                Event.type == event_type,
                or_(WakeQueue.id.is_not(None), SubscriptionSkip.reason.is_not(None)),
            )
            .order_by(Event.id.desc())
            .limit(limit)
        )
        if before_id is not None:
            stmt = stmt.where(Event.id < before_id)
        if delivery == "queued":
            stmt = stmt.where(WakeQueue.id.is_not(None))
        elif delivery == "skipped":
            stmt = stmt.where(WakeQueue.id.is_(None))
        rows = (await self.session.execute(stmt)).all()
        batch_ids = {batch_id for _, _, _, _, batch_id in rows if batch_id is not None}
        sizes = {}
        if batch_ids:
            counts = await self.session.execute(
                select(NewsBatchEvent.wake_id, func.count()).where(NewsBatchEvent.wake_id.in_(batch_ids))
                .group_by(NewsBatchEvent.wake_id)
            )
            sizes = {wake_id: count for wake_id, count in counts}
        return [
            (
                _event(event),
                _wake(wake) if wake else None,
                reason,
                sizes.get(batch_id, 0),
                digest_delivered_at,
            )
            for event, wake, reason, digest_delivered_at, batch_id in rows
        ]

    async def has_pending_wake(self, agent_id: UUID, event_type: str) -> bool:
        stmt = (
            select(WakeQueue.id)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(
                WakeQueue.agent_id == agent_id,
                WakeQueue.status == "queued",
                Event.type == event_type,
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    #: 「未收尾」= 已经入队但还没落成终态（`WakeStatus` 里除 done/dead/coalesced/
    #: discarded/skipped 之外的三态）
    _OPEN_WAKE_STATUSES = ("queued", "claimed", "running")

    async def has_any_pending_wake(self, agent_id: UUID) -> bool:
        stmt = (
            select(WakeQueue.id)
            .where(
                WakeQueue.agent_id == agent_id,
                WakeQueue.status.in_(self._OPEN_WAKE_STATUSES),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def _insert_wake(
        self,
        *,
        event_id: int,
        agent_id: UUID,
        priority: int,
        run_after: datetime | None = None,
    ) -> int | None:
        stmt = (
            pg_insert(WakeQueue)
            .values(
                event_id=event_id,
                agent_id=agent_id,
                priority=priority,
                status="queued",
                attempts=0,
                run_after=run_after,
            )
            .on_conflict_do_nothing(index_elements=[WakeQueue.event_id, WakeQueue.agent_id])
            .returning(WakeQueue.id)
        )
        wake_id = await self.session.scalar(stmt)
        if wake_id is not None:
            # 投递账本镜像（item 425）：与入队同事务，失败只告警不阻塞唤醒。
            await record_wake_delivery(
                self.session,
                event_id=event_id,
                agent_ids=[agent_id],
                wake_id=wake_id,
                now=now_utc(),
            )
        return wake_id

    async def enqueue_wake(
        self, *, event_id: int, agent_id: UUID, priority: int, run_after: datetime | None = None,
    ) -> bool:
        wake_id = await self._insert_wake(
            event_id=event_id, agent_id=agent_id, priority=priority, run_after=run_after,
        )
        return wake_id is not None

    async def enqueue_news_batch(
        self, *, event_id: int, agent_id: UUID, priority: int, run_after: datetime,
    ) -> bool:
        wake_id = await self._insert_wake(
            event_id=event_id, agent_id=agent_id, priority=priority, run_after=run_after,
        )
        if wake_id is not None:
            await self._add_news_member(wake_id, agent_id, event_id)
        return wake_id is not None

    async def count_wakes_since(self, agent_id: UUID, since: datetime) -> int:
        stmt = (
            select(func.count())
            .select_from(WakeQueue)
            .where(WakeQueue.agent_id == agent_id, WakeQueue.created_at >= since)
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def count_subscription_skips_since(
        self, agent_id: UUID, since: datetime, *, reason: str
    ) -> int:
        # 按事件落库时间划自然日：同一条事件被跳过只记一行（PK agent_id+event_id）。
        stmt = (
            select(func.count())
            .select_from(SubscriptionSkip)
            .join(Event, Event.id == SubscriptionSkip.event_id)
            .where(
                SubscriptionSkip.agent_id == agent_id,
                SubscriptionSkip.reason == reason,
                Event.created_at >= since,
            )
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def sum_tokens_since(self, agent_id: UUID, since: datetime) -> int:
        # 求和读 `token_billed`：收尾时已把「实测总量」或「未计量估算」定稿进这一列，
        # 所以未计量的轮次也计入预算（item 111：token_used 恒 0 时预算等于没开）。
        stmt = select(func.coalesce(func.sum(RunRecordRow.token_billed), 0)).where(
            RunRecordRow.agent_id == agent_id, RunRecordRow.started_at >= since
        )
        return int((await self.session.execute(stmt)).scalar_one() or 0)

    async def sum_room_tokens_since(self, room_id: int, since: datetime) -> int:
        stmt = select(func.coalesce(func.sum(RunRecordRow.token_billed), 0)).where(
            RunRecordRow.room_id == room_id, RunRecordRow.started_at >= since
        )
        return int((await self.session.execute(stmt)).scalar_one() or 0)

    async def summarize_usage_since(self, agent_id: UUID, since: datetime) -> UsageSummary:
        stmt = select(
            func.count(),
            func.count().filter(RunRecordRow.token_measured.is_(True)),
            func.coalesce(
                func.sum(RunRecordRow.token_billed).filter(RunRecordRow.token_measured.is_(True)),
                0,
            ),
            func.count().filter(RunRecordRow.token_measured.is_(False)),
            func.coalesce(
                func.sum(RunRecordRow.token_billed).filter(RunRecordRow.token_measured.is_(False)),
                0,
            ),
        ).where(RunRecordRow.agent_id == agent_id, RunRecordRow.started_at >= since)
        runs, measured_runs, measured_tokens, unmeasured_runs, unmeasured_tokens = (
            await self.session.execute(stmt)
        ).one()
        return UsageSummary(
            runs=int(runs or 0),
            measured_runs=int(measured_runs or 0),
            measured_tokens=int(measured_tokens or 0),
            unmeasured_runs=int(unmeasured_runs or 0),
            unmeasured_tokens=int(unmeasured_tokens or 0),
        )

    async def claim_wakes(
        self, *, limit: int, now: datetime, agent_id: UUID | None = None
    ) -> list[WakeItem]:
        # listener 的认领总是按 Agent。将同一 Agent 的并发认领事务串行化，
        # 这样第二个 listener 检查 active 时能看到第一个已经打开的 run。
        if agent_id is not None:
            await advisory_lock(self.session, agent_id)
            await expire_quotes(self.session, agent_id, now)
        active = aliased(WakeQueue)
        busy = exists(select(active.id).where(
            active.agent_id == WakeQueue.agent_id, active.status.in_(("claimed", "running"))
        ))
        news = exists(select(NewsBatchEvent.event_id).where(NewsBatchEvent.wake_id == WakeQueue.id))
        urgent = exists(select(Event.id).where(Event.id == WakeQueue.event_id, Event.severity == 0))
        inner = (
            select(WakeQueue.id, WakeQueue.agent_id, news.label("news"))
            .where(
                WakeQueue.status == "queued",
                (WakeQueue.run_after.is_(None)) | (WakeQueue.run_after <= now),
                or_(~news, ~busy) if not self.event_receipts else ~busy,
                True if self.event_receipts else WakeQueue.item_receipts.is_(False),
            )
            # 认领顺序 = 队列刻度（`priority` 越大越急，0 低 / 1 中 / 2 高，见
            # `domain/priority.py`）：人类指令（2）永远排在行情/定时批（P1→1、P2→0）前面。
            # `urgent` 是「P0 事件」的另一条快车道（风控/止损），与人类指令并列最高档。
            .order_by(urgent.desc(), WakeQueue.priority.desc(), WakeQueue.created_at, WakeQueue.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if agent_id is not None:
            inner = inner.where(WakeQueue.agent_id == agent_id)
        ids: list[int] = []
        selected_agents: set[UUID] = set()
        selected_news: set[UUID] = set()
        for row in await self.session.execute(inner):
            if row.agent_id in selected_news or (row.news and row.agent_id in selected_agents):
                continue
            ids.append(row.id)
            selected_agents.add(row.agent_id)
            if row.news:
                selected_news.add(row.agent_id)
        if not ids:
            return []
        if self.event_receipts and agent_id is not None:
            ids = ids[:1]
            if not await freeze_members(self.session, ids[0], now):
                return []
        stmt = (
            update(WakeQueue)
            .where(WakeQueue.id.in_(ids))
            .values(status="claimed", claimed_at=now, attempts=WakeQueue.attempts + 1)
            .returning(WakeQueue)
        )
        rows = list((await self.session.execute(stmt)).scalars())
        # 认领即账本「已认领」（item 425）：listener 取走唤醒后事件详情能立刻看到。
        await sync_wake_status(
            self.session, wake_ids=[row.id for row in rows], status="claimed", now=now
        )
        return [_wake(r) for r in rows]

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
        priority: int | None = None,
    ) -> None:
        values: dict = {"status": status}
        if attempts is not None:
            values["attempts"] = attempts
        if run_after is not None:
            values["run_after"] = run_after
        if priority is not None:
            values["priority"] = priority
        await self.session.execute(
            update(WakeQueue).where(WakeQueue.id == wake_id).values(**values)
        )
        # 状态迁移同步到投递账本（item 425）：done→acked / dead→failed / 回退→delivered。
        await sync_wake_status(
            self.session, wake_ids=[wake_id], status=status, now=now_utc()
        )

    async def list_wakes(
        self,
        *,
        agent_id: UUID | None = None,
        status: str | None = None,
        ready_at: datetime | None = None,
        limit: int = 50,
    ) -> list[WakeItem]:
        stmt = select(WakeQueue).order_by(WakeQueue.id.desc())
        if agent_id is not None:
            stmt = stmt.where(WakeQueue.agent_id == agent_id)
        if status is not None:
            stmt = stmt.where(WakeQueue.status == status)
        if ready_at is not None:
            stmt = stmt.where(or_(WakeQueue.run_after.is_(None), WakeQueue.run_after <= ready_at))
        rows = (await self.session.execute(stmt.limit(limit))).scalars()
        return [_wake(r) for r in rows]

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        row = await self.session.get(WakeQueue, wake_id)
        return _wake(row) if row is not None else None

    async def lock_wake(self, wake_id: int) -> WakeItem | None:
        row = await self.session.get(WakeQueue, wake_id, with_for_update=True, populate_existing=True)
        return _wake(row) if row is not None else None

    async def list_wakes_for_event(self, event_id: int) -> list[WakeItem]:
        return await self.list_wakes_for_events([event_id])

    async def list_wakes_for_events(self, event_ids: Sequence[int]) -> list[WakeItem]:
        if not event_ids:
            return []
        stmt = (
            select(WakeQueue, Event.id)
            .select_from(Event)
            .outerjoin(NewsBatchEvent, NewsBatchEvent.event_id == Event.id)
            .join(
                WakeQueue,
                or_(WakeQueue.event_id == Event.id, WakeQueue.id == NewsBatchEvent.wake_id),
            )
            .where(Event.id.in_(event_ids))
            .distinct()
            .order_by(WakeQueue.priority.desc(), WakeQueue.id)
        )
        return [
            replace(_wake(row), event_id=event_id)
            for row, event_id in await self.session.execute(stmt)
        ]

    async def list_deliveries_for_event(
        self, event_id: int, *, kinds: Sequence[str] = ("agent",)
    ) -> list[DeliveryRecord]:
        rows = await self.session.scalars(
            select(EventDelivery)
            .where(
                EventDelivery.event_id == event_id,
                EventDelivery.consumer_kind.in_(list(kinds)),
            )
            .order_by(EventDelivery.id)
        )
        return [_delivery(row) for row in rows]

    async def list_dead_letters(
        self, *, limit: int = 50, offset: int = 0
    ) -> tuple[int, list[tuple[WakeItem, EventRecord]]]:
        dead = WakeQueue.status == "dead"
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(WakeQueue).where(dead)
                )
            ).scalar_one()
        )
        stmt = (
            select(WakeQueue, Event)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(dead)
            # 死得越多越靠前：attempts 是同一条死信的唯一「严重程度」信号
            .order_by(WakeQueue.attempts.desc(), WakeQueue.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        return total, [(_wake(wake), _event(event)) for wake, event in rows]

    async def purge_agent_wakes(self, agent_id: UUID) -> int:
        """删该 agent 的全部唤醒项；与 `DeleteAgent` 同一个事务，失败一起回滚。"""
        result = await self.session.execute(_purge_agent_wakes_stmt(agent_id))
        return int(result.rowcount or 0)

    async def purge_agent_policy(self, agent_id: UUID) -> int:
        """删该 agent 的订阅声明；与 `DeleteAgent` 同一个事务。"""
        result = await self.session.execute(_purge_agent_policy_stmt(agent_id))
        return int(result.rowcount or 0)

    async def purge_agent_runs(self, agent_id: UUID) -> int:
        """删该 agent 的运行账；与 `DeleteAgent` 同一个事务。"""
        result = await self.session.execute(_purge_agent_runs_stmt(agent_id))
        return int(result.rowcount or 0)

    async def inspect_orphan_wakes(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for name, model, agent_column in _ORPHAN_TABLES:
            stmt = _count_orphan_stmt(model, agent_column)
            counts[name] = int((await self.session.execute(stmt)).scalar_one())
        counts["total"] = sum(counts.values())
        return counts

    async def purge_orphan_wakes(self) -> dict[str, int]:
        purged: dict[str, int] = {}
        for name, model, agent_column in _ORPHAN_TABLES:
            result = await self.session.execute(_purge_orphan_stmt(model, agent_column))
            purged[name] = int(result.rowcount or 0)
        purged["total"] = sum(purged.values())
        return purged

    # ------------------------------------------------------------------ 审计

    async def add_audit(self, record: AuditRecord) -> None:
        """后台写操作（重放 / 死信 / 手动发事件）的审计落库，随调用方事务提交。"""
        await audit_record(self.session, record)

    # ---------------------------------------------------------------- 运行账

    async def list_runs(self, agent_id: UUID, limit: int = 50) -> list[RunRecord]:
        rows = (
            await self.session.execute(
                select(RunRecordRow)
                .where(RunRecordRow.agent_id == agent_id)
                .order_by(RunRecordRow.id.desc())
                .limit(limit)
            )
        ).scalars()
        return [_run(row) for row in rows]

    async def list_runs_by_ids(self, ids: Sequence[int]) -> list[RunRecord]:
        if not ids:
            return []
        rows = (
            await self.session.execute(
                select(RunRecordRow).where(RunRecordRow.id.in_(list(ids)))
            )
        ).scalars()
        return [_run(row) for row in rows]

    async def open_run(
        self,
        *,
        agent_id: UUID,
        session_id: str,
        origin: str = "",
        access: str = "held",
        room_id: int | None = None,
        trigger_event_id: int | None = None,
    ) -> RunRecord:
        row = RunRecordRow(
            agent_id=agent_id,
            session_id=session_id,
            state="running",
            origin=origin,
            access=access,
            room_id=room_id,
            trigger_event_id=trigger_event_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _run(row)

    async def close_run(
        self,
        run_id: int,
        *,
        state: str,
        outcome: str | None = None,
        failure_reason: str | None = None,
        token_used: int = 0,
        usage: TokenUsage | None = None,
        unmeasured_charge: int | None = None,
        ended_at: datetime | None = None,
    ) -> None:
        """收尾写账（只许 `running → ok/failed/timeout` 走一次）。

        `WHERE state = 'running'` 是终态守卫：迟到/重复的收尾回调（重投、超时代关与
        listener 回调撞车）命中 0 行即**幂等空操作**，不会把已 `ok` 的 run 拉回别的
        状态，也不会重置 `ended_at`。契约见 `docs/agent-wake-flow.md` §1.8 第 10 条。

        唯一的例外是 **token 账**：命中终态守卫、而库里这一轮还是「未计量」、这次又
        真带了实测用量时，走 :meth:`backfill_run_usage` 把明细补上（item 224）。
        因为 agent 在轮内自己调 MCP `wake_done` 会先一步把账关成「未计量」（那个入口
        拿不到 token 数），listener 进程退出时才带着实测用量回调——不补写就等于把这
        一轮的用量丢掉，预算只能按估算的 5 万记。
        """
        usage, charge = billed(
            usage, token_used=token_used, unmeasured_run_tokens=unmeasured_charge
        )
        closed = await self.session.execute(
            update(RunRecordRow)
            .where(RunRecordRow.id == run_id, RunRecordRow.state == RunState.RUNNING.value)
            .values(
                state=state,
                outcome=outcome,
                # 空串等同没给原因：`fail_wake` 的 reason 默认值是空串
                failure_reason=failure_reason or None,
                prompt_claim=None,
                prompt_snapshot=None,
                # `token_used` 是历史列（Bridge/历史页在读），与口径总量保持同步
                token_used=charge,
                token_measured=usage.measured,
                token_input=usage.input,
                token_output=usage.output,
                token_cache_read=usage.cache_read,
                token_cache_write=usage.cache_write,
                token_billed=charge,
                usage_source=usage.source,
                context_used=usage.context_used,
                context_size=usage.context_size,
                context_source=usage.context_source or None,
                context_updated_at=usage.context_updated_at,
                ended_at=ended_at or now_utc(),
            )
        )
        if closed.rowcount == 0:
            await self.backfill_run_usage(run_id, usage=usage)

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """把**迟到的实测用量**补写到已关账的 run 上（item 224）。

        为什么会有迟到：`origin=scheduler/rule/agenda` 的自动唤醒轮，agent 在轮内自己
        调 MCP `wake_done` 收尾——那个入口只有 `session_id/outcome/summary`，拿不到
        token 数，于是这一轮先被记成「未计量」（`usage_source='unmeasured'`，预算按
        `DEFAULT_UNMEASURED_RUN_TOKENS` 估算入账）。listener 进程退出时 `client.done()`
        才带着 `RunResult.token_usage` 回调，用户轮那条路（listener 收尾）本来就是正常
        的，两边差的就是这一步补写。

        口径：
        - 只补 `token_*` / `usage_source`，**不动** `state/outcome/summary/ended_at`
          （谁先关的账算谁的，重投与代关的幂等语义不变）；
        - 只接受 `usage.measured=True`：未计量回调不许覆盖，也绝不写估算值；
        - 只补一次（`token_measured = false` 进 WHERE）：重复投递不累加、不翻倍，
          先到的那份实测快照为准（同一轮的多条 usage 已在 listener 侧按「取最大累计
          值」归一，见 `listener/usage.py` 的 `grown`）。

        返回是否真的写入了一行（用于路由层回执与排查）。
        """
        has_context = usage.context_used is not None and usage.context_size is not None
        if not usage.measured and not has_context:
            return False
        values: dict[str, object] = {}
        if usage.measured:
            # 实测用量按实际值入账：`charge()` 对 measured 就是总量
            values.update(
                token_used=usage.total,
                token_measured=True,
                token_input=usage.input,
                token_output=usage.output,
                token_cache_read=usage.cache_read,
                token_cache_write=usage.cache_write,
                token_billed=usage.total,
                usage_source=usage.source,
            )
        if has_context:
            values.update(
                context_used=usage.context_used,
                context_size=usage.context_size,
                context_source=usage.context_source or None,
                context_updated_at=usage.context_updated_at,
            )
        where = [
            RunRecordRow.id == run_id,
            RunRecordRow.state != RunState.RUNNING.value,
        ]
        if usage.measured:
            where.append(RunRecordRow.token_measured.is_(False))
        else:
            where.append(RunRecordRow.context_used.is_(None))
        result = await self.session.execute(update(RunRecordRow).where(*where).values(**values))
        return bool(result.rowcount)

    async def list_reapable_runs(
        self,
        *,
        now: datetime,
        grace_before: datetime,
        hard_cap_before: datetime,
    ) -> list[RunRecord]:
        """该被代关的 running run（存活判定，见 `_reapable_runs_stmt`）。"""
        stmt = _reapable_runs_stmt(
            grace_before=grace_before, hard_cap_before=hard_cap_before
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_run(r) for r in rows]

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        """取该会话**当前**的运行账：优先最新一条 running，没有 running 才给最新一条。

        认领即开 run，而 `session_id` 固定是 `wake:{id}`——同一个唤醒超时重投会在这个
        session 下攒出多条 run（`wake:529` 四条）。老实现只 `.first()`（最早那条，通常是
        第一次被收掉的 timeout），于是 `wake.done` 每次都「幂等」关不到真正在跑的那条，
        那条 90 秒后又被收成 timeout 再重投，形成重投环（item 168）。
        历史 run 一律保留（超时率/重投次数要靠它统计），这里只改「认哪一条」。
        """
        stmt = (
            select(RunRecordRow)
            .where(RunRecordRow.session_id == session_id)
            # running 排最前（PostgreSQL/sqlite 的 boolean desc 都是 true 优先），同组取最新
            .order_by((RunRecordRow.state == "running").desc(), RunRecordRow.id.desc())
            .limit(1)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        return _run(row) if row is not None else None


async def advisory_lock(session: AsyncSession, key: UUID) -> None:
    """每 agent 串行唤醒：会话级 advisory lock（`docs/agent-bridge.md` §5）。"""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": str(key)})
