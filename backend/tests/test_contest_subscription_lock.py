"""item 378：赛期内的比赛事件订阅不许退（`subscription.contest_locked`）。

判据是 `_require_locked`，判据的输入（哪些类型在当前 agnet 的哪几场 active 比赛下被锁）
在竞技领域算（`live_contest_subscription_locks`），这里测事件中枢这一侧的两条：
- 类型被拿掉 / 被 `域.*` 通配替换掉 → 拒；
- 类型还在，但 `where` 把这个赛事筛掉（等于不投递）→ 也拒。
`PATCH .../budget` 只动预算键，不受影响。
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from app.competition.domain.subscription import (
    CONTEST_SUBSCRIPTION_EVENTS,
    CONTEST_SUBSCRIPTION_LOCKED_CODE,
    CONTEST_SUBSCRIPTION_LOCKED_MESSAGE,
)
from app.shared.events.application.subscription import (
    LockedSubscription,
    UpdateAgentSubscription,
)
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.kernel.errors import Conflict

AGENT_ID = 7


class FakeStore:
    def __init__(self, policies: Sequence[WakePolicyRecord] = ()) -> None:
        self.policies = {policy.agent_id: policy for policy in policies}
        self.upserts: list[WakePolicyRecord] = []
        self.appended: list[Any] = []

    async def list_policies(self, *, agent_ids: Sequence[int] | None = None):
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

    async def commit(self) -> None:  # pragma: no cover - 用例不提交
        pass


def _locked(contest_id: int = 11) -> list[LockedSubscription]:
    return [
        LockedSubscription(
            event_type=event_type,
            code=CONTEST_SUBSCRIPTION_LOCKED_CODE,
            message=CONTEST_SUBSCRIPTION_LOCKED_MESSAGE,
            detail={"contest_id": contest_id, "event_type": event_type},
            probe={"contest_id": contest_id},
        )
        for event_type in CONTEST_SUBSCRIPTION_EVENTS
    ]


def _policy(*, on=None, where=None) -> WakePolicyRecord:
    return WakePolicyRecord(
        agent_id=AGENT_ID,
        subscribe_on=list(on or [*CONTEST_SUBSCRIPTION_EVENTS, "agent.config_changed"]),
        subscribe_where=dict(where or {}),
        priority=2,
        budget={"max_wakes_per_day": 50},
    )


async def test_keeping_contest_types_passes():
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=[*CONTEST_SUBSCRIPTION_EVENTS, "agent.config_changed"],
        priority=2,
        partial=False,
        locked=_locked(),
    )
    assert set(CONTEST_SUBSCRIPTION_EVENTS) <= set(data["on"])
    assert len(store.upserts) == 1


async def test_dropping_one_contest_type_rejected():
    store = FakeStore([_policy()])
    remaining = [t for t in CONTEST_SUBSCRIPTION_EVENTS if t != "contest.finished"]
    with pytest.raises(Conflict) as exc:
        await UpdateAgentSubscription(store).execute(
            agent_id=AGENT_ID,
            on=[*remaining, "agent.config_changed"],
            priority=2,
            partial=False,
            locked=_locked(),
        )
    assert exc.value.code == CONTEST_SUBSCRIPTION_LOCKED_CODE
    assert CONTEST_SUBSCRIPTION_LOCKED_MESSAGE in str(exc.value)
    assert exc.value.detail["event_type"] == "contest.finished"
    assert exc.value.detail["contest_id"] == 11
    assert store.upserts == []


async def test_wildcard_covering_contest_types_passes():
    """`contest.*` 通配仍能投递每个比赛事件，等价于保留，不是退订。"""
    store = FakeStore([_policy()])
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=["contest.*", "agent.config_changed"],
        priority=2,
        partial=False,
        locked=_locked(),
    )
    assert store.upserts[0].subscribe_on == ["contest.*", "agent.config_changed"]


async def test_wildcard_limited_to_other_domain_rejected():
    store = FakeStore([_policy()])
    with pytest.raises(Conflict):
        await UpdateAgentSubscription(store).execute(
            agent_id=AGENT_ID,
            on=["market.*", "agent.config_changed"],
            priority=2,
            partial=False,
            locked=_locked(),
        )


async def test_where_filtering_out_the_contest_rejected():
    """类型留着、`where` 换成别的 contest_id，效果与退订一样，必须拒。"""
    store = FakeStore([_policy()])
    with pytest.raises(Conflict) as exc:
        await UpdateAgentSubscription(store).execute(
            agent_id=AGENT_ID,
            on=[*CONTEST_SUBSCRIPTION_EVENTS, "agent.config_changed"],
            where={"contest_id": 99},
            priority=2,
            partial=False,
            locked=_locked(contest_id=11),
        )
    assert exc.value.code == CONTEST_SUBSCRIPTION_LOCKED_CODE


async def test_where_keeping_the_contest_passes():
    store = FakeStore([_policy()])
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=[*CONTEST_SUBSCRIPTION_EVENTS, "agent.config_changed"],
        where={"contest_id": 11},
        priority=2,
        partial=False,
        locked=_locked(contest_id=11),
    )
    assert store.upserts[0].subscribe_where == {"contest_id": 11}


async def test_update_type_cannot_drop_contest_event():
    """单类型开关（PUT .../types/{event_type}）也是退订入口，同样要拒。"""
    store = FakeStore([_policy()])
    with pytest.raises(Conflict) as exc:
        await UpdateAgentSubscription(store).update_type(
            AGENT_ID,
            "contest.finished",
            subscribed=False,
            cooldown_seconds=None,
            by="user:owner",
            locked=_locked(),
        )
    assert exc.value.code == CONTEST_SUBSCRIPTION_LOCKED_CODE


async def test_update_type_can_still_add_and_tune_others():
    store = FakeStore([_policy()])
    data = await UpdateAgentSubscription(store).update_type(
        AGENT_ID,
        "market.limit_up",
        subscribed=True,
        cooldown_seconds=30,
        by="user:owner",
        locked=_locked(),
    )
    assert "market.limit_up" in data["on"]


async def test_budget_change_unaffected_by_lock():
    """预算不是退订：锁定期间照常能改唤醒预算。"""
    store = FakeStore([_policy()])
    await UpdateAgentSubscription(store).update_budget(
        AGENT_ID, {"max_wakes_per_day": 5}, by="user:owner"
    )
    assert store.upserts[0].budget["max_wakes_per_day"] == 5


async def test_no_lock_means_no_restriction():
    store = FakeStore([_policy()])
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=["market.limit_up", "agent.config_changed"],
        priority=2,
        partial=False,
        locked=(),
    )
    assert store.upserts[0].subscribe_on == ["market.limit_up", "agent.config_changed"]
