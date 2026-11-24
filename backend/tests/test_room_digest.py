"""群聊免 @ 摘要（item 111 / S4a）：回复模式、`room.digest` 合并、显式 skip、防循环。

本片不碰 mention 模式的任何行为（那是历史契约），只验证新增的 `digest` 分支：

- `reply_mode` 默认 `mention`，只有房主显式切 `digest` 才免 @；
- `@all` 在 digest 房里降级成摘要（P2），不再是 8 条 P0；
- 每 agent 每房间每 10 分钟最多 1 条摘要（滑窗 + 桶化 dedupe_key 两层）；
- agent 的回复零事件 → A↔B 循环没有起点；
- `room_noop` 只落审计、不投事件 → 跳过本身不再触发下一轮。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agent.application.rooms import (
    DIGEST_WINDOW_SECONDS,
    ROOM_DIGEST_TYPE,
    AppendRoomAgentReply,
    AppendRoomNoop,
    ReplyModeInvalid,
    SendRoomMessage,
    SetRoomReplyMode,
    digest_window,
    is_all_mention,
    room_digest_batch_id,
)
from app.agent.domain.models import REPLY_MODE_DIGEST, REPLY_MODE_MENTION
from app.shared.kernel.errors import NotFound
from tests.test_rooms import FakeEvents, FakeRoomRepo


async def test_room_reply_mode_defaults_to_mention() -> None:
    """默认 mention：升级瞬间存量房间的唤醒行为逐字不变。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    assert room.reply_mode == REPLY_MODE_MENTION
    assert room.to_payload()["reply_mode"] == REPLY_MODE_MENTION


async def test_set_room_reply_mode_switches_and_rejects_unknown() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    fact = await SetRoomReplyMode(repo).execute(
        room_id=room.id, owner_user_id=7, reply_mode=REPLY_MODE_DIGEST
    )
    assert fact["reply_mode"] == REPLY_MODE_DIGEST
    with pytest.raises(ReplyModeInvalid):
        await SetRoomReplyMode(repo).execute(
            room_id=room.id, owner_user_id=7, reply_mode="off"
        )
    with pytest.raises(NotFound):
        # 别人的房间：不拿 id 探
        await SetRoomReplyMode(repo).execute(
            room_id=room.id, owner_user_id=8, reply_mode=REPLY_MODE_DIGEST
        )


def test_is_all_mention_matches_parse_mentions_aliases() -> None:
    assert is_all_mention("@all 开会")
    assert is_all_mention("@所有人 开会")
    assert not is_all_mention("@阿戊 开会")
    assert not is_all_mention("all in")


async def test_mention_mode_all_mention_still_wakes_every_member() -> None:
    """mention 模式是历史行为：@all = 每个成员一条 P0，一条不少。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1, 2, 3])
    fact = await SendRoomMessage(repo, events).execute(
        room_id=room.id, owner_user_id=7, user_id=7, content="@all 开会"
    )
    assert fact["targets"] == [1, 2, 3]
    assert [e.type for e in events.events] == ["human.directive"] * 3
    assert fact["woken_agents"] == [1, 2, 3]


async def test_digest_mode_degrades_all_mention_to_one_digest_per_member() -> None:
    """`@all` 在 digest 房里不再产生 8 条 P0，退化成 8 条 P2 摘要（预算可拦）。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    members = list(range(1, 9))
    room = await repo.create_room(
        owner_user_id=7, name="八人房", agent_ids=members, reply_mode=REPLY_MODE_DIGEST
    )
    fact = await SendRoomMessage(repo, events).execute(
        room_id=room.id, owner_user_id=7, user_id=7, content="@all 开盘了"
    )
    assert fact["targets"] == members  # 消息本身仍记录 @ 了谁
    assert [e.type for e in events.events] == [ROOM_DIGEST_TYPE] * 8
    assert not any(e.type == "human.directive" for e in events.events)
    assert fact["woken_agents"] == members
    first = events.events[0]
    assert first.subject_type == "room"
    assert first.subject_id == str(room.id)
    assert first.payload["target_agent_id"] == 1
    assert first.payload["room_id"] == room.id
    assert first.payload["reply_expectation"] == "reply_or_noop"
    assert first.payload["batch_id"] == room_digest_batch_id(
        room.id, 1, digest_window(datetime.now(UTC))
    )
    assert first.payload["summary"].startswith("1 条新消息")


