"""人类消息高优旁路：队列优先级刻度 + 认领排序（`docs/agent-wake-flow.md` §5-6）。

两段：

1. **纯函数**：`wake_priority()` 把 P 级（0 最急）换算成队列刻度（2 最急）。
   两个刻度方向相反，混用一次就会让「人发的消息」排到「行情批」后面；
2. **真库**：`SqlEventStore.claim_wakes` 的 `ORDER BY` 必须让最高档先被取走——
   这条只能连库测，`FakeStore` 的认领是列表顺序，证明了排序也证明不了 SQL。

真库不可用时整个文件 skip（与 `tests/test_identity_agent_events.py` 同口径）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent, WakeItem, WakePolicyRecord
from app.shared.events.domain.priority import (
    HUMAN_DIRECTIVE,
    MAX_WAKE_PRIORITY,
    wake_priority,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ, now_utc
from tests.test_event_hub import FakeStore

LOOP_SCOPE = "session"
NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)
#: 定向投递按 `payload.target_agent_id` 收敛，两边必须是同一个 UUID
AGENT = uuid.UUID(int=7)


# ------------------------------------------------------------------ 刻度换算


@pytest.mark.parametrize(
    ("policy_priority", "severity", "expected"),
    [
        (2, 0, 2),  # P0（人类指令 / 风控）→ 最高档
        (2, 1, 1),  # P1 → 中档
        (2, 2, 0),  # P2 → 最低档
        (1, 2, 1),  # 订阅「只留 P1 以上」：P2 也被抬到中档
        (0, 2, 2),  # 订阅「全按 P0」：一切最高档
        (-1, 0, 2),  # 脏数据夹到最高档
        (9, 2, 0),  # 越界档位按 P2 处理
    ],
)
def test_wake_priority_scale(policy_priority: int, severity: int, expected: int) -> None:
    """队列刻度：越大越急，且夹在 `[0, MAX]` 内。"""
    assert wake_priority(policy_priority, severity) == expected


def test_wake_priority_is_bounded() -> None:
    """任何输入都不越界（`claim_wakes` 按它排序，越界会把队列顺序搅乱）。"""
    for policy_priority in range(-3, 6):
        for severity in range(4):
            assert 0 <= wake_priority(policy_priority, severity) <= MAX_WAKE_PRIORITY


# ------------------------------------------------------------------ 入队抬权


async def _publish_directive(*, severity: int | None) -> FakeStore:
    store = FakeStore()
    store.policies[AGENT] = WakePolicyRecord(
        agent_id=AGENT, subscribe_on=["human.directive"], subscribe_where={}, priority=2, budget={}
    )
    await PublishEvent(store).execute(
        NewEvent(
            type=HUMAN_DIRECTIVE,
            severity=severity,
            subject_type="agent",
            subject_id=str(AGENT),
            payload={"target_agent_id": str(AGENT), "content": "看看 600519"},
            dedupe_key="directive:1",
            origin="human:1",
            trace_id="t",
        ),
        now=NOW,
    )
    return store


@pytest.mark.asyncio
async def test_human_directive_enqueues_at_top_priority() -> None:
    """人类指令入队即最高档：owner 的消息不该排在行情批后面。"""
    store = await _publish_directive(severity=None)
    assert [w.priority for w in store.wakes] == [MAX_WAKE_PRIORITY]


@pytest.mark.asyncio
async def test_human_directive_lift_does_not_depend_on_catalog_severity() -> None:
    """抬权写在入队侧，不靠「目录里恰好是 P0」——事件级被改成 P1 也照样最高档。"""
    store = await _publish_directive(severity=1)
    assert [w.priority for w in store.wakes] == [MAX_WAKE_PRIORITY]


@pytest.mark.asyncio
async def test_coalescing_keeps_the_pending_top_priority() -> None:
    """同类合并（SKIP_COALESCED）只留原来那条：不会把已排队的最高档降回低档。"""
    store = await _publish_directive(severity=None)
    await PublishEvent(store).execute(
        NewEvent(
            type=HUMAN_DIRECTIVE,
            severity=None,
            subject_type="agent",
            subject_id=str(AGENT),
            payload={"target_agent_id": str(AGENT), "content": "再补一句"},
            dedupe_key="directive:2",
            origin="human:1",
            trace_id="t",
        ),
        now=NOW,
    )
    assert [(w.event_id, w.priority) for w in store.wakes] == [(store.events[0].id, MAX_WAKE_PRIORITY)]


@pytest.mark.asyncio
async def test_agenda_due_wakes_are_not_coalesced() -> None:
    """每条议程是一个独立实例：第二条不能被「同类合并」吃掉，否则它永远停在 due。"""
    store = FakeStore()
    store.policies[AGENT] = WakePolicyRecord(
        agent_id=AGENT,
        subscribe_on=["agent.agenda_due"],
        subscribe_where={},
        priority=2,
        budget={},
    )
    publisher = PublishEvent(store)
    for agenda_id in (101, 102):
        await publisher.execute(
            NewEvent(
                type="agent.agenda_due",
                severity=1,
                subject_type="agent",
                subject_id=str(AGENT),
                payload={"target_agent_id": str(AGENT), "agenda_id": agenda_id},
                dedupe_key=f"agenda_due:{agenda_id}",
                origin="rule",
                trace_id="t",
            ),
            now=NOW,
        )

    assert [w.event_id for w in store.wakes] == [store.events[0].id, store.events[1].id]
    assert "coalesced" not in store.subscription_skips.values()


@pytest.mark.asyncio
async def test_human_directive_ignores_coalesce_ms_delay() -> None:
    """人类指令是交互链路：即使订阅配了 coalesce_ms，首条唤醒也必须立即到期。"""
    store = FakeStore()
    store.policies[AGENT] = WakePolicyRecord(
        agent_id=AGENT,
        subscribe_on=[HUMAN_DIRECTIVE],
        subscribe_where={},
        priority=2,
        budget={"coalesce_ms": 10_000},
    )
    await PublishEvent(store).execute(
        NewEvent(
            type=HUMAN_DIRECTIVE,
            severity=None,
            subject_type="agent",
            subject_id=str(AGENT),
            payload={"target_agent_id": str(AGENT), "content": "马上看"},
            dedupe_key="directive:immediate",
            origin="human:1",
            trace_id="t",
        ),
        now=NOW,
    )

    assert [(w.run_after, w.priority) for w in store.wakes] == [(NOW, MAX_WAKE_PRIORITY)]


@pytest.mark.asyncio
async def test_queue_dispatched_directive_is_not_coalesced_into_pending_wake() -> None:
    """队列派发的指令由 chat_queue 管串行/合并：发布侧不能再把第二条并进 pending wake。"""
    store = FakeStore()
    store.policies[AGENT] = WakePolicyRecord(
        agent_id=AGENT,
        subscribe_on=[HUMAN_DIRECTIVE],
        subscribe_where={},
        priority=2,
        budget={"coalesce_ms": 10_000},
    )
    publisher = PublishEvent(store)
    for index, content in enumerate(("第一条", "第二条"), start=1):
        await publisher.execute(
            NewEvent(
                type=HUMAN_DIRECTIVE,
                severity=None,
                subject_type="agent",
                subject_id=str(AGENT),
                payload={
                    "target_agent_id": str(AGENT),
                    "content": content,
                    "queue_dispatched": True,
                },
                dedupe_key=f"directive:queue-{index}",
                origin="human:1",
                trace_id="t",
            ),
            now=NOW,
        )

    assert len(store.wakes) == 2
    assert [(w.run_after, w.priority) for w in store.wakes] == [
        (NOW, MAX_WAKE_PRIORITY),
        (NOW, MAX_WAKE_PRIORITY),
    ]
    assert "coalesced" not in store.subscription_skips.values()


# ------------------------------------------------------------------ 认领排序（真库）


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def real_db() -> None:
    """探活：连不上就 skip（本机没起中间件时不该红）。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"认领排序用例需要 backend/.env 的 DATABASE_URL：{exc}")


