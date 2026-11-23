"""`agenda_item.created_by` 的机器可读写法（不建迁移，见 `docs/data-model.md`）。

`created_by` 原本只记「谁排的」（`agent:{id}` / `human:{id}` / `scheduler`）。盘后调度
（owner 2026-11-23：由 agent 自己决定要不要）要把「到点发哪个 `schedule.*` 事件」也存下来，
而 `agenda_item` 没有专门的列、本片不动 schema（develop 上迁移头正在排队）——于是把类型
编码进 `created_by` 的后缀：

    agent:7                             普通议程 → 到点发 agent.agenda_due
    agent:7;schedule=schedule.reflect   盘后时点 → 到点发 schedule.reflect

解析只认 `;schedule=` 这一段，没有它就是普通议程，行为与改造前完全一致。为什么不用
`kind`：`kind` 是 `AgendaKind` 枚举（PLAN/RISK/REVIEW/RESEARCH/OPPORTUNITY），仓储层
`AgendaKind(row.kind)` 强转，塞事件名会 ValueError；`question` 是给人看的，塞机器字段
会出现在 agent 的提示词里。
"""
from __future__ import annotations

#: created_by 里「到点该发哪个 schedule 事件」的分隔标记
SCHEDULE_MARK = ";schedule="


def agent_origin(agent_id: int) -> str:
    """普通议程的来源写法（与改造前的 `f"agent:{id}"` 逐字一致）。"""
    return f"agent:{agent_id}"


def schedule_origin(agent_id: int, event_type: str) -> str:
    """声明了盘后时点的议程来源写法。"""
    return f"{agent_origin(agent_id)}{SCHEDULE_MARK}{event_type}"


def scheduled_event_type(created_by: str) -> str | None:
    """普通议程返回 `None`；声明过盘后时点的返回 `schedule.reflect` 这类事件名。"""
    _, mark, event_type = created_by.partition(SCHEDULE_MARK)
    if not mark:
        return None
    return event_type.strip() or None
