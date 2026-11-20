"""发布事件用例：幂等落库 + 订阅匹配 + 入队（`docs/agent-bridge.md` §4-5）。

一条事件发布要过五道关：
1. **类型注册**：type 必须来自 `event-catalog.md`（未注册直接拒绝，防自造同义词）；
2. **幂等**：`dedupe_key` 唯一，重复发布返回首次事件、不重复入队；
3. **订阅匹配**：`wake_policy.on` 精确 / `market.*` 通配 + `where` 条件过滤；
4. **回灌防护**：`origin=agent:{id}` 的事件 60 秒内不回灌同 agent（防自激）；
5. **注意力预算**：超每日唤醒配额只投 P0，P1/P2 丢弃（防刷屏）。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from app.shared.events.domain.catalog import (
    SCHEDULE_TYPES,
    is_registered,
    match_type,
    severity_of,
)
from app.shared.events.domain.models import (
    NewEvent,
    PublishReceipt,
    WakePolicyRecord,
)
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.time import CN_TZ, now_utc

# 回灌防护窗口（`security.md` §四：agent 自激）
REFLOW_GUARD_SECONDS = 60
# 默认每日唤醒预算（`agent-cycle-and-arena.md` §5 注意力预算）
DEFAULT_MAX_WAKES_PER_DAY = 100


def _day_start(moment: datetime) -> datetime:
    """当日 00:00（上海），用于统计每日预算。"""
    local = moment.astimezone(CN_TZ)
    return datetime.combine(local.date(), time.min, tzinfo=CN_TZ)


def _where_matches(payload: dict[str, Any], where: dict[str, Any]) -> bool:
    """`where` 过滤：支持等值、`{"in": [...]}`、`{"gte"/"lte"/"gt"/"lt": 值}`。"""
    for key, expected in where.items():
        actual = payload.get(key)
        if isinstance(expected, dict):
            if "in" in expected and actual not in expected["in"]:
                return False
            for op, bound in expected.items():
                if op == "in":
                    continue
                try:
                    if op == "gte" and not actual >= bound:  # type: ignore[operator]
                        return False
                    if op == "lte" and not actual <= bound:  # type: ignore[operator]
                        return False
                    if op == "gt" and not actual > bound:  # type: ignore[operator]
                        return False
                    if op == "lt" and not actual < bound:  # type: ignore[operator]
                        return False
                except TypeError:
                    return False
            continue
        if actual != expected:
            return False
    return True


def _targeted_away(payload: dict[str, Any], agent_id: int) -> bool:
    """payload 带 `target_agent_id` 时是定向事件，只投给指定 agent。"""
    target = payload.get("target_agent_id")
    if target is None:
        return False
    try:
        return int(target) != int(agent_id)
    except (TypeError, ValueError):
        return False


def _is_reflow(policy: WakePolicyRecord, event, now: datetime) -> bool:
    """agent 自己发的事件 60 秒内不回灌给同一 agent。"""
    if event.origin != f"agent:{policy.agent_id}":
        return False
    return (now - event.created_at).total_seconds() < REFLOW_GUARD_SECONDS


@dataclass(slots=True)
class PublishEvent:
    """发布一条事件，返回投递回执。"""

    store: EventStorePort

    async def execute(
        self,
        event: NewEvent,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> PublishReceipt:
        """发布一条事件。`commit=False` 用于「调用方自己管事务」的场景（如撮合成交同事务投事件）。"""
        now = now or now_utc()
        if not event.type:
            raise InvalidArgument("事件 type 必填")
        if not is_registered(event.type):
            raise InvalidArgument(
                f"未注册的事件类型 {event.type}，先在 docs/event-catalog.md 登记",
                detail={"type": event.type, "known": sorted(SCHEDULE_TYPES)[:0]},
            )
        # agent 不能自建 schedule tick（否则可无限自唤醒）
        if event.type in SCHEDULE_TYPES and event.origin.startswith("agent:"):
            raise Forbidden("agent 不能自建 schedule 事件（防自激）")

        record, created = await self.store.append(
            NewEvent(
                type=event.type,
                subject_type=event.subject_type,
                subject_id=event.subject_id,
                payload=event.payload,
                dedupe_key=event.dedupe_key or f"{event.type}:{event.subject_id}:{uuid.uuid4().hex}",
                origin=event.origin or "rule",
                severity=event.severity if event.severity is not None else severity_of(event.type),
                trace_id=event.trace_id,
                as_of=event.as_of or now,
            )
        )
        if not created:
            # 幂等命中：同 dedupe_key 已经发过，不再入队
            if commit:
                await self.store.commit()
            return PublishReceipt(event=record, created=False, woken_agents=[], skipped_agents=[])

        policies = await self.store.list_policies()
        woken: list[int] = []
        skipped: list[int] = []
        for policy in policies:
            if not any(match_type(pattern, record.type) for pattern in policy.subscribe_on):
                continue
            if policy.subscribe_where and not _where_matches(record.payload, policy.subscribe_where):
                continue
            # 定向投递：payload.target_agent_id 存在时只唤醒该 agent（如 human.directive）
            if _targeted_away(record.payload, policy.agent_id):
                continue
            if _is_reflow(policy, record, now):
                skipped.append(policy.agent_id)
                continue
            # 预算裁剪：P0 永远投递，P1/P2 超预算丢弃
            budget_limit = int(
                policy.budget.get("max_wakes_per_day", DEFAULT_MAX_WAKES_PER_DAY)
            )
            if record.severity != 0 and budget_limit > 0:
                used = await self.store.count_wakes_since(
                    policy.agent_id, _day_start(now)
                )
                if used >= budget_limit:
                    skipped.append(policy.agent_id)
                    continue
            # 合并：P1/P2 同类事件只留一条未认领的唤醒（agent 醒来后读事件流看全量）
            if record.severity != 0 and await self.store.has_pending_wake(
                policy.agent_id, record.type
            ):
                skipped.append(policy.agent_id)
                continue
            enqueued = await self.store.enqueue_wake(
                event_id=record.id,
                agent_id=policy.agent_id,
                priority=min(policy.priority, record.severity),
                run_after=now + timedelta(seconds=int(policy.budget.get("coalesce_ms", 0)) / 1000),
            )
            if enqueued:
                woken.append(policy.agent_id)
            else:
                skipped.append(policy.agent_id)
        if commit:
            await self.store.commit()
        return PublishReceipt(
            event=record, created=True, woken_agents=woken, skipped_agents=skipped
        )