class Seeded:
    """一次用例造的临时数据：一个 agent 的若干「事件 + 唤醒项」。"""

    def __init__(self, agent_id: uuid.UUID, tags: list[str]) -> None:
        self.agent_id = agent_id
        self.tags = tags


async def _seed(
    rows: list[tuple[str, int, int, str]], *, running: bool = False
) -> Seeded:
    """`rows = [(event_type, severity, priority, tag)]`，按给定顺序落 `event` + `wake_queue`。

    `created_at` 用行序递增（同一事务里 `now()` 相同，测不出 created_at 的兜底）。
    `running=True` 时额外造一条 `running` 唤醒（模拟「已有 run 在跑」）。
    """
    agent_id = uuid.uuid4()
    base = now_utc()
    async with session_scope() as session:
        for index, (event_type, severity, priority, tag) in enumerate(rows):
            event_id = (
                await session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                        "dedupe_key, origin, trace_id, as_of, created_at) "
                        "VALUES (:type, :severity, 'agent', :subject, '{}'::jsonb, "
                        ":dedupe, 'rule', 't', :created, :created) RETURNING id"
                    ),
                    {
                        "type": event_type,
                        "severity": severity,
                        "subject": str(agent_id),
                        "dedupe": tag,
                        "created": base + timedelta(seconds=index),
                    },
                )
            ).scalar_one()
            await session.execute(
                text(
                    "INSERT INTO wake_queue (agent_id, event_id, priority, status, created_at) "
                    "VALUES (:agent, :event, :priority, 'queued', :created)"
                ),
                {
                    "agent": agent_id,
                    "event": event_id,
                    "priority": priority,
                    "created": base + timedelta(seconds=index),
                },
            )
        if running:
            event_id = (
                await session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                        "dedupe_key, origin, trace_id, as_of) "
                        "VALUES ('market.minute', 2, 'agent', :subject, '{}'::jsonb, "
                        ":dedupe, 'rule', 't', :created) RETURNING id"
                    ),
                    {"subject": str(agent_id), "dedupe": f"running-{agent_id}", "created": base},
                )
            ).scalar_one()
            await session.execute(
                text(
                    "INSERT INTO wake_queue (agent_id, event_id, priority, status, claimed_at) "
                    "VALUES (:agent, :event, 0, 'running', :created)"
                ),
                {"agent": agent_id, "event": event_id, "created": base},
            )
    return Seeded(agent_id, [tag for *_, tag in rows])


