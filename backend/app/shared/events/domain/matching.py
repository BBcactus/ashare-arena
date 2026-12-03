"""订阅匹配（唯一实现）：`publish` 与后台「重放」共用。

发布是「新事件该唤醒谁」，后台重放是「既有事件该唤醒谁」——同一条判定。两份各写一遍
必然漂移（新增一个 `where` 算子只改一处，重放就开始投给不该投的人），所以匹配规则
（`match_type` + `where` + `target_agent_id` 定向 + 回灌防护）只在这里存在。

纯领域逻辑，零框架依赖：`catalog.match_type` 是通配规则，事件与订阅都是领域模型。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.events.domain.catalog import EVENT_SEVERITY, match_type
from app.shared.events.domain.models import EventRecord, WakePolicyRecord
from app.shared.kernel.uuid_values import optional_uuid

# 回灌防护窗口（`security.md` §四：agent 自激）
REFLOW_GUARD_SECONDS = 60

# 订阅清单的探针事件来源：既不是 `rule` 也不是 `agent:{id}`，
# 回灌防护（`is_reflow`）因此不会误伤任何一条订阅。
PROBE_ORIGIN = "admin:subscription-probe"

#: 订阅预算里的严重度上限键（`wake_policy.budget.max_severity`，0–2，缺省 = 不过滤）。
SEVERITY_CAP_KEY = "max_severity"


class MatchOutcome(StrEnum):
    """一次订阅匹配的结论。拆开「不匹配」的原因，后台重放要能说清为什么没投。"""

    MATCH = "match"
    UNSUBSCRIBED = "unsubscribed"  # type / where 不匹配
    TARGETED_AWAY = "targeted_away"  # 定向事件投给了别人
    REFLOW = "reflow"  # agent 自己发的事件，60 秒内不回灌给它自己
    SEVERITY_CAPPED = "severity_capped"  # 事件级别比订阅的 max_severity 更低优先（更吵）


def where_matches(payload: dict[str, Any], where: dict[str, Any]) -> bool:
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


def targeted_away(payload: dict[str, Any], agent_id: UUID) -> bool:
    """payload 带 `target_agent_id` 时是定向事件，只投给指定 agent。"""
    target = payload.get("target_agent_id")
    if target is None:
        return False
    return optional_uuid(target) != agent_id


def severity_cap(budget: dict[str, Any]) -> int | None:
    """读订阅的 `max_severity`；脏值 / 缺省返回 None（= 不过滤，不因坏配置吞事件）。

    只认 `0–2` 的整数：`True`/`False` 虽然 `isinstance(int)` 成立，但不是级别。
    """
    value = budget.get(SEVERITY_CAP_KEY)
    if type(value) is not int or not 0 <= value <= 2:
        return None
    return value


def is_reflow(policy: WakePolicyRecord, event: EventRecord, now: datetime) -> bool:
    """agent 自己发的事件 60 秒内不回灌给同一 agent。"""
    if event.origin != f"agent:{policy.agent_id}":
        return False
    return (now - event.created_at).total_seconds() < REFLOW_GUARD_SECONDS


def match_subscription(
    policy: WakePolicyRecord, event: EventRecord, *, now: datetime
) -> MatchOutcome:
    """该订阅是否该因这条事件被唤醒（发布与重放的唯一判定）。"""
    if not any(match_type(pattern, event.type) for pattern in policy.subscribe_on):
        return MatchOutcome.UNSUBSCRIBED
    if policy.subscribe_where and not where_matches(event.payload, policy.subscribe_where):
        return MatchOutcome.UNSUBSCRIBED
    # 级别上限是订阅自己的噪音闸：比上限更吵的事件照旧落库，只是不叫醒这个 agent。
    # 本仓库 severity 数值越小越紧急（0=P0 / 1=P1 / 2=P2），`max_severity` 取数值上限：
    # 设 1 保留 P0+P1、丢 P2；设 0 只留 P0。P0（severity=0）对任何合法上限都 <=，永远保留。
    cap = severity_cap(policy.budget)
    if cap is not None and event.severity > cap:
        return MatchOutcome.SEVERITY_CAPPED
    if targeted_away(event.payload, policy.agent_id):
        return MatchOutcome.TARGETED_AWAY
    if is_reflow(policy, event, now):
        return MatchOutcome.REFLOW
    return MatchOutcome.MATCH


def matched_pattern(policy: WakePolicyRecord, event_type: str) -> str | None:
    """`on` 里命中该事件类型的那个 pattern；没命中返回 None。

    后台闭环视图要显示「命中的是 `market.*` 还是精确类型」，通配规则仍然只有
    `catalog.match_type` 一份，这里只是把命中的那一条找出来给界面用。
    """
    return next(
        (pattern for pattern in policy.subscribe_on if match_type(pattern, event_type)),
        None,
    )


def subscription_covers(
    policy: WakePolicyRecord, event_type: str, *, now: datetime
) -> bool:
    """该订阅的 `on` 是否覆盖 `event_type`（后台「谁订阅了 X」的唯一判定）。

    复用 `match_subscription`，不另写一份通配规则——`market.*` 展开成什么类型
    只有一处能回答。两个维度刻意对不齐：

    - `where` 是「这类事件里只投符合条件的那部分」，条件要落在**具体事件的 payload**
      上；清单页只有类型、没有那条事件，所以探针把 `where` 抹掉，条件本身随订阅
      原样返回给管理员自己判断（否则带 `where` 的订阅会被静默藏起来）。
    - 定向 / 回灌防护同样依赖 payload 与 origin，探针的 `{}` + `PROBE_ORIGIN`
      让它们恒为 False。
    - `max_severity` 依赖**具体事件**的 severity，而清单页只有类型；探针把上限也
      抹掉，否则「订了 P2 类型、上限设 1」会被误报成「没订阅」。
    """
    probe = EventRecord(
        id=0,
        type=event_type,
        severity=EVENT_SEVERITY.get(event_type, 2),
        subject_type="probe",
        subject_id="",
        payload={},
        dedupe_key="",
        origin=PROBE_ORIGIN,
        trace_id="",
        as_of=now,
        created_at=now,
    )
    probe_budget = {
        key: value for key, value in policy.budget.items() if key != SEVERITY_CAP_KEY
    }
    return (
        match_subscription(
            replace(policy, subscribe_where={}, budget=probe_budget), probe, now=now
        )
        is MatchOutcome.MATCH
    )


def expand_patterns(patterns: Iterable[str]) -> list[str]:
    """把订阅里的通配展开成注册表里真实存在的事件类型（保持 `catalog` 顺序）。

    `market.*` 到底覆盖哪些类型只能由 `EVENT_SEVERITY` 回答，后端展开给前端看，
    前端不硬编类型全集。
    """
    wanted = list(patterns)
    return [
        event_type
        for event_type in EVENT_SEVERITY
        if any(match_type(pattern, event_type) for pattern in wanted)
    ]
