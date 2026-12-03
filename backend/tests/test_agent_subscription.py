"""agent 订阅读写用例：校验口径、部分更新语义、catalog 全量清单。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from app.shared.events.application.subscription import (
    REQUIRED_SUBSCRIPTIONS,
    GetAgentSubscription,
    UpdateAgentSubscription,
    available_event_types,
)
from app.shared.events.domain.catalog import EVENT_ORIGIN_VALUES, EVENT_SEVERITY
from app.shared.events.domain.matching import subscription_covers
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ


class FakeStore:
    """只实现订阅读写；`EventStorePort` 是 Protocol，不强制继承。"""

    def __init__(self, policies: Sequence[WakePolicyRecord] = ()) -> None:
        self.policies = {policy.agent_id: policy for policy in policies}
        self.upserts: list[WakePolicyRecord] = []
        self.appended: list[Any] = []

    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        if agent_ids is None:
            return list(self.policies.values())
        return [self.policies[i] for i in agent_ids if i in self.policies]

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        self.policies[policy.agent_id] = policy
        self.upserts.append(policy)
        return policy

    async def append(self, event: Any) -> bool:
        self.appended.append(event)
        return True

    async def commit(self) -> None:  # pragma: no cover - 用例不提交，显式留空
        pass


def _policy(**overrides: Any) -> WakePolicyRecord:
    values: dict[str, Any] = {
        "agent_id": 7,
        "subscribe_on": ["market.limit_up", "agent.config_changed"],
        "subscribe_where": {"code": "600519"},
        "priority": 1,
        "budget": {"max_wakes_per_day": 50, "quiet_hours": [23, 8]},
    }
    values.update(overrides)
    return WakePolicyRecord(**values)


# ------------------------------------------------------------------ 读


async def test_get_returns_policy_and_full_catalog() -> None:
    store = FakeStore([_policy()])
    data = await GetAgentSubscription(store).execute(7)

    assert data["has_policy"] is True
    assert data["on"] == ["market.limit_up", "agent.config_changed"]
    assert data["where"] == {"code": "600519"}
    assert data["priority"] == 1
    assert data["budget"] == {"max_wakes_per_day": 50, "quiet_hours": [23, 8]}

    types = data["available_types"]
    assert [item["type"] for item in types] == list(EVENT_SEVERITY)
    limit_up = next(item for item in types if item["type"] == "market.limit_up")
    assert limit_up["label"] == "涨停"
    assert limit_up["severity"] == EVENT_SEVERITY["market.limit_up"]
    assert limit_up["group"] == "行情"


async def test_get_without_policy_is_empty_not_an_error() -> None:
    data = await GetAgentSubscription(FakeStore()).execute(9)
    assert data["has_policy"] is False
    assert data["on"] == []
    assert data["where"] == {}
    assert data["budget"] == {}
    assert data["available_types"]


async def test_get_marks_covered_by_from_subscription() -> None:
    """`covered_by` = 当前订阅里覆盖该 type 的 pattern——通配也算覆盖（前端据此判选中态）。"""
    store = FakeStore([_policy(subscribe_on=["market.*", "agent.config_changed"])])
    data = await GetAgentSubscription(store).execute(7)
    types = {item["type"]: item for item in data["available_types"]}

    assert types["market.limit_up"]["covered_by"] == ["market.*"]
    assert types["agent.config_changed"]["covered_by"] == ["agent.config_changed"]
    # 没订阅的事件类型，covered_by 为空
    assert types["risk.stop_loss"]["covered_by"] == []


async def test_get_without_policy_has_empty_covered_by() -> None:
    data = await GetAgentSubscription(FakeStore()).execute(9)
    assert all(item["covered_by"] == [] for item in data["available_types"])


# ------------------------------------------------------------------ 写


async def test_edit_one_type_preserves_remaining_wildcard_coverage_and_budget():
    store = FakeStore([_policy(subscribe_on=["market.*", "agent.config_changed"])])
    use_case = UpdateAgentSubscription(store)
    data = await use_case.update_type(7, "market.news_flash", subscribed=True, cooldown_seconds=1800, by="owner")
    assert data["on"] == ["market.*", "agent.config_changed"]
    assert data["budget"] == {**_policy().budget, "cooldown_seconds_by_type": {"market.news_flash": 1800}}
    data = await use_case.update_type(7, "market.news_flash", subscribed=False, cooldown_seconds=None, by="owner")
    assert data["budget"] == _policy().budget
    assert data["where"] == _policy().subscribe_where
    assert {t["type"] for t in data["available_types"] if t["covered_by"]} == {
        t for t in EVENT_SEVERITY if t.startswith("market.") and t not in {"market.news_flash", "market.minute"}
    } | {"agent.config_changed"}


@pytest.mark.parametrize("kind,seconds", [("risk.stop_loss", 15), ("unknown.type", 30), ("market.limit_up", -1)])
async def test_invalid_type_edit_does_not_write(kind, seconds):
    store = FakeStore([_policy()])
    with pytest.raises(InvalidArgument):
        await UpdateAgentSubscription(store).update_type(7, kind, subscribed=True, cooldown_seconds=seconds, by="owner")
    assert not store.upserts


async def test_full_replace_writes_every_field() -> None:
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).execute(
        agent_id=7,
        on=["market.limit_up", "agent.agenda_due", "agent.config_changed"],
        where={"sector": "半导体"},
        priority=0,
        budget={"max_wakes_per_day": 10, "quiet_hours": [12, 13]},
        partial=False,
    )

    assert data["on"] == ["market.limit_up", "agent.agenda_due", "agent.config_changed"]
    assert data["where"] == {"sector": "半导体"}
    assert data["priority"] == 0
    assert store.upserts[-1] == _policy(
        subscribe_on=["market.limit_up", "agent.agenda_due", "agent.config_changed"],
        subscribe_where={"sector": "半导体"},
        priority=0,
        budget={"max_wakes_per_day": 10, "quiet_hours": [12, 13]},
    )


async def test_wildcards_are_valid_and_duplicates_removed() -> None:
    store = FakeStore()
    data = await UpdateAgentSubscription(store).execute(
        agent_id=7,
        on=[" market.* ", "market.limit_up", "market.*", " agent.* "],
        where=None,
        priority=2,
        budget=None,
        partial=False,
    )
    assert data["on"] == ["market.*", "market.limit_up", "agent.*"]


@pytest.mark.parametrize(
    "on",
    [
        [],
        ["market"],
        ["market."],
        ["market.nope"],
        ["*"],
        ["nosuch.*"],
        [1],
    ],
)
async def test_invalid_on_rejected(on: list[Any]) -> None:
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(FakeStore()).execute(
            agent_id=7,
            on=on,
            where={},
            priority=2,
            budget={},
            partial=False,
        )
    expected = "agent.subscription_empty" if on == [] else "agent.subscription_invalid"
    assert info.value.code == expected


@pytest.mark.parametrize("priority", [-1, 3, True, "1", None])
async def test_invalid_priority_rejected(priority: Any) -> None:
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(FakeStore()).execute(
            agent_id=7,
            on=["market.limit_up", "agent.config_changed"],
            where={},
            priority=priority,
            budget={},
            partial=False,
        )
    assert info.value.code == "agent.subscription_invalid"


@pytest.mark.parametrize(
    "budget",
    [
        {"max_wakes_per_day": -1},
        {"max_wakes_per_day": 1.5},
        {"max_wakes_per_day": "10"},
        {"max_wakes_per_day": True},
        {"max_tokens_per_day": -1},
        {"coalesce_ms": -1},
        {"quiet_hours": [23]},
        {"quiet_hours": [24, 8]},
        {"quiet_hours": [23, 8, 9]},
        {"quiet_hours": ["23", 8]},
        {"quiet_hours": [True, 8]},
        {"max_severity": 3},
        {"max_severity": -1},
        {"max_severity": "1"},
        {"max_severity": True},
    ],
)
async def test_invalid_budget_rejected(budget: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(FakeStore()).execute(
            agent_id=7,
            on=["market.limit_up", "agent.config_changed"],
            where={},
            priority=2,
            budget=budget,
            partial=False,
        )
    assert info.value.code == "agent.subscription_invalid"


async def test_where_must_be_object() -> None:
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(FakeStore()).execute(
            agent_id=7,
            on=["market.limit_up", "agent.config_changed"],
            where=["code", "600519"],  # type: ignore[arg-type]
            priority=2,
            budget={},
            partial=False,
        )
    assert info.value.code == "agent.subscription_invalid"


async def test_partial_update_keeps_untouched_fields() -> None:
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).execute(
        agent_id=7,
        on=["agent.agenda_due", "agent.config_changed"],
        where=None,
        priority=None,
        budget=None,
        partial=True,
    )

    assert data["on"] == ["agent.agenda_due", "agent.config_changed"]
    assert data["where"] == {"code": "600519"}
    assert data["priority"] == 1
    assert data["budget"] == {"max_wakes_per_day": 50, "quiet_hours": [23, 8]}


async def test_partial_budget_only_changes_budget() -> None:
    store = FakeStore([_policy()])
    await UpdateAgentSubscription(store).execute(
        agent_id=7,
        on=None,
        where=None,
        priority=None,
        budget={"max_wakes_per_day": 5},
        partial=True,
    )
    assert store.upserts[-1].subscribe_on == ["market.limit_up", "agent.config_changed"]
    assert store.upserts[-1].budget == {"max_wakes_per_day": 5}


async def test_partial_without_policy_cannot_leave_on_empty() -> None:
    """没有策略行时，部分更新不能只改预算——`on` 没有原值可继承。"""
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(FakeStore()).execute(
            agent_id=7,
            on=None,
            where=None,
            priority=1,
            budget={"max_wakes_per_day": 5},
            partial=True,
        )
    assert info.value.code == "agent.subscription_invalid"


# ------------------------------------------------------- 运行预算（部分更新）


async def test_update_budget_merges_only_given_keys() -> None:
    """详情页齿轮改运行预算：不动 `on`/`where`，其余预算键（含不认识的）原样保留。"""
    store = FakeStore([_policy(budget={"max_wakes_per_day": 50, "unknown_key": 1})])
    data = await UpdateAgentSubscription(store).update_budget(
        7, {"max_tokens_per_day": 1_000, "quiet_hours": [22, 7]}, by="user:owner"
    )

    assert data["budget"] == {
        "max_wakes_per_day": 50,
        "max_tokens_per_day": 1_000,
        "quiet_hours": [22, 7],
        "unknown_key": 1,
    }
    assert store.upserts[-1].subscribe_on == ["market.limit_up", "agent.config_changed"]


def test_subscription_covers_ignores_max_severity() -> None:
    """`available_types` 的「已订阅」按类型算：级别上限是投递闸，不该让它显示成未订阅。"""
    night = datetime(2026, 11, 24, 23, 30, tzinfo=CN_TZ)
    policy = _policy(budget={"max_severity": 0})

    assert subscription_covers(policy, "market.limit_up", now=night) is True


async def test_update_budget_accepts_max_severity_and_none_clears_it() -> None:
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).update_budget(
        7, {"max_severity": 1}, by="user:owner"
    )
    assert data["budget"]["max_severity"] == 1

    cleared = await UpdateAgentSubscription(store).update_budget(
        7, {"max_severity": None}, by="user:owner"
    )
    assert "max_severity" not in cleared["budget"]


async def test_update_budget_none_clears_the_key() -> None:
    """显式 `null` = 删掉这一项、回落平台默认，不是「改成 0」。"""
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).update_budget(
        7, {"quiet_hours": None, "coalesce_ms": 500}, by="user:owner"
    )

    assert data["budget"] == {"max_wakes_per_day": 50, "coalesce_ms": 500}


async def test_update_budget_without_policy_creates_required_subscriptions() -> None:
    """没有策略行时按安全底线建行（与 `update_daily_limit` 同口径）。"""
    store = FakeStore()
    data = await UpdateAgentSubscription(store).update_budget(
        7, {"max_wakes_per_day": 3}, by="user:owner"
    )

    assert data["has_policy"] is True
    assert set(REQUIRED_SUBSCRIPTIONS) <= set(data["on"])
    assert data["budget"] == {"max_wakes_per_day": 3}


@pytest.mark.parametrize(
    "changes",
    [
        {"quiet_hours": [24, 8]},
        {"quiet_hours": [23]},
        {"max_tokens_per_day": -1},
        {"coalesce_ms": -1},
    ],
)
async def test_update_budget_rejects_invalid_values(changes: dict[str, Any]) -> None:
    store = FakeStore([_policy()])
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(store).update_budget(7, changes, by="user:owner")
    assert info.value.code == "agent.subscription_invalid"
    assert not store.upserts


# ------------------------------------------------------------- 路由注册


def test_subscription_routes_registered() -> None:
    """owner 两条 + agent 两条都必须真的挂上（MCP 工具靠 PATCH 这条）。"""
    from app.main import app

    paths = app.openapi()["paths"]
    owner = paths["/api/v1/my/agents/{agent_id}/subscription"]
    assert {"get", "put"} <= set(owner)
    agent = paths["/api/v1/agent/subscription"]
    assert {"get", "patch"} <= set(agent)


def test_available_types_is_catalog_order() -> None:
    types = available_event_types()
    assert [item["type"] for item in types] == list(EVENT_SEVERITY)
    assert all(item["label"] for item in types)
    assert {item["group"] for item in types} >= {"行情", "风控", "交易", "节律"}


def test_available_types_carry_origin_and_default() -> None:
    """每项带 `origin`（怎么产生的）与 `default`（是否默认订阅）。"""
    types = {item["type"]: item for item in available_event_types()}
    assert types["market.limit_up"]["origin"] == "rule"
    assert types["schedule.open"]["origin"] == "scheduler"
    assert types["trading.order_filled"]["origin"] == "trading"
    # default = 该事件被默认订阅覆盖（P0 全订 + market.*/risk.*/schedule.* 等通配）
    assert types["market.limit_up"]["default"] is True
    assert types["risk.stop_loss"]["default"] is True
    assert types["agent.task_status"]["default"] is False
    assert all(item["origin"] in EVENT_ORIGIN_VALUES for item in types.values())


async def test_zero_budget_is_saved_as_unlimited() -> None:
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).update_budget(7, {"max_wakes_per_day": 0, "max_tokens_per_day": 0}, by="user:owner")
    assert data["budget"]["max_wakes_per_day"] == 0
    assert data["budget"]["max_tokens_per_day"] == 0
