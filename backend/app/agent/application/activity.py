"""agent 活动流：把「被谁唤醒、做了什么、留下什么」拼成一条时间线给 owner 看。

对话页的右边那一栏就是它——owner 不该只看到聊天气泡，还要看到 agent 在盘中被什么事件叫醒、
醒来后记了什么笔记、计划怎么变的。这里只做**读取聚合**，不产生任何副作用。

一条活动要能回答四个问题（`docs/agent-lifecycle.md` §7.3）：
1. 哪一类（`category`：交易 / 行情 / 风控 / 计划 / 记忆 / 系统）；
2. 具体是什么（`title` + `detail`）；
3. 关联到谁（`related`：股票代码 / 订单号 / 比赛 / 笔记 / 计划）；
4. 上下游是什么（`trace_id` + `event_id`，详情面板再拉同 trace 链路）。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.domain.render import render_event, render_wake
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import clamp, page_fact
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_cn

MAX_ACTIVITY_ITEMS = 200


class ActivityCategory(StrEnum):
    """活动分类：前端左侧筛选栏的取值，也是 `?category=` 的合法值。"""

    TRADE = "trade"
    MARKET = "market"
    RISK = "risk"
    PLAN = "plan"
    MEMORY = "memory"
    SYSTEM = "system"


#: 事件类型前缀 → 分类。前缀没登记就落 `system`——**不要**在业务代码里另起一套判断。
_PREFIX_CATEGORY: dict[str, ActivityCategory] = {
    "trading.": ActivityCategory.TRADE,
    "market.": ActivityCategory.MARKET,
    "quote.": ActivityCategory.MARKET,
    "kline.": ActivityCategory.MARKET,
    "risk.": ActivityCategory.RISK,
    "plan.": ActivityCategory.PLAN,
    "agent.plan": ActivityCategory.PLAN,
    "agenda.": ActivityCategory.PLAN,
    "agent.agenda": ActivityCategory.PLAN,
    "note.": ActivityCategory.MEMORY,
    "memory.": ActivityCategory.MEMORY,
    "agent.note": ActivityCategory.MEMORY,
}

# 标题一律走 `shared/events/domain/render.render_event`：同一事件在活动流 / 历史 /
# 日历里必须叫同一个名字，这里不维护第二份中文名（CLAUDE.md 铁律 3）。

#: payload 里能直接点开的关联对象（key → 中文名）。顺序即展示顺序。
_RELATED_KEYS: tuple[tuple[str, str], ...] = (
    ("code", "股票"),
    ("symbol", "股票"),
    ("order_id", "订单"),
    ("trade_id", "成交"),
    ("contest_id", "比赛"),
    ("note_id", "笔记"),
    ("plan_id", "计划"),
    ("agenda_id", "议程"),
    ("account_id", "账户"),
    ("agent_id", "agent"),
)


def category_of(event_type: str) -> ActivityCategory:
    """事件类型 → 分类（前缀最长匹配，没登记落 system）。"""
    text = (event_type or "").strip()
    for prefix in sorted(_PREFIX_CATEGORY, key=len, reverse=True):
        if text.startswith(prefix):
            return _PREFIX_CATEGORY[prefix]
    return ActivityCategory.SYSTEM


def category_prefixes(category: ActivityCategory | str) -> tuple[str, ...]:
    """分类 → 事件类型前缀（与 `category_of` 同源，别另起一套映射）。"""
    target = ActivityCategory(str(category))
    return tuple(prefix for prefix, item in _PREFIX_CATEGORY.items() if item == target)


def category_filter(
    category: str | None,
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None]:
    """`?category=` → (包含前缀, 排除前缀)，None = 不过滤。

    `system` 是兜底分类（没登记前缀的事件都归它），所以它走排除而不是包含；
    非法取值抛 `InvalidArgument`，避免前端拼错时静默返回全量。
    """
    if category is None or not str(category).strip():
        return None, None
    value = str(category).strip().lower()
    if value not in {item.value for item in ActivityCategory}:
        raise InvalidArgument(
            "category 只能是 trade / market / risk / plan / memory / system",
            detail={"category": category},
        )
    if value == ActivityCategory.SYSTEM.value:
        return None, tuple(_PREFIX_CATEGORY)
    return category_prefixes(value), None


def related(payload: dict[str, Any]) -> list[dict[str, str]]:
    """从 payload 抽出可点开的关联对象（去重、不递归）。"""
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for key, label in _RELATED_KEYS:
        value = payload.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        text = str(value)
        if not text or (label, text) in seen:
            continue
        seen.add((label, text))
        items.append({"type": key, "label": label, "value": text})
    return items


def event_item(event: EventRecord) -> dict[str, Any]:
    title, summary = render_event(event.type, event.payload)
    return {
        "kind": "event",
        "category": str(category_of(event.type)),
        "at": to_cn(event.as_of).isoformat(),
        "title": title,
        "detail": {
            "type": event.type,
            "summary": summary,
            "severity": event.severity,
            "origin": event.origin,
            "subject_type": event.subject_type,
            "subject_id": event.subject_id,
            "payload": event.payload,
        },
        "event_id": event.id,
        "trace_id": event.trace_id or None,
        "severity": event.severity,
        "event_type": event.type,
        "subject": {"type": event.subject_type, "id": event.subject_id},
        "related": related(event.payload),
    }


def _wake_item(wake, run: RunRecord | None, event: EventRecord | None) -> dict[str, Any]:
    """一次唤醒 = 一条事件 + 一条队列项（+ 可能有一本运行账）。"""
    payload = event.payload if event is not None else {}
    at = wake.created_at or (run.started_at if run is not None else None) or now_cn()
    if event is not None:
        rendered_title, rendered_summary = render_event(event.type, event.payload)
    else:
        # 没有源事件（历史数据 / 投递失败）时退回运行账自己的状态，不编事件名
        rendered_title, rendered_summary = render_wake(
            origin=run.origin if run is not None else None,
            state=run.state if run is not None else None,
            outcome=run.outcome if run is not None else None,
        )
    return {
        "kind": "wake",
        "category": str(
            category_of(event.type) if event is not None else ActivityCategory.SYSTEM
        ),
        "at": to_cn(at).isoformat(),
        "title": f"被唤醒 · {rendered_title}",
        "detail": {
            "summary": rendered_summary,
            "wake_id": wake.id,
            "session_id": run.session_id if run is not None else None,
            "status": wake.status,
            "attempts": wake.attempts,
            "priority": wake.priority,
            "state": run.state if run is not None else None,
            "outcome": run.outcome if run is not None else None,
            "origin": run.origin if run is not None else None,
            "access": run.access if run is not None else None,
            "ended_at": (
                to_cn(run.ended_at).isoformat()
                if run is not None and run.ended_at
                else None
            ),
            "payload": payload,
        },
        "event_id": event.id if event is not None else None,
        "trace_id": (event.trace_id or None) if event is not None else None,
        "severity": event.severity if event is not None else None,
        "event_type": event.type if event is not None else None,
        "subject": (
            {"type": event.subject_type, "id": event.subject_id}
            if event is not None
            else None
        ),
        "related": related(payload),
    }


def _normalize_category(category: str | None) -> str:
    """`?category=` → 合法分类值；空 / 非法都退化成「不过滤」。"""
    wanted = (category or "").strip().lower()
    if wanted and wanted not in {item.value for item in ActivityCategory}:
        return ""
    return wanted


async def _collect_activity(
    agents: AgentRepositoryPort,
    events: EventStorePort,
    agent_id: UUID,
    limit: int,
    wanted: str,
) -> list[dict[str, Any]]:
    """单个 agent 的活动条目，按时间倒序；不在这里按全局 `limit` 截断。

    用户作用域的 [`ListMyActivity`] 要先把多个 agent 的条目合到一起再分页，
    所以截断留给调用方——「一个 agent 的活动长什么样」只有这一处定义。
    """
    wakes = await events.list_wakes(agent_id=agent_id, status=None, limit=limit)
    runs = {
        run.session_id: run for run in await events.list_runs(agent_id, limit=limit)
    }
    # 批量取唤醒对应的事件，避免 N+1
    event_ids = [wake.event_id for wake in wakes if wake.event_id]
    event_map = (
        {event.id: event for event in await events.list_events_by_ids(event_ids)}
        if event_ids
        else {}
    )

    items: list[dict[str, Any]] = [
        _wake_item(
            wake,
            runs.get(f"wake:{wake.id}"),
            event_map.get(wake.event_id),
        )
        for wake in wakes
    ]

    for note in await agents.list_notes(agent_id=agent_id, limit=limit):
        items.append(
            {
                "kind": "note",
                "category": str(ActivityCategory.MEMORY),
                "at": to_cn(note.created_at).isoformat(),
                "title": f"记笔记 · {note.subject}",
                "detail": {"claim": note.claim, "confidence": str(note.confidence)},
                "event_id": None,
                "trace_id": None,
                "severity": None,
                "event_type": None,
                "subject": {"type": "note", "id": str(note.id)},
                "related": [{"type": "note_id", "label": "笔记", "value": str(note.id)}],
            }
        )

    for plan in await agents.list_plans(agent_id=agent_id, limit=limit):
        items.append(
            {
                "kind": "plan",
                "category": str(ActivityCategory.PLAN),
                "at": to_cn(plan.updated_at or plan.created_at).isoformat(),
                "title": f"计划 {plan.plan_id} · {plan.status.value}",
                "detail": {"thesis": plan.thesis, "triggers": plan.triggers},
                "event_id": None,
                "trace_id": None,
                "severity": None,
                "event_type": None,
                "subject": {"type": "plan", "id": str(plan.plan_id)},
                "related": [
                    {"type": "plan_id", "label": "计划", "value": str(plan.plan_id)}
                ],
            }
        )

    for agenda in await agents.list_agenda(agent_id=agent_id, status=None, limit=limit):
        items.append(
            {
                "kind": "agenda",
                "category": str(ActivityCategory.PLAN),
                "at": to_cn(agenda.due_at).isoformat(),
                "title": f"议程 · {agenda.question}",
                "detail": {"status": agenda.status.value, "priority": agenda.priority},
                "event_id": None,
                "trace_id": None,
                "severity": None,
                "event_type": None,
                "subject": {"type": "agenda", "id": str(agenda.id)},
                "related": [
                    {"type": "agenda_id", "label": "议程", "value": str(agenda.id)}
                ],
            }
        )

    if wanted:
        items = [item for item in items if item["category"] == wanted]
    items.sort(key=lambda item: item["at"], reverse=True)
    return items


@dataclass(slots=True)
class GetActivity:
    """按时间倒序合并：唤醒（源事件 + 运行账）+ 笔记 + 计划 + 议程。"""

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(
        self, agent_id: UUID, limit: int = 50, category: str | None = None
    ) -> ToolResult:
        limit = max(1, min(limit, MAX_ACTIVITY_ITEMS))
        wanted = _normalize_category(category)
        items = await _collect_activity(
            self.agents, self.events, agent_id, limit, wanted
        )
        return ok(
            {
                "items": items[:limit],
                "count": min(len(items), limit),
                "category": wanted or None,
                "categories": [item.value for item in ActivityCategory],
            },
            evidence="event + run_record + note + plan + agenda_item",
            as_of=now_cn(),
        )


@dataclass(slots=True)
class ListMyActivity:
    """用户作用域的活动流：名下**全部** agent 合成一条时间线。

    与 [`GetActivity`]（agent 通道，只看自己）并存：这里按 `principal` 名下的
    agent 聚合，每条带 `agent_id` / `agent_name`，前端据此切换事件链路。
    归属判定在路由层（`/my/*` 家族），越权一律 404，不在这里泄露存在性。

    分页：`total` 是**下界**——每个 agent 只取最近 `offset + size + 1` 条，
    所以 `complete=False` 时 `total` 只保证「至少这么多」，`complete=True` 时才精确。
    """

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(
        self,
        *,
        agents: Sequence[tuple[int, str]],
        agent_id: UUID | None = None,
        page: int = 1,
        page_size: int = 50,
        category: str | None = None,
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        wanted = _normalize_category(category)
        # 每个 agent 多取 1 条：用来判断本页之后还有没有数据，不编造 total
        per_agent = min((safe_page - 1) * safe_size + safe_size + 1, MAX_ACTIVITY_ITEMS)

        items: list[dict[str, Any]] = []
        for scope_id, scope_name in agents:
            if agent_id is not None and scope_id != agent_id:
                continue
            for item in await _collect_activity(
                self.agents, self.events, scope_id, per_agent, wanted
            ):
                items.append(
                    {**item, "agent_id": scope_id, "agent_name": scope_name}
                )
        items.sort(key=lambda item: item["at"], reverse=True)

        fact: dict[str, Any] = {
            "items": items,
            "count": len(items),
            "category": wanted or None,
            "categories": [item.value for item in ActivityCategory],
            "agent_id": agent_id,
        }
        return ok(
            page_fact(fact, key="items", page=safe_page, page_size=safe_size),
            evidence="event + run_record + note + plan + agenda_item（owner 名下 agent 聚合）",
            as_of=now_cn(),
        )
