"""后台事件管理用例（`docs/admin-console.md` §3.6）。

四个读/写用例，业务判断全在 `domain/admin.py` 与 `domain/matching.py`，这里只编排：

- 检索/详情：服务端真分页，投递状态由 `wake_queue` 聚合（三档，见 domain）；
- 重放：**不新建事件行**，按 `wake_policy` 重新匹配后复位/新建唤醒项——
  不能直接调 `PublishEvent`，因为它在 `dedupe_key` 命中时会提前返回（幂等语义），
  正是我们要绕开的那条路；匹配规则本身仍然复用 `domain/matching`；
- 死信：重投（dead → queued）/ 丢弃（dead → discarded，reason 必填），只做状态迁移；
- 手动发事件：走 `PublishEvent` 全流程（类型注册 / 回灌防护 / 预算 / 合并），
  `origin=admin:{actor_id}`，只放行 P0/P1。

写操作全部落 `audit_log`（`actor_type=admin`），随同一事务提交。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from app.shared.audit.records import AuditRecord
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.admin import (
    AUDIT_DLQ_DISCARD_ACTION,
    AUDIT_DLQ_REQUEUE_ACTION,
    AUDIT_PUBLISH_ACTION,
    AUDIT_REPLAY_ACTION,
    AUDIT_SUBJECT_EVENT,
    AUDIT_SUBJECT_WAKE,
    clean_discard_reason,
    delivery_summary,
    ensure_manual_severity,
)
from app.shared.events.domain.catalog import is_registered
from app.shared.events.domain.matching import MatchOutcome, match_subscription
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    WakeItem,
    WakeStatus,
)
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, clamp, page_meta
from app.shared.kernel.time import now_utc


class AdminEventStorePort(EventStorePort, Protocol):
    """后台需要的额外能力：审计落库（与 `ConfigRepositoryPort` 同口径）。"""

    async def add_audit(self, record: AuditRecord) -> None: ...


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _event_dict(record: EventRecord, *, payload: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": record.id,
        "type": record.type,
        "severity": record.severity,
        "subject_type": record.subject_type,
        "subject_id": record.subject_id,
        "dedupe_key": record.dedupe_key,
        "origin": record.origin,
        "trace_id": record.trace_id,
        "as_of": _iso(record.as_of),
        "created_at": _iso(record.created_at),
    }
    if payload:
        # payload 是**数据**不是指令（security.md §六）：只原样返回，由前端转义渲染
        data["payload"] = record.payload
    return data


def _event_summary(record: EventRecord) -> dict[str, Any]:
    return {
        "type": record.type,
        "subject_type": record.subject_type,
        "subject_id": record.subject_id,
        "severity": record.severity,
        "origin": record.origin,
        "trace_id": record.trace_id,
        "created_at": _iso(record.created_at),
    }


def _wake_dict(wake: WakeItem) -> dict[str, Any]:
    return {
        "id": wake.id,
        "agent_id": wake.agent_id,
        "event_id": wake.event_id,
        "priority": wake.priority,
        "status": wake.status,
        "attempts": wake.attempts,
        "run_after": _iso(wake.run_after),
        "claimed_at": _iso(wake.claimed_at),
        "created_at": _iso(wake.created_at),
    }


@dataclass(slots=True)
class ListAdminEvents:
    """事件检索：`total` 与数据页同一条 where，`page` 越界收敛到最后一页。"""

    store: AdminEventStorePort

    async def execute(
        self,
        *,
        types: Sequence[str] | None = None,
        severities: Sequence[int] | None = None,
        agent_id: int | None = None,
        trace_id: str | None = None,
        dedupe_key: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        safe_page, safe_size = clamp(page, page_size)
        total, rows = await self.store.find_events(
            types=types,
            severities=severities,
            agent_id=agent_id,
            trace_id=trace_id,
            dedupe_key=dedupe_key,
            since=since,
            until=until,
            limit=safe_size,
            offset=(safe_page - 1) * safe_size,
        )
        meta = page_meta(safe_page, safe_size, total)
        if meta["page"] != safe_page:
            # 翻过头：按收敛后的页重取，别给前端一片空白
            _, rows = await self.store.find_events(
                types=types,
                severities=severities,
                agent_id=agent_id,
                trace_id=trace_id,
                dedupe_key=dedupe_key,
                since=since,
                until=until,
                limit=safe_size,
                offset=(meta["page"] - 1) * safe_size,
            )
        wakes = await self.store.list_wakes_for_events([row.id for row in rows])
        by_event: dict[int, list[WakeItem]] = {}
        for wake in wakes:
            by_event.setdefault(wake.event_id, []).append(wake)
        items = [
            {**_event_dict(row), "delivery": delivery_summary(by_event.get(row.id, []))}
            for row in rows
        ]
        return {"items": items, **meta}


@dataclass(slots=True)
class GetAdminEvent:
    """事件详情：payload + 订阅命中列表 + 投递三档计数。"""

    store: AdminEventStorePort

    async def execute(self, event_id: int) -> dict[str, Any]:
        record = await self.store.get_event(event_id)
        if record is None:
            raise NotFound(
                "事件不存在", code="event.not_found", detail={"event_id": event_id}
            )
        wakes = await self.store.list_wakes_for_event(event_id)
        return {
            "event": _event_dict(record, payload=True),
            "wakes": [_wake_dict(wake) for wake in wakes],
            "delivery": delivery_summary(wakes),
        }


@dataclass(slots=True)
class ReplayEvent:
    """重放既有事件：按当前订阅重新匹配，命中的 agent 复位或新建唤醒项。

    **不套预算与合并**：重放是人的显式决定（「这条再投一次」），被每日预算裁掉或被
    同类事件合并掉就等于没重放。回灌防护仍然生效——它是安全边界，不是礼貌。
    """

    store: AdminEventStorePort

    async def execute(
        self, event_id: int, *, actor_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or now_utc()
        record = await self.store.get_event(event_id)
        if record is None:
            raise NotFound(
                "事件不存在", code="event.not_found", detail={"event_id": event_id}
            )

        policies = await self.store.list_policies()
        existing = {wake.agent_id: wake for wake in await self.store.list_wakes_for_event(event_id)}
        enqueued: list[int] = []
        reset: list[int] = []
        skipped: list[dict[str, Any]] = []

        for policy in policies:
            outcome = match_subscription(policy, record, now=now)
            if outcome is MatchOutcome.UNSUBSCRIBED or outcome is MatchOutcome.TARGETED_AWAY:
                continue
            if outcome is MatchOutcome.REFLOW:
                skipped.append({"agent_id": policy.agent_id, "reason": outcome.value})
                continue
            wake = existing.get(policy.agent_id)
            if wake is None:
                created = await self.store.enqueue_wake(
                    event_id=record.id,
                    agent_id=policy.agent_id,
                    priority=min(policy.priority, record.severity),
                    run_after=now,
                )
                if created:
                    enqueued.append(policy.agent_id)
                else:
                    skipped.append({"agent_id": policy.agent_id, "reason": "duplicate"})
                continue
            # 已有行（含 done / dead / discarded）：复位成 queued 再投一次
            await self.store.update_wake(
                wake.id,
                status=WakeStatus.QUEUED.value,
                attempts=0,
                run_after=now,
            )
            reset.append(policy.agent_id)

        await self.store.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_REPLAY_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_EVENT,
                subject_id=str(record.id),
                trace_id=record.trace_id,
                detail={
                    "event_id": record.id,
                    "type": record.type,
                    "enqueued": enqueued,
                    "reset": reset,
                    "agents": sorted(set(enqueued) | set(reset)),
                },
            )
        )
        await self.store.commit()
        return {
            "event_id": record.id,
            "enqueued": enqueued,
            "reset": reset,
            "skipped": skipped,
        }


@dataclass(slots=True)
class ListDeadLetters:
    """死信列表：`wake_queue.status='dead'` + 关联事件摘要，attempts 降序。"""

    store: AdminEventStorePort

    async def execute(
        self, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
    ) -> dict[str, Any]:
        safe_page, safe_size = clamp(page, page_size)
        total, rows = await self.store.list_dead_letters(
            limit=safe_size, offset=(safe_page - 1) * safe_size
        )
        meta = page_meta(safe_page, safe_size, total)
        if meta["page"] != safe_page:
            _, rows = await self.store.list_dead_letters(
                limit=safe_size, offset=(meta["page"] - 1) * safe_size
            )
        items = [
            {**_wake_dict(wake), "event": _event_summary(record)} for wake, record in rows
        ]
        return {"items": items, **meta}


@dataclass(slots=True)
class RequeueDeadLetter:
    """重投死信：dead → queued，attempts 清零（重新给满重试额度）。"""

    store: AdminEventStorePort

    async def execute(
        self, wake_id: int, *, actor_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or now_utc()
        wake = await self.store.get_wake(wake_id)
        if wake is None:
            raise NotFound(
                "唤醒项不存在",
                code="event.dead_letter_not_found",
                detail={"wake_id": wake_id},
            )
        if wake.status != WakeStatus.DEAD.value:
            raise Conflict(
                "只有死信可以重投",
                code="event.not_dead",
                detail={"wake_id": wake_id, "status": wake.status},
            )
        await self.store.update_wake(
            wake_id, status=WakeStatus.QUEUED.value, attempts=0, run_after=now
        )
        await self.store.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_DLQ_REQUEUE_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_WAKE,
                subject_id=str(wake_id),
                detail={
                    "wake_id": wake_id,
                    "event_id": wake.event_id,
                    "agent_id": wake.agent_id,
                    "attempts": wake.attempts,
                },
            )
        )
        await self.store.commit()
        return {
            **_wake_dict(wake),
            "status": WakeStatus.QUEUED.value,
            "attempts": 0,
            "run_after": _iso(now),
        }


@dataclass(slots=True)
class DiscardDeadLetter:
    """丢弃死信：dead → discarded（不删行，reason 进审计）。"""

    store: AdminEventStorePort

    async def execute(
        self,
        wake_id: int,
        *,
        reason: str | None,
        actor_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or now_utc()
        text = clean_discard_reason(reason)
        wake = await self.store.get_wake(wake_id)
        if wake is None:
            raise NotFound(
                "唤醒项不存在",
                code="event.dead_letter_not_found",
                detail={"wake_id": wake_id},
            )
        if wake.status != WakeStatus.DEAD.value:
            raise Conflict(
                "只有死信可以丢弃",
                code="event.not_dead",
                detail={"wake_id": wake_id, "status": wake.status},
            )
        await self.store.update_wake(wake_id, status=WakeStatus.DISCARDED.value)
        await self.store.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_DLQ_DISCARD_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_WAKE,
                subject_id=str(wake_id),
                detail={
                    "wake_id": wake_id,
                    "event_id": wake.event_id,
                    "agent_id": wake.agent_id,
                    "attempts": wake.attempts,
                    "reason": text,
                },
            )
        )
        await self.store.commit()
        return {
            **_wake_dict(wake),
            "status": WakeStatus.DISCARDED.value,
            "reason": text,
            "discarded_at": _iso(now),
        }


@dataclass(slots=True)
class PublishAdminEvent:
    """手动发一条事件：复用 `PublishEvent` 全流程，`origin=admin:{actor_id}`。"""

    store: AdminEventStorePort

    async def execute(
        self,
        *,
        event_type: str,
        subject_type: str,
        subject_id: str,
        payload: dict[str, Any] | None,
        dedupe_key: str | None,
        severity: int | None,
        trace_id: str | None,
        as_of: datetime | None,
        actor_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or now_utc()
        # 先卡 severity：P2 是合并级噪音，人工制造没有意义（§3.6）
        allowed_severity = ensure_manual_severity(severity)
        if not is_registered(event_type):
            raise InvalidArgument(
                f"未注册的事件类型 {event_type}",
                code="event.type_not_registered",
                detail={"type": event_type},
            )
        if not subject_type or not subject_id:
            raise InvalidArgument(
                "subject_type 与 subject_id 必填", code="event.subject_required"
            )
        event = NewEvent(
            type=event_type,
            subject_type=subject_type,
            subject_id=subject_id,
            payload=dict(payload or {}),
            dedupe_key=dedupe_key or "",
            origin=f"admin:{actor_id}",
            severity=allowed_severity,
            trace_id=trace_id or "",
            as_of=as_of or now,
        )
        receipt = await PublishEvent(self.store).execute(event, now=now, commit=False)
        await self.store.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_PUBLISH_ACTION,
                result="success",
                subject_type=AUDIT_SUBJECT_EVENT,
                subject_id=str(receipt.event.id),
                trace_id=receipt.event.trace_id,
                detail={
                    "type": event_type,
                    "severity": allowed_severity,
                    "created": receipt.created,
                    "woken_agents": receipt.woken_agents,
                    "skipped_agents": receipt.skipped_agents,
                },
            )
        )
        await self.store.commit()
        return {
            "event": _event_dict(receipt.event, payload=True),
            "created": receipt.created,
            "woken_agents": receipt.woken_agents,
            "skipped_agents": receipt.skipped_agents,
        }
