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

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import InvalidArgument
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

#: 事件类型的短标题（详情面板和列表共用，避免前端再维护一份映射）。
_TYPE_TITLE: dict[str, str] = {
    "market.limit_up": "涨停",
    "market.break_board": "炸板",
    "market.limit_down": "跌停",
    "market.sector_surge": "板块异动",
    "market.news_flash": "快讯",
    "risk.mandate_violation": "越权拒单",
    "risk.stop_loss": "止损提醒",
    "risk.take_profit": "止盈提醒",
    "risk.anomaly_pause": "异常暂停",
    "risk.daily_loss_limit": "日亏损熔断",
    "trading.order_filled": "成交",
    "trading.order_partial": "部分成交",
    "trading.order_rejected": "拒单",
    "trading.order_cancelled": "撤单",
    "trading.order_expired": "订单过期",
    "trading.t1_missed": "T+1 错过",
    "agent.plan_invalidated": "计划失效",
    "agent.agenda_due": "议程到期",
    "agent.note_created": "记笔记",
    "agent.idle": "空转",
    "agent.wake_done": "唤醒收尾",
    "agent.unbound": "解绑引擎",
    "agent.deleted": "agent 删除",
    "agent.status_changed": "暂停 / 恢复",
    "human.directive": "owner 指令",
    "system.kill_switch": "熔断",
    "system.config_changed": "配置变更",
    "system.agent_connected": "agent 接入",
    "contest.eliminated": "比赛淘汰",
    "contest.finished": "比赛结束",
    "contest.leaderboard_update": "排行榜更新",
}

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
    title = _TYPE_TITLE.get(event.type, event.type)
    return {
        "kind": "event",
        "category": str(category_of(event.type)),
        "at": to_cn(event.as_of).isoformat(),
        "title": title,
        "detail": {
            "type": event.type,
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
    label = _TYPE_TITLE.get(event.type, event.type) if event is not None else "唤醒"
    return {
        "kind": "wake",
        "category": str(
            category_of(event.type) if event is not None else ActivityCategory.SYSTEM
        ),
        "at": to_cn(at).isoformat(),
        "title": f"被唤醒 · {label}",
        "detail": {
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


@dataclass(slots=True)
class GetActivity:
    """按时间倒序合并：唤醒（源事件 + 运行账）+ 笔记 + 计划 + 议程。"""

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(
        self, agent_id: int, limit: int = 50, category: str | None = None
    ) -> ToolResult:
        limit = max(1, min(limit, MAX_ACTIVITY_ITEMS))
        wanted = (category or "").strip().lower()
        if wanted and wanted not in {item.value for item in ActivityCategory}:
            wanted = ""

        wakes = await self.events.list_wakes(
            agent_id=agent_id, status=None, limit=limit
        )
        runs = {
            run.session_id: run
            for run in await self.events.list_runs(agent_id, limit=limit)
        }
        # 批量取唤醒对应的事件，避免 N+1
        event_ids = [wake.event_id for wake in wakes if wake.event_id]
        events = (
            {event.id: event for event in await self.events.list_events_by_ids(event_ids)}
            if event_ids
            else {}
        )

        items: list[dict[str, Any]] = [
            _wake_item(
                wake,
                runs.get(f"wake:{wake.id}"),
                events.get(wake.event_id),
            )
            for wake in wakes
        ]

        for note in await self.agents.list_notes(agent_id=agent_id, limit=limit):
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

        for plan in await self.agents.list_plans(agent_id=agent_id, limit=limit):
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

        for agenda in await self.agents.list_agenda(
            agent_id=agent_id, status=None, limit=limit
        ):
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
