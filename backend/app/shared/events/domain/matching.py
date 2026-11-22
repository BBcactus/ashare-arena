"""订阅匹配（唯一实现）：`publish` 与后台「重放」共用。

发布是「新事件该唤醒谁」，后台重放是「既有事件该唤醒谁」——同一条判定。两份各写一遍
必然漂移（新增一个 `where` 算子只改一处，重放就开始投给不该投的人），所以匹配规则
（`match_type` + `where` + `target_agent_id` 定向 + 回灌防护）只在这里存在。

纯领域逻辑，零框架依赖：`catalog.match_type` 是通配规则，事件与订阅都是领域模型。
"""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from app.shared.events.domain.catalog import match_type
from app.shared.events.domain.models import EventRecord, WakePolicyRecord

# 回灌防护窗口（`security.md` §四：agent 自激）
REFLOW_GUARD_SECONDS = 60


class MatchOutcome(StrEnum):
    """一次订阅匹配的结论。拆开「不匹配」的原因，后台重放要能说清为什么没投。"""

    MATCH = "match"
    UNSUBSCRIBED = "unsubscribed"  # type / where 不匹配
    TARGETED_AWAY = "targeted_away"  # 定向事件投给了别人
    REFLOW = "reflow"  # agent 自己发的事件，60 秒内不回灌给它自己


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


def targeted_away(payload: dict[str, Any], agent_id: int) -> bool:
    """payload 带 `target_agent_id` 时是定向事件，只投给指定 agent。"""
    target = payload.get("target_agent_id")
    if target is None:
        return False
    try:
        return int(target) != int(agent_id)
    except (TypeError, ValueError):
        return False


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
    if targeted_away(event.payload, policy.agent_id):
        return MatchOutcome.TARGETED_AWAY
    if is_reflow(policy, event, now):
        return MatchOutcome.REFLOW
    return MatchOutcome.MATCH
