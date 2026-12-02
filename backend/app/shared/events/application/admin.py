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
from uuid import UUID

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
from app.shared.events.domain.catalog import EVENT_LABELS, is_registered
from app.shared.events.domain.market_feed import MARKET_FEED, same_window
from app.shared.events.domain.matching import (
    MatchOutcome,
    expand_patterns,
    match_subscription,
    subscription_covers,
)
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    WakeItem,
    WakePolicyRecord,
    WakeStatus,
)
from app.shared.events.domain.ports import (
    AccountAudiencePort,
    AgentDirectoryPort,
    EventStorePort,
)
from app.shared.events.domain.priority import wake_priority
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, clamp, page_meta
from app.shared.kernel.time import now_utc, to_beijing_iso

# 详情页「最近唤醒」的条数：够回答「上次唤醒是什么时候、成没成」，不撑爆面板。
RECENT_WAKE_LIMIT = 10


class AdminEventStorePort(EventStorePort, Protocol):
    """后台需要的额外能力：审计落库（与 `ConfigRepositoryPort` 同口径）。"""

    async def add_audit(self, record: AuditRecord) -> None: ...


def _iso(moment: datetime | None) -> str | None:
    return to_beijing_iso(moment) if moment is not None else None


def _type_label(event_type: str) -> dict[str, str]:
    """`type_label` / `type_description`：界面显示中文，`type` 原样保留给排查。"""
    label = EVENT_LABELS.get(event_type)
    return {
        "type_label": label.name if label is not None else event_type,
        "type_description": label.description if label is not None else "",
    }


