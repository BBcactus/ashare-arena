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
from app.shared.events.application.publish import PublishEvent, scoped_agent_ids
from app.shared.events.domain.admin import (
    AUDIT_DLQ_DISCARD_ACTION,
    AUDIT_DLQ_REQUEUE_ACTION,
    AUDIT_PUBLISH_ACTION,
    AUDIT_REPLAY_ACTION,
    AUDIT_SUBJECT_EVENT,
    AUDIT_SUBJECT_WAKE,
    DELIVERED_STATUSES,
    FAILED_STATUSES,
    SKIPPED_STATUSES,
    clean_discard_reason,
    delivery_gate_reason,
    delivery_summary,
    ensure_manual_severity,
    is_delivery_candidate,
)
from app.shared.events.domain.catalog import EVENT_LABELS, is_registered
from app.shared.events.domain.market_feed import MARKET_FEED, same_window
from app.shared.events.domain.matching import (
    MatchOutcome,
    expand_patterns,
    match_subscription,
    matched_pattern,
    subscription_covers,
)
from app.shared.events.domain.models import (
    DeliveryRecord,
    EventRecord,
    NewEvent,
    RunRecord,
    RunState,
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

    #: 发布时落表的跳过原因（`subscription_skip`）：未订阅 / 定向排除等四种没有行。
    async def list_skips_for_event(self, event_id: int) -> dict[UUID, str]: ...

    #: `news_batch_event` 的事件级回执（只含已落 outcome 的成员）。
    async def receipts_for_event(self, event_id: int) -> dict[UUID, dict]: ...

    #: 批量取 `wake:{id}` 会话的运行账，供「投递 → 运行」两跳 join 用。
    async def list_runs_by_session_ids(
        self, session_ids: Sequence[str]
    ) -> list[RunRecord]: ...

    #: 时间窗内的记忆产出（笔记 / 计划 / 议程），跨 agent 批量只读。
    async def list_agent_outputs(
        self, agent_ids: Sequence[UUID], *, since: datetime, until: datetime
    ) -> list[dict[str, Any]]: ...

    #: 这条事件的投递账本行（默认只看 agent：唤醒记录并排展示的「投过了没」）。
    async def list_deliveries_for_event(
        self, event_id: int, *, kinds: Sequence[str] = ("agent",)
    ) -> list[DeliveryRecord]: ...


def _iso(moment: datetime | None) -> str | None:
    return to_beijing_iso(moment) if moment is not None else None


def _consumer_uuid(consumer_id: str) -> UUID | None:
    """账本的 `consumer_id` 是字符串（`str(uuid)`）；非法的不是 agent 行，跳过。"""
    try:
        return UUID(consumer_id)
    except ValueError:
        return None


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


#: 发布时落表的七种跳过原因由 `subscription_skip` 提供；未订阅 / 定向排除 / 级别上限 /
#: 赛内收敛四种不落表，按当前订阅重算（规则在 `domain/admin.delivery_gate_reason`）。
def _delivery_row(
    agent_id: UUID,
    *,
    event_type: str,
    policy: WakePolicyRecord | None,
    outcome: MatchOutcome | None,
    candidate: bool,
    wake: WakeItem | None,
    skip_reason: str | None,
    scoped_agents: set[UUID] | None,
    ledger: DeliveryRecord | None = None,
) -> dict[str, Any]:
    """一行 = 一个候选消费者。`_wake` 是内部句柄，补完运行账后弹出。"""
    # 当前策略给的闸门原因优先：matched 本来就是「按当前订阅重算」，闸门与它同口径。
    gate_reason = delivery_gate_reason(
        outcome,
        agent_id=agent_id,
        scoped_agents=scoped_agents,
        stored_reason=skip_reason,
    )
    return {
        "agent": {
            "id": agent_id,
            "name": None,
            "status": None,
            "owner_username": None,
        },
        "matched": {
            # covered 只表示「订阅的 on 覆盖了类型」；where / 级别 / 定向 / 收敛是 gate 列。
            "covered": candidate,
            "pattern": matched_pattern(policy, event_type)
            if candidate and policy is not None
            else None,
            "source": "current_policy",
        },
        "gate": {"reason": gate_reason, "detail": None},
        "delivery": _delivery_view(wake, ledger),
        "run": None,
        "receipt": None,
        "_wake": wake,
    }


#: 账本五态 → 唤醒状态词汇。前端 `StatusBadge` 与 `_delivery_rollup` 都按唤醒词汇
#: 计数；账本原值另放 `ledger_status`，两种口径不互相污染。
_LEDGER_STATUS = {
    "delivered": "queued",
    "claimed": "claimed",
    "acked": "done",
    "consumed": "done",
    "skipped": "skipped",
    "failed": "dead",
}


def _delivery_view(
    wake: WakeItem | None, ledger: DeliveryRecord | None
) -> dict[str, Any] | None:
    """投递列：唤醒项是执行真相，账本行是「投过没、回执没」的事实（item 425）。

    唤醒项还在时以它为准（`via="subscription"`），账本只可能是同一状态或 Phase 1
    的缺口；唤醒项已被合并/清理（`wake_queue` 行随合并删除）时才回落到账本行
    （`via="ledger"`），如实展示，不凭空造唤醒。
    """
    if wake is not None:
        return {
            "wake_id": wake.id,
            "status": wake.status,
            "queued_at": _iso(wake.created_at),
            "claimed_at": _iso(wake.claimed_at),
            "attempts": wake.attempts,
            "via": "subscription",
        }
    if ledger is None:
        return None
    return {
        "wake_id": ledger.wake_id,
        "status": _LEDGER_STATUS.get(ledger.status, ledger.status),
        "queued_at": _iso(ledger.delivered_at),
        "claimed_at": _iso(ledger.claimed_at),
        "attempts": ledger.attempts,
        "via": "ledger",
        "ledger_status": ledger.status,
        "acknowledged_at": _iso(ledger.acked_at),
    }


def _delivery_order(row: dict[str, Any]) -> tuple[int, str]:
    """有投递记录的排前面（按唤醒 id），其次有闸门原因的，最后是「该投却没记录」。"""
    wake = row["delivery"]
    if wake is not None:
        return (0, f"{(wake['wake_id'] or 0):012d}")
    if row["gate"]["reason"] is not None:
        return (1, str(row["agent"]["id"]))
    return (2, str(row["agent"]["id"]))


def _delivery_rollup(rows: list[dict[str, Any]]) -> dict[str, int]:
    """描述性计数：同一行可能同时算进 candidates 与 skipped，语义见用例 docstring。"""
    summary = {"candidates": 0, "delivered": 0, "skipped": 0, "failed": 0, "no_wake": 0}
    for row in rows:
        if row["matched"]["covered"]:
            summary["candidates"] += 1
        delivery = row["delivery"]
        gate = row["gate"]["reason"]
        if delivery is not None:
            status = delivery["status"]
            if status in DELIVERED_STATUSES:
                summary["delivered"] += 1
            elif status in FAILED_STATUSES:
                summary["failed"] += 1
            elif status in SKIPPED_STATUSES:
                summary["skipped"] += 1
        elif gate is not None:
            summary["skipped"] += 1
        elif row["matched"]["covered"]:
            summary["no_wake"] += 1
    return summary


def _window_for_wake(
    *,
    wake_id: int,
    runs: list[RunRecord],
    siblings: list[RunRecord],
    now: datetime,
) -> tuple[RunRecord, datetime, datetime] | None:
    """一次唤醒的当前运行 + 产出时间窗：优先 running，否则最新一条（同 `get_run_by_session`）。

    产出没有事件外键，只能按时间窗近似归属；窗口上界截到该 agent 下一轮开始，
    否则「这一轮」会把之后几轮的笔记都吞进来。界面措辞写「该轮时间窗内」。
    """
    if not runs:
        return None
    running = [run for run in runs if run.state == RunState.RUNNING.value]
    run = max(running or runs, key=lambda item: item.id)
    later = sorted(
        (other.started_at for other in siblings if other.started_at > run.started_at),
    )
    upper = run.ended_at or (later[0] if later else now)
    return run, run.started_at, upper


def _run_dict(run: RunRecord, *, outputs: list[dict[str, Any]]) -> dict[str, Any]:
    duration_ms = (
        max(0, int((run.ended_at - run.started_at).total_seconds() * 1000))
        if run.ended_at is not None
        else None
    )
    return {
        "run_id": run.id,
        "state": run.state,
        "outcome": run.outcome,
        "started_at": _iso(run.started_at),
        "ended_at": _iso(run.ended_at),
        "duration_ms": duration_ms,
        "token_used": run.token_used,
        "outputs": [
            {
                "kind": item["kind"],
                "id": item["id"],
                "title": item["title"],
                "at": _iso(item["at"]),
            }
            for item in outputs
        ],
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
class GetAdminEventDelivery:
    """一条事件的完整闭环：事实 → 候选 → 闸门 → 投递 → 运行 → 产出 → 回执。

    **诚实边界（设计文档 §4.4）**：`matched` 与四种闸门（未订阅 / 定向排除 / 级别上限 /
    赛内收敛）都是**按当前订阅重算**的，不是发布时刻的历史真相，接口一律标
    `source="current_policy"`，界面必须标注。这四种原因发布时根本没有落表
    （`subscription_skip` 只记七种），只能按 `wake_policy` + 当前账户绑定反推。
    重算范围刻意收窄：只列「当前 `on` 覆盖事件类型」的 agent（`is_delivery_candidate`）
    与有唤醒/跳过历史的 agent；完全没订阅相关类型的 agent 不列，否则一条
    `market.limit_up` 会把全平台 agent 拖进矩阵。有唤醒项的行仍按真实 `wake_queue`
    展示——重算与历史不一致时，两列会同时出现，这本身就是要让管理员看到的信息。

    `summary` 只做描述性计数（不是分区）：pending 行不进入 delivered/skipped/failed，
    `no_wake` 专指「当前订阅覆盖、却既没有唤醒项也没有闸门原因」的历史缺口。
    """

    store: AdminEventStorePort
    directory: AgentDirectoryPort
    #: 账户收敛事件按当前绑定重算「赛内收敛」；None 时按广播回落（与发布侧一致）。
    audience: AccountAudiencePort | None = None

    async def execute(self, event_id: int, *, limit: int = 50) -> dict[str, Any]:
        record = await self.store.get_event(event_id)
        if record is None:
            raise NotFound(
                "事件不存在", code="event.not_found", detail={"event_id": event_id}
            )
        now = now_utc()
        policies = {
            policy.agent_id: policy for policy in await self.store.list_policies()
        }
        wakes = await self.store.list_wakes_for_event(event_id)
        skip_reasons = await self.store.list_skips_for_event(event_id)
        # 投递账本（item 425）：agent 行与唤醒项同源，唤醒被合并掉后仍留在这里。
        ledger = {
            agent_id: delivery
            for delivery in await self.store.list_deliveries_for_event(event_id)
            if (agent_id := _consumer_uuid(delivery.consumer_id)) is not None
        }
        wakes_by_agent = {wake.agent_id: wake for wake in wakes}
        candidates = {
            agent_id
            for agent_id, policy in policies.items()
            if is_delivery_candidate(policy, record.type, now=now)
        }
        # 历史行（有唤醒/跳过/账本、但当前已退订）也要算当前结论，才能显示「现在为什么不会再投」。
        agent_ids = (
            candidates | set(wakes_by_agent) | set(skip_reasons) | set(ledger)
        )
        outcomes = {
            agent_id: match_subscription(policies[agent_id], record, now=now)
            for agent_id in agent_ids
            if agent_id in policies
        }
        scoped_agents = (
            await scoped_agent_ids(record, self.audience) if agent_ids else None
        )

        rows = [
            _delivery_row(
                agent_id,
                event_type=record.type,
                policy=policies.get(agent_id),
                outcome=outcomes.get(agent_id),
                candidate=agent_id in candidates,
                wake=wakes_by_agent.get(agent_id),
                skip_reason=skip_reasons.get(agent_id),
                scoped_agents=scoped_agents,
                ledger=ledger.get(agent_id),
            )
            for agent_id in agent_ids
        ]
        rows.sort(key=_delivery_order)
        summary = _delivery_rollup(rows)
        page = rows[: max(1, limit)]
        await self._enrich(page, event_id=event_id, now=now)
        return {
            "event": _event_dict(record, payload=True),
            "rows": page,
            "summary": summary,
        }

    async def _enrich(
        self, rows: list[dict[str, Any]], *, event_id: int, now: datetime
    ) -> None:
        """把 agent 身份、运行账、产出、事件级回执补到页内的行上（全部批量）。"""
        if not rows:
            return
        agent_ids = [row["agent"]["id"] for row in rows]
        infos = await self.directory.get_many(agent_ids)
        for row in rows:
            info = infos.get(row["agent"]["id"])
            if info is not None:
                row["agent"]["name"] = info.name
                row["agent"]["status"] = info.status
                row["agent"]["owner_username"] = info.owner_username

        sessions: list[str] = []
        page_wakes: dict[UUID, WakeItem] = {}
        for row in rows:
            wake = row.pop("_wake", None)
            if wake is not None:
                page_wakes[row["agent"]["id"]] = wake
                sessions.append(f"wake:{wake.id}")
        runs = await self.store.list_runs_by_session_ids(sessions)
        runs_by_session: dict[str, list[RunRecord]] = {}
        for run in runs:
            runs_by_session.setdefault(run.session_id, []).append(run)

        outputs = await self.store.list_agent_outputs(
            agent_ids,
            since=min((run.started_at for run in runs), default=now),
            until=now,
        )
        outputs_by_agent: dict[UUID, list[dict[str, Any]]] = {}
        for item in outputs:
            outputs_by_agent.setdefault(item["agent_id"], []).append(item)

        receipts = await self.store.receipts_for_event(event_id)
        for row in rows:
            agent_id = row["agent"]["id"]
            row["receipt"] = receipts.get(agent_id)
            wake = page_wakes.get(agent_id)
            if wake is None:
                continue
            window = _window_for_wake(
                wake_id=wake.id,
                runs=runs_by_session.get(f"wake:{wake.id}", []),
                siblings=[run for run in runs if run.agent_id == agent_id],
                now=now,
            )
            if window is None:
                continue
            run, lower, upper = window
            row["run"] = _run_dict(
                run,
                outputs=[
                    item
                    for item in outputs_by_agent.get(agent_id, [])
                    if lower <= item["at"] <= upper
                ],
            )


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
            # 重放要让管理员看见「为什么没投」：级别上限过滤也进 skipped 明细。
            if outcome is MatchOutcome.SEVERITY_CAPPED:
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
