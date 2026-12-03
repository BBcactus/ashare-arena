"""发布侧三道预算闸：静默时段 / 每日唤醒笔数 / 每日 token 预算（item 132）。

修复前 `wake_policy.budget` 里的 `quiet_hours` 与 `max_tokens_per_day` 只做入参校验、
落库后没有任何消费点（`docs/agent-wake-flow.md` §6 缺口 2/5），agent 配了也白配。
这里把「什么情况下不唤醒、为什么」钉死：

- 静默时段按**上海墙上时间**判断，支持 `[23, 8]` 这种跨零点窗口；
- token 预算的数据源是 `run_record.token_used`（listener 收尾上报），没有记录算 0，
  **缺数据不当超预算**（宁可多叫醒一次，也别因为没上报把整条链路静音）；
- P0 事件（风控/止损/删除）绕过全部三道预算闸；
- 每次跳过都写进 `PublishReceipt.skipped_reasons`，日志里能按原因码 grep。

不连库：`FakeStore` 只实现 `PublishEvent` 用到的那几个方法。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.shared.events.application.publish import (
    SKIP_QUIET_HOURS,
    SKIP_TOKEN_BUDGET,
    SKIP_WAKE_BUDGET,
    SKIP_WAKE_COOLDOWN,
    PublishEvent,
)
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    WakePolicyRecord,
)
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.support_events import RecordingSubscriptionSkips

AGENT_ID = agent_uuid(7)
# P1：走预算闸；P0 用来验证「风控不能被预算吞掉」
P1_TYPE = "market.limit_up"
P0_TYPE = "risk.stop_loss"


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 24, hour, minute, tzinfo=CN_TZ)


class FakeStore(RecordingSubscriptionSkips):
    """只够 publish 跑完的内存实现：单 policy、单 agent、可注入当日用量。"""

    def __init__(
        self,
        budget: dict[str, object],
        *,
        wakes_today: int = 0,
        tokens_used: int = 0,
        woken_recently: bool = False,
    ):
        self.policy = WakePolicyRecord(
            agent_id=AGENT_ID,
            subscribe_on=["market.*", "risk.*"],
            subscribe_where={},
            priority=1,
            budget=budget,
        )
        self.wakes_today = wakes_today
        self.tokens_used = tokens_used
        #: 冷却窗口内是否已经叫醒过这个 agent（模拟 wake_queue 里的历史投递）
        self.woken_recently = woken_recently
        self.enqueued: list[tuple[int, int]] = []
        self.commits = 0

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        record = EventRecord(
            id=1,
            type=event.type,
            severity=event.severity if event.severity is not None else 1,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=event.payload,
            dedupe_key=event.dedupe_key or "dedupe",
            origin=event.origin,
            trace_id=event.trace_id or "trace",
            as_of=event.as_of or _at(10),
            created_at=_at(10),
        )
        return record, True

    async def commit(self) -> None:
        self.commits += 1

    async def list_policies(self) -> list[WakePolicyRecord]:
        return [self.policy]

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        assert agent_id == AGENT_ID
        return self.wakes_today

    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        assert agent_id == AGENT_ID
        return self.tokens_used

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        return False

    async def has_recent_wake(self, agent_id: int, event_type: str, since: datetime):
        self.recent_since = since
        return self.woken_recently

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.enqueued.append((event_id, agent_id))
        return True


async def _publish(
    store: FakeStore, *, event_type: str, now: datetime, severity: int | None = None
):
    return await PublishEvent(store).execute(
        NewEvent(
            type=event_type,
            subject_type="market",
            subject_id="600000",
            severity=severity,
        ),
        now=now,
    )


# --------------------------------------------------------------------- 静默时段


@pytest.mark.asyncio
async def test_quiet_hours_skips_wake_and_records_reason() -> None:
    """23:30 落在 [23, 8] 里：不唤醒，回执带原因，队列里也没有。"""
    store = FakeStore({"quiet_hours": [23, 8]})
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(23, 30))

    assert receipt.woken_agents == []
    assert receipt.skipped_agents == [AGENT_ID]
    assert receipt.skipped_reasons == {AGENT_ID: SKIP_QUIET_HOURS}
    assert store.enqueued == []


@pytest.mark.asyncio
async def test_quiet_hours_wraps_midnight() -> None:
    """跨零点窗口 [22, 6]：03:00 静默，12:00 正常投递。"""
    quiet = FakeStore({"quiet_hours": [22, 6]})
    assert (await _publish(quiet, event_type=P1_TYPE, now=_at(3))).woken_agents == []

    awake = FakeStore({"quiet_hours": [22, 6]})
    assert (await _publish(awake, event_type=P1_TYPE, now=_at(12))).woken_agents == [
        AGENT_ID
    ]


@pytest.mark.asyncio
async def test_quiet_hours_empty_window_means_no_quiet() -> None:
    """`[0, 0]` 是空区间（不静默），不是「整天静默」——写反了不该让 agent 收不到唤醒。"""
    store = FakeStore({"quiet_hours": [0, 0]})
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(0, 30))
    assert receipt.woken_agents == [AGENT_ID]


@pytest.mark.asyncio
async def test_p0_bypasses_all_budgets() -> None:
    """P0（止损/风控）在静默时段、预算耗尽时照样唤醒。"""
    store = FakeStore(
        {"quiet_hours": [23, 8], "max_wakes_per_day": 1, "max_tokens_per_day": 100},
        wakes_today=99,
        tokens_used=10_000,
    )
    receipt = await _publish(store, event_type=P0_TYPE, now=_at(23, 30))
    assert receipt.woken_agents == [AGENT_ID]
    assert receipt.skipped_reasons == {}


# --------------------------------------------------------------------- token 预算


@pytest.mark.asyncio
async def test_token_budget_exhausted_skips_wake() -> None:
    store = FakeStore({"max_tokens_per_day": 1_000}, tokens_used=1_000)
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))

    assert receipt.woken_agents == []
    assert receipt.skipped_reasons == {AGENT_ID: SKIP_TOKEN_BUDGET}
    assert store.enqueued == []


@pytest.mark.asyncio
async def test_token_budget_under_limit_still_wakes() -> None:
    store = FakeStore({"max_tokens_per_day": 1_000}, tokens_used=999)
    assert (await _publish(store, event_type=P1_TYPE, now=_at(10))).woken_agents == [
        AGENT_ID
    ]


@pytest.mark.asyncio
async def test_dirty_token_budget_does_not_mute() -> None:
    """预算值解析不出来（脏 JSONB）时回落**全局默认 100M**，不能读成 0 把链路静音。

    item 111 之前 agent 没配 `max_tokens_per_day` 就等于不限；现在默认值对所有 agent
    生效，所以「脏数据」的语义从「不限额」变成「按默认值算」——这里钉住的是它没有变成 0。
    """
    store = FakeStore({"max_tokens_per_day": "not-a-number"}, tokens_used=1_000)
    assert (await _publish(store, event_type=P1_TYPE, now=_at(10))).woken_agents == [
        AGENT_ID
    ]


@pytest.mark.asyncio
async def test_dirty_token_budget_still_honors_global_default() -> None:
    """脏值回落默认值时仍然是**限额**，不是免检：超过 100M 照样被拒并留原因。"""
    store = FakeStore({"max_tokens_per_day": "not-a-number"}, tokens_used=10**8)
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))
    assert receipt.woken_agents == []
    assert receipt.skipped_reasons == {AGENT_ID: SKIP_TOKEN_BUDGET}


@pytest.mark.asyncio
async def test_agent_without_token_budget_key_is_still_capped() -> None:
    """没配 `max_tokens_per_day` 的 agent 也进闸（默认 100M）——以前它完全不受限。"""
    store = FakeStore({}, tokens_used=10**8)
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))
    assert receipt.skipped_reasons == {AGENT_ID: SKIP_TOKEN_BUDGET}
    assert store.enqueued == []


# --------------------------------------------------------------------- 唤醒笔数


@pytest.mark.asyncio
async def test_wake_budget_skip_reason() -> None:
    """唤醒笔数超限也要留原因（原来只记 agent id，无法区分「没订阅」）。"""
    store = FakeStore({"max_wakes_per_day": 3}, wakes_today=3)
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))

    assert receipt.skipped_reasons == {AGENT_ID: SKIP_WAKE_BUDGET}
    assert store.enqueued == []


# --------------------------------------------------------------------- 唤醒冷却


@pytest.mark.asyncio
async def test_wake_cooldown_skips_wake_but_keeps_event():
    """冷却只压「叫醒」不压「落库」：回执里 created=True、woken 为空、原因可查。"""
    store = FakeStore({}, woken_recently=True)

    receipt = await PublishEvent(store, wake_cooldowns={P1_TYPE: 900}).execute(
        NewEvent(type=P1_TYPE, subject_type="news", subject_id="ths-1"), now=_at(10)
    )

    assert receipt.created is True
    assert receipt.woken_agents == []
    assert receipt.skipped_reasons == {AGENT_ID: SKIP_WAKE_COOLDOWN}
    assert store.enqueued == []


@pytest.mark.asyncio
async def test_wake_cooldown_does_not_apply_without_config():
    """默认不冷却：没配 `wake_cooldowns` 的事件照旧每次都叫醒（历史行为不变）。"""
    store = FakeStore({}, woken_recently=True)

    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))

    assert receipt.woken_agents == [AGENT_ID]


@pytest.mark.parametrize("seconds,expected_since", [(0, None), (1800, _at(9, 30))])
async def test_subscription_overrides_event_source_cooldown(seconds, expected_since):
    store = FakeStore({"cooldown_seconds_by_type": {P1_TYPE: seconds}}, woken_recently=True)
    receipt = await PublishEvent(store, wake_cooldowns={P1_TYPE: 900}).execute(
        NewEvent(type=P1_TYPE, subject_type="news", subject_id="n1"), now=_at(10)
    )
    assert getattr(store, "recent_since", None) == expected_since
    assert receipt.woken_agents == ([] if seconds else [AGENT_ID])
    assert store.subscription_skips == ({(AGENT_ID, 1): SKIP_WAKE_COOLDOWN} if seconds else {})


@pytest.mark.asyncio
async def test_wake_cooldown_never_blocks_p0():
    """P0（风控/止损）永远叫醒，冷却不能把它们吞掉。"""
    store = FakeStore({}, woken_recently=True)

    receipt = await PublishEvent(store, wake_cooldowns={P0_TYPE: 900}).execute(
        NewEvent(type=P0_TYPE, subject_type="account", subject_id="1"), now=_at(10)
    )

    assert receipt.woken_agents == [AGENT_ID]


@pytest.mark.asyncio
async def test_zero_wake_and_token_limits_are_unlimited() -> None:
    store = FakeStore({"max_wakes_per_day": 0, "max_tokens_per_day": 0}, wakes_today=100_000, tokens_used=10**10)
    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10))
    assert receipt.woken_agents == [AGENT_ID]
    assert receipt.skipped_reasons == {}


# ------------------------------------------------------------------ 订阅级别上限


@pytest.mark.asyncio
async def test_max_severity_drops_noisier_event():
    """订阅上限 1、事件是 P2：事件照旧落库，但不叫醒这个 agent，也不算「唤醒被跳过」。"""
    store = FakeStore({"max_severity": 1})

    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10), severity=2)

    assert receipt.created is True
    assert receipt.woken_agents == []
    assert receipt.skipped_reasons == {}
    assert store.enqueued == []


@pytest.mark.asyncio
async def test_max_severity_keeps_event_within_cap():
    store = FakeStore({"max_severity": 1})

    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10), severity=1)

    assert receipt.woken_agents == [AGENT_ID]
    assert store.enqueued == [(1, AGENT_ID)]


@pytest.mark.asyncio
async def test_max_severity_zero_keeps_only_p0():
    """上限 0 只留 P0：P0 对任何合法上限都放行，P1/P2 都被拦下。"""
    store = FakeStore({"max_severity": 0})
    p0 = await _publish(store, event_type=P0_TYPE, now=_at(10), severity=0)
    assert p0.woken_agents == [AGENT_ID]

    store = FakeStore({"max_severity": 0})
    p1 = await _publish(store, event_type=P1_TYPE, now=_at(10), severity=1)
    assert p1.woken_agents == []


@pytest.mark.asyncio
async def test_max_severity_absent_keeps_legacy_behavior():
    """缺省不过滤：P2 事件照旧叫醒，老订阅不受影响。"""
    store = FakeStore({})

    receipt = await _publish(store, event_type=P1_TYPE, now=_at(10), severity=2)

    assert receipt.woken_agents == [AGENT_ID]


@pytest.mark.asyncio
async def test_dirty_max_severity_does_not_mute():
    """脏 JSONB（字符串/越界）按「不过滤」处理：坏配置不能把整条链路静音。"""
    for dirty in ("1", 3, -1, True):
        store = FakeStore({"max_severity": dirty})
        receipt = await _publish(store, event_type=P1_TYPE, now=_at(10), severity=2)
        assert receipt.woken_agents == [AGENT_ID], dirty