def _event_dict(record: EventRecord, *, payload: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": record.id,
        "type": record.type,
        **_type_label(record.type),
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
        **_type_label(record.type),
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
        agent_id: UUID | None = None,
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
            # 重放要让管理员看见「为什么没投」：级别下限过滤也进 skipped 明细。
            if outcome is MatchOutcome.SEVERITY_FILTERED:
                skipped.append({"agent_id": policy.agent_id, "reason": outcome.value})
                continue
            if outcome is MatchOutcome.REFLOW:
                skipped.append({"agent_id": policy.agent_id, "reason": outcome.value})
                continue
            wake = existing.get(policy.agent_id)
            if record.type == MARKET_FEED and not same_window(record.as_of, now):
                skipped.append({"agent_id": policy.agent_id, "reason": "expired"})
                continue
            if wake is None:
                enqueue = self.store.enqueue_news_batch if record.type == MARKET_FEED else self.store.enqueue_wake
                created = await enqueue(
                    event_id=record.id,
                    agent_id=policy.agent_id,
                    priority=wake_priority(policy.priority, record.severity),
                    run_after=now,
                )
                if created:
                    enqueued.append(policy.agent_id)
                else:
                    skipped.append({"agent_id": policy.agent_id, "reason": "duplicate"})
                continue
            if wake.item_receipts and wake.status == "done":
                skipped.append({"agent_id": policy.agent_id, "reason": "already_completed"})
                continue
            if (wake.item_receipts or record.type in {"market.news_flash", MARKET_FEED}) and wake.status in ("queued", "claimed", "running"):
                skipped.append({"agent_id": policy.agent_id, "reason": "already_pending"})
                continue
            # 已有行（含 done / dead / discarded）：复位成 queued 再投一次。
            # 优先级按当前刻度重算——旧行可能还是「P 级直接落库」时代的值。
            await self.store.update_wake(
                wake.id,
                status=WakeStatus.QUEUED.value,
                attempts=0,
                run_after=now,
                priority=wake_priority(policy.priority, record.severity),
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
    audience: AccountAudiencePort | None = None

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
        receipt = await PublishEvent(self.store, audience=self.audience).execute(
            event, now=now, commit=False
        )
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


# ----------------------------------------------------------------- 订阅（只读）


def _subscription_dict(
    policy: WakePolicyRecord,
    *,
    agent_name: str | None,
    agent_status: str | None,
    subscribed_to_event_type: bool | None = None,
) -> dict[str, Any]:
    """订阅行的展示形态。`subscribed_to_event_type` 三态：`True` 已按类型过滤 /
    `None` 没传类型——**不给 `false`**，那会让「没筛选」看起来像「不订阅」。"""
    return {
        "agent_id": policy.agent_id,
        "agent_name": agent_name,
        "agent_status": agent_status,
        "on": list(policy.subscribe_on),
        "priority": policy.priority,
        "budget": policy.budget,
        "where": policy.subscribe_where,
        "subscribed_to_event_type": subscribed_to_event_type,
    }


@dataclass(slots=True)
class ListSubscriptions:
    """跨 agent 的订阅清单；传 `event_type` 时只返回会命中它的订阅。

    这是**订阅清单**，不是 agent 清单：`wake_policy` 没有行的 agent（从没配过订阅）
    不出现——「没配」和「配了空列表」在后台是两件不同的事，混在一起会让管理员
    去追一个根本不存在的 agent。

    **`agent` 行已不存在的订阅默认不返回**（`include_orphans=False`）：agent 行没了，
    这条订阅不可能再唤醒任何人，出现在「谁订阅了 X」里只是噪声。隐藏但告知——
    响应带 `orphan_count`，管理员知道有多少条被挡掉了，不会以为数据丢了。
    `include_orphans=True` 时照样返回（`agent_name`/`agent_status` 为 `null`），
    供排查残留。

    过滤、排序、分页都在内存里做（`wake_policy` 一个 agent 一行，量级是几十），
    因为「是否命中某事件类型」含通配展开，SQL 表达不出来——规则只在
    `domain/matching.py` 里有一份。
    """

    store: AdminEventStorePort
    directory: AgentDirectoryPort

    async def execute(
        self,
        *,
        event_type: str | None = None,
        has_budget: bool | None = None,
        include_orphans: bool = False,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        now = now_utc()
        policies = await self.store.list_policies()
        if event_type is not None:
            policies = [
                policy
                for policy in policies
                if subscription_covers(policy, event_type, now=now)
            ]
        if has_budget is not None:
            policies = [policy for policy in policies if bool(policy.budget) is has_budget]
        # 稳定顺序：`list_policies` 没保证顺序，翻页会漂
        policies.sort(key=lambda policy: policy.agent_id)

        # 一次批量取身份：既是展示名字，也是孤儿判据（`agent` 行不存在 → 没名字）。
        # 必须查完整个筛选集再分页，否则 `orphan_count` / `total` 只会反映当前页。
        agents = await self.directory.get_many(
            [policy.agent_id for policy in policies]
        )
        orphans = [policy for policy in policies if policy.agent_id not in agents]
        visible = policies if include_orphans else [
            policy for policy in policies if policy.agent_id in agents
        ]

        safe_page, safe_size = clamp(page, page_size)
        meta = page_meta(safe_page, safe_size, len(visible))
        start = (meta["page"] - 1) * safe_size
        paged = visible[start : start + safe_size]

        items = [
            _subscription_dict(
                policy,
                agent_name=agents[policy.agent_id].name
                if policy.agent_id in agents
                else None,
                agent_status=agents[policy.agent_id].status
                if policy.agent_id in agents
                else None,
                subscribed_to_event_type=True if event_type is not None else None,
            )
            for policy in paged
        ]
        return {"items": items, "orphan_count": len(orphans), **meta}


@dataclass(slots=True)
class GetSubscription:
    """单个 agent 的订阅详情 + 通配展开 + 最近唤醒。

    - `matched_event_types`：`on` 里的通配展开成注册表里真实存在的类型，回答
      「`market.*` 到底覆盖了哪些」；
    - `recent_wakes`：该 agent 最近 `RECENT_WAKE_LIMIT` 条唤醒项（id 倒序），
      回答「上次唤醒是什么时候、成没成」；
    - 没有 `wake_policy` 行 → 404 `subscription.not_found`：返回空对象会把
      「这个 agent 没配订阅」和「这个 agent 不存在」压成同一个答案。
    """

    store: AdminEventStorePort
    directory: AgentDirectoryPort

    async def execute(self, *, agent_id: UUID) -> dict[str, Any]:
        policies = await self.store.list_policies(agent_ids=[agent_id])
        policy = policies[0] if policies else None
        if policy is None:
            raise NotFound(
                "该 agent 没有配置订阅",
                code="subscription.not_found",
                detail={"agent_id": agent_id},
            )
        agents = await self.directory.get_many([agent_id])
        summary = agents.get(agent_id)
        wakes = await self.store.list_wakes(
            agent_id=agent_id, limit=RECENT_WAKE_LIMIT
        )
        return {
            "agent_id": policy.agent_id,
            "agent_name": summary.name if summary is not None else None,
            "agent_status": summary.status if summary is not None else None,
            "on": list(policy.subscribe_on),
            "priority": policy.priority,
            "budget": policy.budget,
            "where": policy.subscribe_where,
            "matched_event_types": expand_patterns(policy.subscribe_on),
            "recent_wakes": [_wake_dict(wake) for wake in wakes],
        }
