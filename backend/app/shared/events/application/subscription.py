"""agent 订阅（`wake_policy`）的读写用例。

订阅决定「哪些事件把这个 agent 唤醒」，是唤醒次数的第一道闸门。写入口有两条
（owner 在用户前端整条替换、agent 自己通过 MCP 部分更新），**校验只能有一份**，
否则两条入口迟早对「什么算合法订阅」给出不同答案。

表结构是「一 agent 一行」（主键 `agent_id`），所以这里的语义只有整条 upsert，
没有「新增一条订阅」。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_SEVERITY,
    REQUIRED_SUBSCRIPTIONS,
    is_registered,
    match_type,
    origin_of,
)
from app.shared.events.domain.config_diff import config_changed_event
from app.shared.events.domain.defaults import DEFAULT_SUBSCRIPTIONS
from app.shared.events.domain.market_feed import MARKET_FEED, feed_settings
from app.shared.events.domain.matching import (
    MAX_CONTAINS_LENGTH,
    check_where_regex,
    where_matches,
)
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import now_utc

#: 没有策略行时对外呈现的优先级（P2 = 最低，与建 agent 的默认档位一致）。
DEFAULT_PRIORITY = 2

#: 事件类型的域前缀 → 中文分组名（用户端多选按它分组，与前端 `event-catalog.ts` 同一口径）。
GROUP_LABELS: dict[str, str] = {
    "market": "行情",
    "risk": "风控",
    "trading": "交易",
    "agent": "Agent",
    "schedule": "节律",
    "system": "系统",
    "contest": "比赛",
    "human": "人",
    "room": "群聊",
    "budget": "成本",
}

#: 预算里必须是正整数的两个上限。
POSITIVE_INT_BUDGET_KEYS = ("max_wakes_per_day", "max_tokens_per_day")

INVALID_CODE = "agent.subscription_invalid"
EMPTY_CODE = "agent.subscription_empty"
REQUIRED_CODE = "agent.config_changed_required"


def _is_default(event_type: str) -> bool:
    """该事件是否默认订阅：type 本身或其域通配命中 `DEFAULT_SUBSCRIPTIONS` 即算。

    「默认」按**事件类型**判定，不是按 pattern——默认订阅里有 `market.*` 这类通配，
    用户看到的是「涨停默认订阅」，而不是「market.* 这一行默认」。
    """
    return any(match_type(pattern, event_type) for pattern in DEFAULT_SUBSCRIPTIONS)


def available_event_types() -> list[dict[str, Any]]:
    """可订阅事件类型全量（注册表顺序），带中文名、说明、severity、分组与生产者。

    `origin` 是「怎么产生的」（巡检/定时/撮合/agent/人/管理员/系统），`default` 是
    「是否默认订阅」。本函数是纯函数、不带 agent 上下文；按具体 agent 的覆盖态
    （`covered_by`）由 `with_covered_by` 在拿到 `on` 之后补。
    """
    types: list[dict[str, Any]] = []
    for event_type, severity in EVENT_SEVERITY.items():
        label = EVENT_LABELS.get(event_type)
        domain = event_type.split(".", 1)[0]
        types.append(
            {
                "type": event_type,
                "label": label.name if label else event_type,
                "description": label.description if label else "",
                "severity": severity,
                "group": GROUP_LABELS.get(domain, domain),
                "origin": origin_of(event_type),
                "default": _is_default(event_type),
                "required": event_type in REQUIRED_SUBSCRIPTIONS,
            }
        )
    return types


def with_covered_by(
    types: list[dict[str, Any]], patterns: Iterable[str]
) -> list[dict[str, Any]]:
    """给每个 `available_types` 项补 `covered_by`：当前订阅里覆盖该 type 的 pattern 列表。

    `covered_by` 非空即「已订阅」（可能只靠 `market.*` 通配）；它让前端不必自己复刻
    `match_type`——那正是「默认订阅显示为未订阅」这个 bug 的来源（item 286-S2）。
    原地补字段并返回同一个 list，方便链式调用。
    """
    subscribed = list(patterns)
    for item in types:
        item["covered_by"] = [p for p in subscribed if match_type(p, item["type"])]
    return types


@dataclass(slots=True)
class GetAgentSubscription:
    """读一个 agent 的订阅；没有策略行时返回空订阅并标记 `has_policy=False`。"""

    store: EventStorePort

    async def execute(self, agent_id: UUID) -> dict[str, Any]:
        policy = await self._load(agent_id)
        return _payload(agent_id, policy)

    async def _load(self, agent_id: UUID) -> WakePolicyRecord | None:
        policies = await self.store.list_policies(agent_ids=[agent_id])
        return policies[0] if policies else None


@dataclass(frozen=True, slots=True)
class LockedSubscription:
    """「赛期内必须保留」的订阅项，由调用方（api 层）按领域事实算好再传进来。

    事件中枢不认识比赛账户、报名状态这些东西；它只回答一个问题：这条写订阅的请求
    会不会把 `event_type` 从有效订阅里拿掉。`probe` 是这类事件的代表性 payload，
    用来验 `where` 过滤有没有顺手把它筛掉（`where` 条件落在 payload 上，见
    `app.shared.events.domain.matching.where_matches`）。
    """

    event_type: str
    code: str
    message: str
    detail: Mapping[str, Any] = field(default_factory=dict)
    probe: Mapping[str, Any] = field(default_factory=dict)


def _require_locked(
    on: Sequence[str],
    where: Mapping[str, Any],
    locked: Sequence[LockedSubscription] = (),
) -> None:
    """`locked` 里的类型必须仍然能被这条订阅投递，否则拒（item 378）。

    「仍然能投递」= 类型被 on 覆盖（精确或 `域.*` 通配）**且** `where` 不筛掉它。
    两条都要查：只查类型的话，owner 留着 `contest.*`、把 `where` 改成 `contest_id`
    不匹配，效果与退订一样。
    """
    for item in locked:
        if not any(match_type(pattern, item.event_type) for pattern in on):
            raise Conflict(item.message, code=item.code, detail=dict(item.detail))
        if where and item.probe and not where_matches(dict(item.probe), dict(where)):
            raise Conflict(item.message, code=item.code, detail=dict(item.detail))


@dataclass(slots=True)
class UpdateAgentSubscription:
    """写订阅。

    `partial=True` 是 agent 自己的 MCP 入口（只改传了的字段）；`partial=False` 是
    owner 前端的整条替换。调用方负责提交事务（与审计同一事务）。
    `locked` 是「赛期内不许取消」的类型（item 378），由 api 层按领域事实传入。
    """

    store: EventStorePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        on: Iterable[str] | None = None,
        where: dict[str, Any] | None = None,
        priority: int | None = None,
        budget: dict[str, Any] | None = None,
        partial: bool,
        by: str = "owner",
        locked: Sequence[LockedSubscription] = (),
    ) -> dict[str, Any]:
        current = await self._load(agent_id)
        if partial:
            if current is None:
                if on is None:
                    raise InvalidArgument(
                        "这个 agent 还没有订阅行，部分更新必须同时给 on；"
                        "用 subscribe_list 看 available_types",
                        code=INVALID_CODE,
                    )
                where = {} if where is None else where
                priority = DEFAULT_PRIORITY if priority is None else priority
                budget = {} if budget is None else budget
            else:
                on = current.subscribe_on if on is None else on
                where = current.subscribe_where if where is None else where
                priority = current.priority if priority is None else priority
                budget = current.budget if budget is None else budget

        validated_on = _require_always_on(_validate_on(on))
        validated_where = _validate_where(where)
        # 必订清单之后再看比赛锁：前者是平台级规则，后者是赛期内的领域约束
        _require_locked(validated_on, validated_where, locked)
        policy = WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=validated_on,
            subscribe_where=validated_where,
            priority=_validate_priority(priority),
            budget=_validate_budget(budget),
        )
        return await self._save(current, policy, by)

    async def update_daily_limit(self, agent_id: UUID, limit: int, *, by: str) -> dict[str, Any]:
        return await self.update_budget(agent_id, {"max_wakes_per_day": limit}, by=by)

    async def update_budget(
        self, agent_id: UUID, changes: dict[str, Any], *, by: str
    ) -> dict[str, Any]:
        """只动传进来的预算键，其余（含不认识的键）原样保留。

        `None` 表示**删掉这一项**、回落到平台默认，而不是「改成 0」——0 不是合法值
        （`max_wakes_per_day=0` 与「不唤醒」混起来就分不清是禁用还是没配）。
        没有策略行时按 `REQUIRED_SUBSCRIPTIONS` 建行，与 `update_daily_limit` 同口径。
        """
        validated = _validate_budget(
            {key: value for key, value in changes.items() if value is not None}
        )
        cleared = [key for key, value in changes.items() if value is None]
        current = await self._load(agent_id)
        if current is None:
            return await self.execute(
                agent_id=agent_id, on=REQUIRED_SUBSCRIPTIONS, budget=validated, partial=True, by=by,
            )
        budget = {**current.budget, **validated}
        for key in cleared:
            budget.pop(key, None)
        return await self._save(current, replace(current, budget=budget), by)

    async def _save(
        self, current: WakePolicyRecord | None, policy: WakePolicyRecord, by: str,
    ) -> dict[str, Any]:
        agent_id = policy.agent_id
        saved = await self.store.upsert_policy(policy)
        # 订阅本身也是配置面：改了就让 agent 在下一次唤醒看到 `config_delta`（item 273-S2a）。
        # 与 upsert 同一事务——调用方（两条路由）负责 commit。
        event = config_changed_event(
            agent_id=agent_id,
            before=_subscription_snapshot(current),
            after=_subscription_snapshot(saved),
            by=by,
            at=now_utc(),
            # agent 自己改订阅：`agent:{id}` 会被 is_reflow 拦下（自改自的不必叫醒自己）；
            # owner 改：用真实来源，否则 owner 的修改永远叫不醒 agent。
            origin=by if not by.startswith("agent:") else f"agent:{agent_id}",
        )
        if event is not None:
            await self.store.append(event)
        return _payload(agent_id, saved)

    async def update_type(
        self, agent_id: UUID, event_type: str, *, subscribed: bool,
        cooldown_seconds: int | None, by: str, market_feed: dict | None = None,
        locked: Sequence[LockedSubscription] = (),
    ) -> dict[str, Any]:
        if not is_registered(event_type):
            raise InvalidArgument("未知事件类型", code=INVALID_CODE)
        if not subscribed and event_type in REQUIRED_SUBSCRIPTIONS:
            raise InvalidArgument("此事件为必订事件", code=REQUIRED_CODE)
        current = await self._load(agent_id)
        on = list(current.subscribe_on) if current else []
        covered = [pattern for pattern in on if match_type(pattern, event_type)]
        if subscribed and not covered:
            on.append(event_type)
        elif not subscribed and covered:
            on = [pattern for pattern in on if pattern not in covered]
            # 从通配里去掉一项时保留其余已覆盖的事件，前端在保存前提示这一变化。
            for candidate in EVENT_SEVERITY:
                if (
                    candidate != event_type and any(match_type(p, candidate) for p in covered)
                    and not any(match_type(p, candidate) for p in on)
                ):
                    on.append(candidate)
        # 兼容早于必订规则的旧策略，以及第一次创建策略的 agent。
        for required in REQUIRED_SUBSCRIPTIONS:
            if not any(match_type(p, required) for p in on):
                on.append(required)
        budget = dict(current.budget) if current else {}
        if market_feed is not None:
            if event_type != MARKET_FEED:
                raise InvalidArgument("仅实时行情支持行情模块")
            budget["market_feed"] = feed_settings({"market_feed": market_feed})
        if event_type == MARKET_FEED and cooldown_seconds is not None:
            raise InvalidArgument("实时行情使用交易时段内的分钟间隔")
        overrides = dict(budget.get("cooldown_seconds_by_type", {}))
        if cooldown_seconds is None:
            overrides.pop(event_type, None)
        else:
            overrides[event_type] = cooldown_seconds
        if overrides:
            budget["cooldown_seconds_by_type"] = overrides
        else:
            budget.pop("cooldown_seconds_by_type", None)
        return await self.execute(
            agent_id=agent_id, on=on, budget=budget, priority=None, where=None,
            partial=True, by=by, locked=locked,
        )

    async def _load(self, agent_id: UUID) -> WakePolicyRecord | None:
        policies = await self.store.list_policies(agent_ids=[agent_id])
        return policies[0] if policies else None


def _payload(agent_id: UUID, policy: WakePolicyRecord | None) -> dict[str, Any]:
    if policy is None:
        return {
            "agent_id": agent_id,
            "has_policy": False,
            "on": [],
            "where": {},
            "priority": DEFAULT_PRIORITY,
            "budget": {},
            "available_types": with_covered_by(available_event_types(), []),
        }
    return {
        "agent_id": agent_id,
        "has_policy": True,
        "on": list(policy.subscribe_on),
        "where": dict(policy.subscribe_where),
        "priority": policy.priority,
        "budget": dict(policy.budget),
        "available_types": with_covered_by(available_event_types(), policy.subscribe_on),
    }


def _validate_on(on: Iterable[str] | None) -> list[str]:
    if on is None or isinstance(on, (str, bytes)):
        raise InvalidArgument("on 必须是事件类型数组", code=INVALID_CODE)
    cleaned: list[str] = []
    for raw in on:
        if not isinstance(raw, str):
            raise InvalidArgument("on 里的每一项都必须是字符串", code=INVALID_CODE)
        pattern = raw.strip()
        if not _known_pattern(pattern):
            raise InvalidArgument(
                f"未知事件类型 {pattern!r}；只能是已注册类型或 `域.*` 通配",
                code=INVALID_CODE,
            )
        if pattern not in cleaned:
            cleaned.append(pattern)
    if not cleaned:
        raise InvalidArgument(
            "订阅至少要有 1 个事件类型；不想被任何事件唤醒请停用 agent",
            code=EMPTY_CODE,
        )
    return cleaned


def _known_pattern(pattern: str) -> bool:
    """已注册类型，或至少命中一个已注册类型的 `xxx.*` 通配。"""
    if is_registered(pattern):
        return True
    if not pattern.endswith(".*"):
        return False
    prefix = pattern[:-1]  # `market.*` → `market.`
    return any(event_type.startswith(prefix) for event_type in EVENT_SEVERITY)


def _require_always_on(on: list[str]) -> list[str]:
    """`REQUIRED_SUBSCRIPTIONS` 里的类型必须被订阅覆盖（精确命中或 `域.*` 通配），否则 422。"""
    for required in REQUIRED_SUBSCRIPTIONS:
        prefix = required.split(".", 1)[0] + ".*"
        if required not in on and prefix not in on:
            raise InvalidArgument(
                f"订阅不能去掉 {required}：平台改配置时要靠它通知 agent，"
                "删了 agent 会一直按旧快照行动",
                code=REQUIRED_CODE,
            )
    return on


def _subscription_snapshot(policy: WakePolicyRecord | None) -> dict[str, Any]:
    """订阅面快照（键见 `config_diff.CONFIG_FIELDS`）；没有策略行时给空字典。"""
    if policy is None:
        return {}
    return {
        "subscriptions.on": list(policy.subscribe_on),
        "subscriptions.where": dict(policy.subscribe_where),
        "subscriptions.priority": policy.priority,
        "budget": dict(policy.budget),
    }


def _validate_where(where: dict[str, Any] | None) -> dict[str, Any]:
    if where is None:
        return {}
    if not isinstance(where, dict):
        raise InvalidArgument("where 必须是对象", code=INVALID_CODE)
    cleaned = dict(where)
    for key, expected in cleaned.items():
        if not isinstance(expected, dict):
            continue
        if "regex" in expected:
            # 编译失败/超长/高危结构都拒，不静默降级成「不过滤」——降级后 agent 以为
            # 过滤生效，实际全量透传，比报错难排查得多。
            pattern = expected["regex"]
            if not isinstance(pattern, str):
                raise InvalidArgument(
                    f"where.{key}: regex 必须是字符串", code=INVALID_CODE
                )
            try:
                check_where_regex(pattern)
            except ValueError as exc:
                raise InvalidArgument(
                    f"where.{key}: {exc}", code=INVALID_CODE
                ) from exc
        if "contains" in expected:
            needle = expected["contains"]
            if not isinstance(needle, str) or len(needle) > MAX_CONTAINS_LENGTH:
                raise InvalidArgument(
                    f"where.{key}: contains 必须是 <= {MAX_CONTAINS_LENGTH} 字符的字符串",
                    code=INVALID_CODE,
                )
        if "ignorecase" in expected:
            if not isinstance(expected["ignorecase"], bool):
                raise InvalidArgument(
                    f"where.{key}: ignorecase 必须是 true/false", code=INVALID_CODE
                )
            if "regex" not in expected and "contains" not in expected:
                # 单写 ignorecase 不构成条件，静默忽略会让 agent 以为过滤生效。
                raise InvalidArgument(
                    f"where.{key}: ignorecase 只能和 regex / contains 一起用",
                    code=INVALID_CODE,
                )
    return cleaned


def _validate_priority(priority: int | None) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int) or priority not in (0, 1, 2):
        raise InvalidArgument("priority 只能是 0 / 1 / 2", code=INVALID_CODE)
    return priority


def _validate_budget(budget: dict[str, Any] | None) -> dict[str, Any]:
    if budget is None:
        return {}
    if not isinstance(budget, dict):
        raise InvalidArgument("budget 必须是对象", code=INVALID_CODE)
    cleaned = dict(budget)
    if "market_feed" in cleaned:
        cleaned["market_feed"] = feed_settings(cleaned)

    if "cooldown_seconds_by_type" in cleaned:
        overrides = cleaned["cooldown_seconds_by_type"]
        if not isinstance(overrides, dict):
            raise InvalidArgument("事件唤醒间隔必须按事件类型设置", code=INVALID_CODE)
        for event_type, seconds in overrides.items():
            if not is_registered(event_type) or EVENT_SEVERITY[event_type] == 0:
                raise InvalidArgument(f"{event_type} 不支持设置唤醒间隔", code=INVALID_CODE)
            if type(seconds) is not int or not 0 <= seconds <= 2_147_483_647:
                raise InvalidArgument("唤醒间隔须为非负整数秒，最大 2147483647", code=INVALID_CODE)

    for key in POSITIVE_INT_BUDGET_KEYS:
        if key in cleaned:
            value = cleaned[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise InvalidArgument(f"budget.{key} 必须是非负整数（0 表示不限制）", code=INVALID_CODE)

    if "coalesce_ms" in cleaned:
        value = cleaned["coalesce_ms"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidArgument("budget.coalesce_ms 必须是 >= 0 的整数", code=INVALID_CODE)

    if "max_severity" in cleaned:
        value = cleaned["max_severity"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2:
            raise InvalidArgument(
                "budget.max_severity 必须是 0/1/2（severity 数值越小越紧急：0=P0，2=P2；"
                "设 1 保留 P0+P1、丢 P2，设 0 只留 P0；缺省不过滤）",
                code=INVALID_CODE,
            )

    if "quiet_hours" in cleaned:
        quiet_hours = cleaned["quiet_hours"]
        if (
            not isinstance(quiet_hours, (list, tuple))
            or len(quiet_hours) != 2
            or any(
                isinstance(hour, bool)
                or not isinstance(hour, int)
                or not 0 <= hour <= 23
                for hour in quiet_hours
            )
        ):
            raise InvalidArgument(
                "budget.quiet_hours 必须是长度为 2 的 [开始, 结束]，取值 0–23",
                code=INVALID_CODE,
            )
        cleaned["quiet_hours"] = list(quiet_hours)

    return cleaned
