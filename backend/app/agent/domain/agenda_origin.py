"""`agenda_item.created_by` 的机器可读写法（不建迁移，见 `docs/data-model.md`）。

`created_by` 原本只记「谁排的」（`agent:{id}` / `human:{id}` / `scheduler`）。盘后调度
（owner 2026-11-23：由 agent 自己决定要不要）要把「到点发哪个 `schedule.*` 事件」也存下来，
而 `agenda_item` 没有专门的列、本片不动 schema（develop 上迁移头正在排队）——于是把类型
编码进 `created_by` 的后缀：

    agent:7                             普通议程 → 到点发 agent.agenda_due
    agent:7;schedule=schedule.reflect   盘后时点 → 到点发 schedule.reflect
    owner:2                             owner 在日历上留的事 → 到点发 agent.agenda_due
    owner:2;nowake                     同上，但到点只落 done、不叫醒（`wake=false`）

解析只认 `;schedule=` 这一段，没有它就是普通议程，行为与改造前完全一致。为什么不用
`kind`：`kind` 是 `AgendaKind` 枚举（PLAN/RISK/REVIEW/RESEARCH/OPPORTUNITY），仓储层
`AgendaKind(row.kind)` 强转，塞事件名会 ValueError；`question` 是给人看的，塞机器字段
会出现在 agent 的提示词里。

owner 来源（item 127）：`owner:{user_id}` 让「人在日历上留的事」与 agent 自己排的议程
在同一张表里共存，但读侧（日历 `kind=owner_agenda`）、写权限（只有留的人能删）都能按
前缀区分。`;nowake` 是**尾巴**标记，追加规则固定为「先 ;schedule=/;nowake 后缀，再没有别的」。
"""
from __future__ import annotations

from uuid import UUID

from app.shared.kernel.uuid_values import optional_uuid

#: created_by 里「到点该发哪个 schedule 事件」的分隔标记
SCHEDULE_MARK = ";schedule="
#: owner 留的事项来源前缀（`owner:{user_id}`）
OWNER_PREFIX = "owner:"
#: owner 关掉唤醒时的尾标记：到点只置 done，不投 `agent.agenda_due`
NOWAKE_MARK = ";nowake"


def agent_origin(agent_id: UUID) -> str:
    """普通议程的来源写法（与改造前的 `f"agent:{id}"` 逐字一致）。"""
    return f"agent:{agent_id}"


def schedule_origin(agent_id: UUID, event_type: str) -> str:
    """声明了盘后时点的议程来源写法。"""
    return f"{agent_origin(agent_id)}{SCHEDULE_MARK}{event_type}"


def owner_origin(user_id: UUID, *, wake: bool = True) -> str:
    """owner 在日历上留的事项：`wake=False` 时多带 `;nowake` 尾巴。"""
    origin = f"{OWNER_PREFIX}{user_id}"
    return origin if wake else f"{origin}{NOWAKE_MARK}"


def is_owner_origin(created_by: str) -> bool:
    """这条议程是人（owner）在日历上留的，不是 agent 自己排的。"""
    return created_by.startswith(OWNER_PREFIX)


def owner_user_id(created_by: str) -> UUID | None:
    """`owner:2` / `owner:2;nowake` → 2；不是 owner 来源返回 `None`。"""
    if not is_owner_origin(created_by):
        return None
    head = created_by.partition(";")[0][len(OWNER_PREFIX) :]
    return optional_uuid(head)


def is_wake_muted(created_by: str) -> bool:
    """到点是否**不**该叫醒 agent（`wake=false` 的 owner 事项）。"""
    return created_by.endswith(NOWAKE_MARK)


def scheduled_event_type(created_by: str) -> str | None:
    """普通议程返回 `None`；声明过盘后时点的返回 `schedule.reflect` 这类事件名。"""
    _, mark, event_type = created_by.partition(SCHEDULE_MARK)
    if not mark:
        return None
    return event_type.strip() or None
