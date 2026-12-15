"""事件写通道的生产者白名单（item 92，审计 P1-2 / A.3）。

POST /api/v1/events 的凭证类型决定能发布什么：

- agent apikey：只能发目录里标为 agent 产生、且属于 agent.* 的事实（自建触发 /
  任务回执 / 配置申请）。human.directive 会让接收方按 owner 语气渲染并授 full，
  system.kill_switch 会触发 P0 行为——都不是 agent 该发的。`agent.task_assigned`
  是例外：必须由任务用例产生（见 `INTERNAL_ONLY_AGENT_TYPES`）。
- owner key：只能发人的操作 human.*。kill switch 有专用用例（要真的翻开关），
  不能靠发一条 system.kill_switch 事件冒充。
- 服务间 token：只能发内部服务产出的类型（目录 EVENT_ORIGINS 标为
  rule/scheduler/trading/system，且不是 agent.* / human.*）。origin 由目录推导，
  请求体自报只用来做一致性校验（不一致 403），不参与落库。

白名单以 catalog.EVENT_ORIGINS 为唯一事实来源：新增事件类型时目录里已经要写
谁产生，这里自动跟随，不再维护第二份清单。
"""
from __future__ import annotations

from app.shared.events.domain.catalog import (
    EVENT_ORIGINS,
    EVENT_SEVERITY,
    TASK_ASSIGNED_TYPE,
)

#: agent apikey 允许发布的类型。
#:
#: 例外（P2）：任务派发必须由任务用例 `AssignTask` 产生——它先落 `agent_task` 行，
#: 再在同事务发事件。通用 `/events` 直接发 `agent.task_assigned` 能绕过任务状态机
#: （没有 task 行、没有 depth/配额/审计），所以从外部发布白名单里剔除；同 owner
#: 的 agent 也不能伪造。内部用例不受影响（不经 `require_event_publisher`）。
INTERNAL_ONLY_AGENT_TYPES: frozenset[str] = frozenset({TASK_ASSIGNED_TYPE})

AGENT_PUBLISH_TYPES: frozenset[str] = frozenset(
    event_type
    for event_type, origin in EVENT_ORIGINS.items()
    if origin == "agent"
    and event_type.startswith("agent.")
    and event_type not in INTERNAL_ONLY_AGENT_TYPES
)

#: owner key 允许发布的类型（人的操作）。
OWNER_PUBLISH_TYPES: frozenset[str] = frozenset(
    event_type for event_type in EVENT_SEVERITY if event_type.startswith("human.")
)

#: 服务间 token 允许的 origin 类别（内部服务）。
SERVICE_ORIGINS: frozenset[str] = frozenset({"rule", "scheduler", "trading", "system"})


def agent_may_publish(event_type: str) -> bool:
    return event_type in AGENT_PUBLISH_TYPES


def owner_may_publish(event_type: str) -> bool:
    return event_type in OWNER_PUBLISH_TYPES


def service_origin_for(event_type: str) -> str | None:
    """服务 token 发布该类型时唯一允许的 origin；不在白名单返回 None。

    返回目录声明的生产者类别（rule/scheduler/trading/system）。agent.* /
    human.* 即使在内部类别里（如 agent.proactive_glance 标 scheduler）也不放给
    服务 token：那是 agent/人的语义，不能借内部通道冒充。
    """
    if event_type.startswith(("agent.", "human.")):
        return None
    origin = EVENT_ORIGINS.get(event_type)
    return origin if origin in SERVICE_ORIGINS else None
