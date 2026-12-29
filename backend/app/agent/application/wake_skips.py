"""agent 侧「为什么没叫醒我」查询（审计缺口 #1，`docs/design/capability-perception-audit.md` §10）。

`event_list` 只能读到**已投递**的事件；发布时被静默/预算/冷却/合并拦下的事件只落在
`subscription_skip`，此前只有 owner 端能看（动态流的 skips 段）。这里补上 agent 凭证的
只读入口，让 agent 自己回答「我订阅了 `market.limit_up`，为什么这波没叫我」。

只读、不改事件链路；口径与 owner 端 `ListAgentActions` 的 skips 段共用 `skip_item`。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.agent.application.feed import skip_item
from app.agent.domain.feed import AgentActionPort
from app.shared.events.domain.catalog import EVENT_SEVERITY, is_registered
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_beijing_iso

#: 一屏能读完的条数；和 owner 端动态流的 skips 段保持一致
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

#: 读取覆盖面的固定说明：这七个原因落表，其余四类不落表
SKIP_EVIDENCE = (
    "subscription_skip 表（发布时被静默/预算/冷却/合并拦下的事件，按发布时刻倒序）；"
    "未订阅 / 定向排除 / 级别上限 / 赛内收敛四类不落表"
)

#: 空结果不是「数据为 0」，而是「这张表答不了这个问题」——必须写清边界
EMPTY_GAP = (
    "没有符合条件的跳过记录｜这只说明最近没有「发布时被拦下」的事件：未订阅 / 定向排除 / "
    "级别上限 / 赛内收敛四类不落表，不会出现在这里；没有订阅策略（subscribe_list 的 "
    "has_policy=false）时也不会有记录。要确认哪些事件会叫醒你，用 subscribe_list 看 on / where"
)


def normalize_event_type(event_type: str | None) -> str:
    """校验订阅类型过滤：精确类型或 `域.*` 前缀；写错直接报错，不返回空页糊弄。"""
    text = (event_type or "").strip()
    if not text:
        return ""
    if text.endswith(".*"):
        prefix = text[:-1]  # `market.*` → `market.`
        if not any(name.startswith(prefix) for name in EVENT_SEVERITY):
            raise InvalidArgument(
                f"没有 {text} 这类事件",
                code="event.type_unknown",
                detail={"event_type": text, "hint": "用 subscribe_list 的 available_types 查可用类型"},
            )
        return text
    if "*" in text:
        raise InvalidArgument(
            f"事件类型 {text} 不合法：通配只能写成 `域.*`",
            code="event.type_unknown",
            detail={"event_type": text},
        )
    if not is_registered(text):
        raise InvalidArgument(
            f"事件类型 {text} 未注册",
            code="event.type_unknown",
            detail={"event_type": text, "hint": "用 subscribe_list 的 available_types 查可用类型"},
        )
    return text


@dataclass(slots=True)
class ListWakeSkips:
    """`GET /api/v1/agent/wake-skips`：自己最近「有资格、但没被叫醒」的事件。

    `since` / `until` 按**发布时刻**（`event.created_at`）过滤，不是事件的 `as_of`：
    agent 问的是「几点没叫我」，跳过这一动作发生在发布时。返回项同时带 `as_of` 与
    `created_at`，两者对不上时（行情类事件常见）以 `created_at` 判断唤醒时间。
    """

    actions: AgentActionPort

    async def execute(
        self,
        agent_id: UUID,
        *,
        limit: int = DEFAULT_LIMIT,
        event_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> ToolResult:
        if limit < 1 or limit > MAX_LIMIT:
            raise InvalidArgument(
                f"limit 必须在 1..{MAX_LIMIT} 之间",
                code="invalid_argument.limit",
                detail={"limit": limit, "max": MAX_LIMIT},
            )
        if since is not None and until is not None and since > until:
            raise InvalidArgument(
                "since 不能晚于 until",
                code="invalid_argument.time_window",
                detail={"since": since.isoformat(), "until": until.isoformat()},
            )
        kind = normalize_event_type(event_type)
        entries = await self.actions.page_skips(
            agent_id,
            limit=limit,
            event_type=kind or None,
            since=since,
            until=until,
        )
        items: list[dict[str, Any]] = []
        for entry in entries:
            item = skip_item(entry)
            item["created_at"] = to_beijing_iso(entry.event.created_at)
            items.append(item)
        filters = {
            "event_type": kind or None,
            "since": to_beijing_iso(since),
            "until": to_beijing_iso(until),
        }
        fact = {"items": items, "count": len(items), "filters": filters}
        if not items:
            # fact 仍然给（items=[] / count=0），gap 说明「这张表答不了什么」，
            # 让 agent 看到形状的同时知道空不等于「一次都没被跳过」。
            return ToolResult(fact=fact, gap=EMPTY_GAP, evidence=SKIP_EVIDENCE, as_of=now_cn())
        return ok(fact, evidence=SKIP_EVIDENCE, as_of=now_cn())