async def test_digest_mode_explicit_single_mention_stays_p0() -> None:
    """显式 @ 单人仍是 P0 立即唤醒；其余成员才走摘要。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(
        owner_user_id=7, name="八人房", agent_ids=[1, 2, 3], reply_mode=REPLY_MODE_DIGEST
    )
    fact = await SendRoomMessage(repo, events).execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="@阿戊 今天怎么看银行？",
        agent_names={1: "阿戊", 2: "小北", 3: "老陈"},
    )
    types = [e.type for e in events.events]
    assert types.count("human.directive") == 1
    assert types.count(ROOM_DIGEST_TYPE) == 2
    assert events.events[0].subject_id == "1"
    assert fact["woken_agents"] == [1, 2, 3]


async def test_digest_coalesces_to_one_wake_per_agent_per_window() -> None:
    """10 条消息 → 每 agent 最多 1 次唤醒（done-means 的硬指标）。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(
        owner_user_id=7, name="刷屏房", agent_ids=[1, 2, 3], reply_mode=REPLY_MODE_DIGEST
    )
    send = SendRoomMessage(repo, events)
    woken: set[int] = set()
    for i in range(10):
        fact = await send.execute(
            room_id=room.id, owner_user_id=7, user_id=7, content=f"第 {i} 条"
        )
        woken.update(fact["woken_agents"])
    assert [e.type for e in events.events] == [ROOM_DIGEST_TYPE] * 3
    assert woken == {1, 2, 3}
    # 落库的消息一条不少（摘要是唤醒的合并，不是消息的合并）
    assert len(repo.messages) == 10


def test_digest_batch_id_is_stable_within_window() -> None:
    # epoch 对齐：10:00 是 10 分钟桶的起点，+599 秒仍在同一个桶里
    moment = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    later = moment + timedelta(seconds=DIGEST_WINDOW_SECONDS - 1)
    assert digest_window(moment) == digest_window(later)
    assert room_digest_batch_id(5, 2, digest_window(moment)) == room_digest_batch_id(
        5, 2, digest_window(later)
    )
    assert room_digest_batch_id(
        5, 2, digest_window(moment)
    ) != room_digest_batch_id(5, 3, digest_window(moment))


async def test_agent_reply_never_publishes_events() -> None:
    """防 A↔B 循环的根：agent 的回复零事件，所以永远进不了触发条件。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(
        owner_user_id=7, name="八人房", agent_ids=[1, 2], reply_mode=REPLY_MODE_DIGEST
    )
    await AppendRoomAgentReply(repo).execute(
        room_id=room.id, agent_id=1, content="我看多", batch_id="room1-digest1-1"
    )
    assert events.events == []
    assert repo.rooms[room.id].last_message_preview == "我看多"


async def test_room_noop_skips_without_publishing() -> None:
    """显式 skip：可审计，但不投事件——跳过本身不再触发下一轮。"""
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(
        owner_user_id=7, name="八人房", agent_ids=[1], reply_mode=REPLY_MODE_DIGEST
    )
    fact = await AppendRoomNoop(repo).execute(
        room_id=room.id, agent_id=1, reason="与我无关"
    )
    assert fact["skipped"] is True
    assert fact["reason"] == "与我无关"
    assert events.events == []
    with pytest.raises(NotFound):
        await AppendRoomNoop(repo).execute(room_id=room.id, agent_id=9)


async def test_digest_soak_100_messages_eight_agents(capsys) -> None:
    """100 条消息 soak：唤醒数 / 事件数 / token 估算都要有实测数字。

    口径：8 人 digest 房连发 100 条 `@all`；对照 mention 房同样 100 条 `@all` 的 P0 条数。
    """
    members = list(range(1, 9))
    # 1) digest 房
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(
        owner_user_id=7, name="soak", agent_ids=members, reply_mode=REPLY_MODE_DIGEST
    )
    send = SendRoomMessage(repo, events)
    woken: set[int] = set()
    for i in range(100):
        fact = await send.execute(
            room_id=room.id, owner_user_id=7, user_id=7, content=f"@all 第 {i} 条"
        )
        woken.update(fact["woken_agents"])
    digest_events = len(events.events)
    digest_wakes = len(woken)
    digest_chars = sum(len(str(e.payload)) for e in events.events)

    # 2) mention 房（对照）
    repo2 = FakeRoomRepo()
    events2 = FakeEvents()
    room2 = await repo2.create_room(owner_user_id=7, name="soak2", agent_ids=members)
    send2 = SendRoomMessage(repo2, events2)
    woken2: set[int] = set()
    for i in range(100):
        fact2 = await send2.execute(
            room_id=room2.id, owner_user_id=7, user_id=7, content=f"@all 第 {i} 条"
        )
        woken2.update(fact2["woken_agents"])

    print(
        f"[soak] digest: 事件 {digest_events} 条 / 唤醒 {digest_wakes} 个 agent / "
        f"payload 合计 {digest_chars} 字符（估算 ~{digest_chars // 2} tokens）"
    )
    print(f"[soak] mention @all 对照: 事件 {len(events2.events)} 条（P0 全放行）")

    # 每 agent 每 10 分钟最多 1 条：100 条消息只换来 8 次唤醒 = 8 个事件
    assert digest_events == len(members)
    assert digest_wakes == len(members)
    assert len(events2.events) == 100 * len(members)
    # token 估算：摘要只带 5 条 × 40 字，远小于 8 个 full 会话
    assert digest_chars < 100 * len(members) * 200
