"""群聊事件最小链路（`docs/design/agent-room-event-hub.md` §3.5 / S1）。

owner 2026-12-03 实测的断点：alpha 在群里 `@beta` 只落一条文本，beta 的事件流里
什么都没有，于是 beta 永远不醒。本片补的就是这条最短链路，四个契约：

- 回复里 @ 了房内其他成员 → **每人一条** `room.mention`（P0 定向），payload 指回消息；
- 没 @ → 一条 `room.message`（P1），`wake_agents=False`：只落库，不广播叫醒全房；
- 定向投递只叫醒被 @ 的那个人（发送者不会被自己的 @ 叫醒）；
- 社交配额（每 agent 每房间每小时）撞满后退化为「不投递」，且主动 @ 入口回 429。

目录口径（P0/P1、中文名、origin）一并在这里回归：新增事件类型最容易漏的是
`EVENT_LABELS` / `EVENT_ORIGINS`，漏了 `test_labels_inventory.py` 之外没人发现。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.agent.application import rooms as rooms_module
from app.agent.application.rooms import (
    ROOM_MENTION_TYPE,
    ROOM_MESSAGE_TYPE,
    AppendRoomAgentReply,
    CreateRoomMention,
    parse_room_batch_id,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_ORIGINS,
    EVENT_SEVERITY,
    origin_of,
    severity_of,
)
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.domain.ports import AgentSummary
from app.shared.kernel.errors import InvalidArgument, RateLimited
from tests.identity_fixtures import agent_uuid
from tests.test_event_hub import NOW, FakeStore
from tests.test_rooms import FakeRoomRepo

ALPHA = agent_uuid(1)
BETA = agent_uuid(2)
NAMES = {ALPHA: "阿戊", BETA: "小北"}


class FakeDirectory:
    """`AgentDirectoryPort`：`@名字` 解析用的只读身份快照。"""

    def __init__(self, names: dict[UUID, str]) -> None:
        self.names = names

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentSummary]:
        return {
            agent_id: AgentSummary(
                agent_id=agent_id, name=self.names[agent_id], status="active"
            )
            for agent_id in agent_ids
            if agent_id in self.names
        }


class FakeDeliveryScope:
    """`DeliveryScopePort`：两个 agent 分属不同 owner，但在同一个房间里。

    群聊的合法投递依据是「同房间成员」而不是同 owner；用不同 owner 才能证明
    放行来自房间关系（同 owner 会先短路）。
    """

    async def owners_of(self, agent_ids: list[UUID]) -> dict[UUID, UUID | None]:
        return {agent_id: agent_id for agent_id in agent_ids}

    async def room_member_ids(self, room_id: int) -> frozenset[UUID]:
        return frozenset({ALPHA, BETA})


class RecordingEvents:
    """记「投了哪些事件、带没带唤醒」的 `PublishEvent` 替身。

    `store.count_events` 按真实 SQL 的口径过滤（类型 + origin + 时间窗 + payload
    里的 room_id），社交配额才能被真正验证。
    """

    def __init__(self) -> None:
        self.published: list[tuple[NewEvent, datetime, bool, bool]] = []
        self.now: datetime = NOW
        self.store = _CountingStore(self)

    async def execute(
        self,
        event: NewEvent,
        *,
        now: datetime | None = None,
        commit: bool = True,
        wake_agents: bool = True,
    ):
        at = now or self.now
        self.published.append((event, at, wake_agents, commit))
        target = event.payload.get("target_agent_id")
        woken = [target] if target is not None and wake_agents else []

        class _Receipt:
            def __init__(self, event_id: int) -> None:
                self.event = SimpleNamespace(id=event_id)
                self.created = True
                self.woken_agents = woken
                self.skipped_agents: list[UUID] = []

        return _Receipt(len(self.published))

    @property
    def events(self) -> list[NewEvent]:
        return [event for event, _at, _wake, _commit in self.published]


class _CountingStore:
    def __init__(self, owner: RecordingEvents) -> None:
        self.owner = owner

    async def lock_publish_quota(self, *, key: str) -> None:
        # 内存 Fake 不跑并发：真实仓储用事务级 advisory lock 串行化配额判定
        return None

    async def count_events(
        self,
        *,
        types=None,
        origin: str | None = None,
        since: datetime | None = None,
        room_id: int | None = None,
    ) -> int:
        rows = [
            event
            for event, at, _wake, _commit in self.owner.published
            if (not since or at >= since)
        ]
        if types:
            rows = [event for event in rows if event.type in types]
        if origin:
            rows = [event for event in rows if event.origin == origin]
        if room_id is not None:
            rows = [event for event in rows if event.payload.get("room_id") == room_id]
        return len(rows)


async def _room(repo: FakeRoomRepo):
    return await repo.create_room(
        owner_user_id=agent_uuid(9), name="早盘", agent_ids=[ALPHA, BETA]
    )


# ---------------------------------------------------------------- 目录口径


def test_room_events_are_registered_with_expected_severity() -> None:
    assert severity_of(ROOM_MENTION_TYPE) == 0  # P0：@ 到就必须叫醒
    assert severity_of(ROOM_MESSAGE_TYPE) == 1  # P1：落库就好，别广播
    assert ROOM_MENTION_TYPE in EVENT_SEVERITY and ROOM_MESSAGE_TYPE in EVENT_SEVERITY
    assert ROOM_MENTION_TYPE in EVENT_LABELS and ROOM_MESSAGE_TYPE in EVENT_LABELS
    assert origin_of(ROOM_MENTION_TYPE) == "agent"
    assert origin_of(ROOM_MESSAGE_TYPE) == "agent"
    assert EVENT_ORIGINS[ROOM_MENTION_TYPE] == "agent"


# ---------------------------------------------------------------- agent 回复产事件


@pytest.mark.asyncio
async def test_agent_reply_mention_publishes_targeted_room_mention() -> None:
    """alpha 回复里 @beta → 一条定向给 beta 的 room.mention（owner 实测的那条断点）。"""
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()

    fact = await AppendRoomAgentReply(repo, events, FakeDirectory(NAMES)).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=ALPHA,
        content="@小北 银行怎么看？",
        batch_id=f"room{room.id}-c1-{ALPHA}",
        now=NOW,
    )

    assert len(events.published) == 1
    event, at, wake_agents, commit = events.published[0]
    # 整批 @ 与房间消息同一事务：用例自己不能 commit（否则失败会留下半批）
    assert commit is False
    assert at == NOW
    assert wake_agents is True  # 定向 @ 必须真去叫醒
    assert event.type == ROOM_MENTION_TYPE
    assert event.subject_type == "room" and event.subject_id == str(room.id)
    assert event.origin == f"agent:{ALPHA}"
    payload = event.payload
    assert payload["target_agent_id"] == BETA
    assert payload["room_id"] == room.id
    assert payload["room_name"] == "早盘"
    assert payload["message_id"] == fact["message"]["id"]
    assert payload["from_agent_id"] == ALPHA
    # 房间语境：被 @ 的 beta 醒来后要靠这两个字段把「@小北」和 agent 对上
    # （room_system_prompt，设计 §3.3）
    assert payload["from_agent_name"] == "阿戊"
    assert payload["members"] == ["阿戊", "小北"]
    assert payload["to_agent_ids"] == [BETA]
    assert payload["content"] == "@小北 银行怎么看？"
    # 被 @ 的人回复时带回去的 batch：解析得回 (房间, 自己)，答复才能写回同一个房间
    assert parse_room_batch_id(payload["batch_id"]) == (room.id, BETA)
    assert fact["mentions"] == [str(BETA)]
    assert fact["mention_delivered"] == [str(BETA)]
    assert fact["mention_skipped"] == []
    # 落库的消息也记下 @ 了谁（前端/上下文读 mentions）
    assert fact["message"]["mentions"] == [BETA]


@pytest.mark.asyncio
async def test_agent_reply_without_mention_publishes_message_without_wake() -> None:
    """没 @ → room.message 只落库：`wake_agents=False` 是硬闸，不是靠没人订阅。"""
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()

    fact = await AppendRoomAgentReply(repo, events, FakeDirectory(NAMES)).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=ALPHA,
        content="银行今天量能一般",
        batch_id=f"room{room.id}-c2-{ALPHA}",
        now=NOW,
    )

    assert len(events.published) == 1
    event, _at, wake_agents, commit = events.published[0]
    assert commit is False
    assert wake_agents is False
    assert event.type == ROOM_MESSAGE_TYPE
    assert event.severity is None  # 交给 catalog 兜底成 P1
    assert "target_agent_id" not in event.payload
    assert event.payload["room_id"] == room.id
    assert event.payload["from_agent_id"] == ALPHA
    assert event.dedupe_key == f"room-message:{fact['message']['id']}"
    assert fact["mentions"] == []
    assert fact["mention_delivered"] == []


@pytest.mark.asyncio
async def test_mention_batch_is_committed_by_the_caller_once() -> None:
    """一条回复 @ 两个人：两条事件都必须 `commit=False`，整批留给调用方一次提交。

    对抗评审 P3：逐条 commit 的批量投递在第二条失败时会把「半批已投」留在库里
    （前一个 target 已经能被读到/唤醒，后一个没有）。用例层统一不提交，路由落完
    消息与全部 mention 后 `session.commit()` 一次。
    """
    repo = FakeRoomRepo()
    gamma = agent_uuid(3)
    room = await repo.create_room(
        owner_user_id=agent_uuid(9), name="三人房", agent_ids=[ALPHA, BETA, gamma]
    )
    names = {ALPHA: "阿戊", BETA: "小北", gamma: "小丙"}
    events = RecordingEvents()

    fact = await AppendRoomAgentReply(repo, events, FakeDirectory(names)).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=ALPHA,
        content="@小北 @小丙 都看下银行",
        batch_id=f"room{room.id}-c7-{ALPHA}",
        now=NOW,
    )

    assert fact["mention_delivered"] == [str(BETA), str(gamma)]
    assert len(events.published) == 2
    assert [commit for _event, _at, _wake, commit in events.published] == [False, False]
    assert {event.type for event in events.events} == {ROOM_MENTION_TYPE}


@pytest.mark.asyncio
async def test_agent_reply_does_not_mention_itself() -> None:
    """@ 自己不算：自己叫醒自己只会烧一轮额度，还会被 is_reflow 挡掉。"""
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()

    fact = await AppendRoomAgentReply(repo, events, FakeDirectory(NAMES)).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=ALPHA,
        content="@阿戊 自己记一笔",
        batch_id=f"room{room.id}-c3-{ALPHA}",
        now=NOW,
    )

    assert events.events[0].type == ROOM_MESSAGE_TYPE
    assert fact["mentions"] == []


@pytest.mark.asyncio
async def test_deduped_reply_never_publishes_a_second_event() -> None:
    """listener 兜底重投同一条回复：消息幂等，事件也不能再投一次。"""
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()
    use_case = AppendRoomAgentReply(repo, events, FakeDirectory(NAMES))  # type: ignore[arg-type]
    batch = f"room{room.id}-c4-{ALPHA}"

    first = await use_case.execute(
        room_id=room.id, agent_id=ALPHA, content="@小北 看下", batch_id=batch, now=NOW
    )
    second = await use_case.execute(
        room_id=room.id, agent_id=ALPHA, content="@小北 看下", batch_id=batch, now=NOW
    )

    assert first["deduped"] is False and second["deduped"] is True
    assert len(events.published) == 1


@pytest.mark.asyncio
async def test_reply_without_events_keeps_old_behaviour() -> None:
    """`events=None`（老调用点/单测）不产事件，返回值与改动前一致。"""
    repo = FakeRoomRepo()
    room = await _room(repo)

    fact = await AppendRoomAgentReply(repo).execute(
        room_id=room.id, agent_id=ALPHA, content="@小北 看下"
    )

    assert fact["deduped"] is False
    assert "mentions" not in fact


# ---------------------------------------------------------------- 定向投递（真发布链路）


@pytest.mark.asyncio
async def test_room_mention_wakes_only_the_mentioned_agent() -> None:
    """真 `PublishEvent` + 订阅：只有被 @ 的 beta 进唤醒队列。

    alpha 自己也订了 `room.mention`（默认订阅就是这样，P0 全订），但
    `matching.targeted_away` 会把这条事件从他这儿挡掉——发送者不该被自己的 @ 叫醒。
    """
    repo = FakeRoomRepo()
    room = await _room(repo)
    store = FakeStore()
    for agent_id in (ALPHA, BETA):
        await store.upsert_policy(
            WakePolicyRecord(
                agent_id=agent_id,
                subscribe_on=[ROOM_MESSAGE_TYPE, ROOM_MENTION_TYPE],
                subscribe_where={},
                priority=2,
                budget={"max_wakes_per_day": 100},
            )
        )

    fact = await CreateRoomMention(
        repo,
        PublishEvent(store, delivery_scope=FakeDeliveryScope()),
        FakeDirectory(NAMES),  # type: ignore[arg-type]
    ).execute(
        room_id=room.id,
        agent_id=ALPHA,
        content="@小北 一起看下银行",
        reason="想听听对手盘",
        now=NOW,
    )

    assert fact["delivered"] == [str(BETA)]
    assert [wake.agent_id for wake in store.wakes] == [BETA]
    event = store.events[0]
    assert event.type == ROOM_MENTION_TYPE
    assert event.severity == 0
    assert event.payload["target_agent_id"] == BETA
    # 主动 @ 也要在房间里留下那句话（被 @ 的人醒来才有上下文）
    assert fact["message"]["content"] == "@小北 一起看下银行"
    assert fact["message"]["meta"]["kind"] == "room.mention"


@pytest.mark.asyncio
async def test_create_room_mention_requires_a_target_in_room() -> None:
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()

    with pytest.raises(InvalidArgument) as caught:
        await CreateRoomMention(
            repo, events, FakeDirectory(NAMES)  # type: ignore[arg-type]
        ).execute(room_id=room.id, agent_id=ALPHA, content="银行怎么看", now=NOW)

    assert caught.value.code == "room.mention_no_target"
    assert events.published == []


# ---------------------------------------------------------------- 社交配额


@pytest.mark.asyncio
async def test_reply_mentions_stop_at_the_social_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配额撞满：回复照常落库，只是不再投 mention（不把整轮回复判红）。"""
    monkeypatch.setattr(rooms_module, "settings", SimpleNamespace(room_mentions_per_hour=1))
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()
    use_case = AppendRoomAgentReply(repo, events, FakeDirectory(NAMES))  # type: ignore[arg-type]

    first = await use_case.execute(
        room_id=room.id,
        agent_id=ALPHA,
        content="@小北 第一句",
        batch_id=f"room{room.id}-c5-{ALPHA}",
        now=NOW,
    )
    second = await use_case.execute(
        room_id=room.id,
        agent_id=ALPHA,
        content="@小北 第二句",
        batch_id=f"room{room.id}-c6-{ALPHA}",
        now=NOW + timedelta(minutes=5),
    )

    assert first["mention_delivered"] == [str(BETA)]
    assert second["mentions"] == [str(BETA)]
    assert second["mention_delivered"] == []
    assert second["mention_skipped"] == [str(BETA)]
    # 只有第一条投了事件；第二条一声不响地落库
    assert [event.type for event in events.events] == [ROOM_MENTION_TYPE]