async def _cleanup(seeded: Seeded) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM wake_queue WHERE agent_id = :agent"),
            {"agent": seeded.agent_id},
        )
        await session.execute(
            text("DELETE FROM event WHERE dedupe_key = ANY(CAST(:tags AS text[]))"),
            {"tags": [*seeded.tags, f"running-{seeded.agent_id}"]},
        )


async def _claim(seeded: Seeded) -> list[WakeItem]:
    """认领一批（listener 用 `limit=1` 逐条取，所以这里也只取一条看「下一个是谁」）。"""
    async with session_scope() as session:
        return await SqlEventStore(session).claim_wakes(
            limit=1, now=now_utc() + timedelta(minutes=1), agent_id=seeded.agent_id
        )


async def _claim_priorities(seeded: Seeded, times: int) -> list[int]:
    """连续认领 `times` 次，返回每次拿到的 priority（`RETURNING` 无序，只能一条条看）。"""
    priorities: list[int] = []
    for _ in range(times):
        items = await _claim(seeded)
        if not items:
            break
        priorities.append(items[0].priority)
    return priorities


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_claim_takes_highest_priority_first(real_db: None) -> None:
    """降序认领：priority 2 → 1 → 0（行情批原先按升序，正好反了）。"""
    seeded = await _seed(
        [
            ("market.minute", 2, 0, f"pri0-{uuid.uuid4().hex[:8]}"),
            ("market.limit_up", 1, 1, f"pri1-{uuid.uuid4().hex[:8]}"),
            ("human.directive", 0, 2, f"pri2-{uuid.uuid4().hex[:8]}"),
        ]
    )
    try:
        assert await _claim_priorities(seeded, 3) == [2, 1, 0]
    finally:
        await _cleanup(seeded)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_p0_event_still_jumps_the_queue(real_db: None) -> None:
    """`urgent`（severity 0）仍是最前的一条快车道，与 priority 档无关。"""
    seeded = await _seed(
        [
            ("human.directive", 0, 2, f"human-{uuid.uuid4().hex[:8]}"),
            ("risk.stop_loss", 0, 0, f"risk-{uuid.uuid4().hex[:8]}"),
        ]
    )
    try:
        # 两条都是 severity 0，靠 priority 降序：人类指令（2）在前
        assert (await _claim_priorities(seeded, 2)) == [2, 0]
    finally:
        await _cleanup(seeded)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_same_priority_falls_back_to_fifo(real_db: None) -> None:
    """同档位按 `created_at, id` 先来先到（不能让后来的插队）。"""
    seeded = await _seed(
        [
            ("market.limit_up", 1, 1, f"first-{uuid.uuid4().hex[:8]}"),
            ("market.limit_up", 1, 1, f"second-{uuid.uuid4().hex[:8]}"),
        ]
    )
    try:
        claimed = []
        for _ in range(2):
            items = await _claim(seeded)
            assert items, "队列里还有两条，认领不该空"
            claimed.append(items[0].id)
        assert claimed == sorted(claimed)
    finally:
        await _cleanup(seeded)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_market_batch_already_running_does_not_block_human_directive(
    real_db: None,
) -> None:
    """有行情批在跑时，人类指令仍然排在下一条行情批前面（当前 run 结束后先取它）。

    `busy` 只挡新闻批（`or_(~news, ~busy)`）：非新闻的行情/定时批与人类指令都能被认领，
    排序决定谁先——这正是「不并发、但绝不被人为压后」的最小可行语义。
    """
    seeded = await _seed(
        [
            ("market.limit_up", 1, 1, f"batch-{uuid.uuid4().hex[:8]}"),
            ("human.directive", 0, 2, f"human-{uuid.uuid4().hex[:8]}"),
        ],
        running=True,
    )
    try:
        assert await _claim_priorities(seeded, 1) == [2]
    finally:
        await _cleanup(seeded)