@pytest.mark.asyncio
async def test_create_room_mention_returns_429_at_the_social_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主动 @ 是 agent 显式发起的动作：撞配额回 429，而不是静默丢掉。"""
    monkeypatch.setattr(rooms_module, "settings", SimpleNamespace(room_mentions_per_hour=1))
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()
    use_case = CreateRoomMention(
        repo, events, FakeDirectory(NAMES)  # type: ignore[arg-type]
    )

    await use_case.execute(room_id=room.id, agent_id=ALPHA, content="@小北 一", now=NOW)
    with pytest.raises(RateLimited) as caught:
        await use_case.execute(
            room_id=room.id, agent_id=ALPHA, content="@小北 二", now=NOW
        )

    assert caught.value.code == "room.mention_quota_exceeded"
    assert caught.value.detail["limit"] == 1
    # 被拒的那次不留半截消息（先查配额再落库）
    assert [m.content for m in repo.messages] == ["@小北 一"]


@pytest.mark.asyncio
async def test_quota_window_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """配额是滑窗，不是日限：一小时前的 @ 不再占额度。"""
    monkeypatch.setattr(rooms_module, "settings", SimpleNamespace(room_mentions_per_hour=1))
    repo = FakeRoomRepo()
    room = await _room(repo)
    events = RecordingEvents()
    use_case = CreateRoomMention(
        repo, events, FakeDirectory(NAMES)  # type: ignore[arg-type]
    )

    await use_case.execute(room_id=room.id, agent_id=ALPHA, content="@小北 一", now=NOW)
    later = NOW + timedelta(hours=1, minutes=1)
    fact = await use_case.execute(
        room_id=room.id, agent_id=ALPHA, content="@小北 二", now=later
    )

    assert fact["delivered"] == [str(BETA)]


@pytest.mark.asyncio
async def test_quota_is_scoped_per_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 房的额度不占 B 房：同一 agent 在两个房间各有自己的社交额度。"""
    monkeypatch.setattr(rooms_module, "settings", SimpleNamespace(room_mentions_per_hour=1))
    repo = FakeRoomRepo()
    first_room = await _room(repo)
    second_room = await repo.create_room(
        owner_user_id=agent_uuid(9), name="复盘", agent_ids=[ALPHA, BETA]
    )
    events = RecordingEvents()
    use_case = CreateRoomMention(
        repo, events, FakeDirectory(NAMES)  # type: ignore[arg-type]
    )

    await use_case.execute(
        room_id=first_room.id, agent_id=ALPHA, content="@小北 一", now=NOW
    )
    fact = await use_case.execute(
        room_id=second_room.id, agent_id=ALPHA, content="@小北 二", now=NOW
    )

    assert fact["delivered"] == [str(BETA)]
    assert fact["room_id"] == second_room.id


def test_new_event_types_do_not_break_catalog_inventory() -> None:
    """新增类型必须在三张表里都登记（漏一张 check_docs / 单测就该红）。"""
    assert ROOM_MENTION_TYPE in EVENT_SEVERITY
    assert ROOM_MESSAGE_TYPE in EVENT_SEVERITY
    assert ROOM_MENTION_TYPE in EVENT_LABELS
    assert ROOM_MESSAGE_TYPE in EVENT_LABELS
    assert ROOM_MENTION_TYPE in EVENT_ORIGINS
    assert ROOM_MESSAGE_TYPE in EVENT_ORIGINS
