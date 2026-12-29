"""单聊（DM）撤回：item 130 的权限矩阵与审计字段。

单聊没有房间表，消息直接挂在 `chat_message` 上（`agent_id` 就是会话对象）。所以
归属判定是「消息属于这个 agent」+「这个 agent 归不归当前用户」：

| 谁              | 撤谁的                    | 房间 | 窗口    |
|-----------------|---------------------------|------|---------|
| agent(自己)     | 自己发的(role='agent')    | 单聊 | 2 分钟  |
| owner           | 自己名下 agent 发的       | 单聊 | 2 分钟  |
| owner           | 自己发的(role='user')     | 单聊 | 2 分钟  |
| 别人/别人 agent | —                         | 单聊 | 404     |
| system          | —                         | 单聊 | 404     |
| 任何人          | 超 2 分钟的               | 单聊 | 400     |
| 任何人          | 已撤回的                  | 单聊 | 幂等成功 |

正文一律保留：撤回是读侧不显示，审计要能查原文。

`test_rooms.py` 覆盖群聊那半张矩阵。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.agent.application.chat import ChatRecallExpired, RecallDirectMessage
from app.agent.domain.models import ChatMessage, ChatRole, RecallActor
from app.shared.kernel.errors import DomainError, NotFound

NOW = datetime(2026, 11, 24, 10, 0, 0, tzinfo=UTC)

OWNER = RecallActor(user_id=7, owned_agent_ids=frozenset({1}))
AGENT_ONE = RecallActor(agent_id=1)


class FakeChatRepo:
    """内存版单聊仓储：只实现撤回用例用到的两个方法。"""

    def __init__(self) -> None:
        self.messages: list[ChatMessage] = []
        #: 撤回时要软取消的未派发队列项（message_id -> item ids），由用例预置。
        self.queued_item_ids: dict[int, list[int]] = {}
        #: 记录取消/撤回调用顺序，证明 P2-1「先取消队列项，再标记撤回」。
        self.calls: list[str] = []
        self._seq = 0

    def add(self, *, agent_id: int, role: ChatRole, content: str) -> ChatMessage:
        self._seq += 1
        message = ChatMessage(
            id=self._seq,
            agent_id=agent_id,
            role=role,
            content=content,
            created_at=NOW,
        )
        self.messages.append(message)
        return message

    def get(self, message_id: int) -> ChatMessage | None:
        return next((m for m in self.messages if m.id == message_id), None)

    async def get_chat_message(self, message_id: int) -> ChatMessage | None:
        return self.get(message_id)

    async def recall_chat_message(
        self,
        *,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        self.calls.append("recall_chat_message")
        self.messages = [
            replace(
                m, recalled_at=at, recalled_by=recalled_by, recalled_reason=recalled_reason
            )
            if m.id == message_id
            else m
            for m in self.messages
        ]

    async def cancel_undispatched_chat_queue_items(
        self, *, message_id: int, at: datetime
    ) -> list[int]:
        self.calls.append("cancel_undispatched_chat_queue_items")
        # 与真库同口径：软取消只生效一次，重复撤回返回空（幂等不再重复报告）。
        return self.queued_item_ids.pop(message_id, [])


@pytest.mark.asyncio
async def test_agent_recalls_own_direct_message() -> None:
    repo = FakeChatRepo()
    message = repo.add(agent_id=1, role=ChatRole.AGENT, content="我看错了")
    fact = await RecallDirectMessage(repo).execute(
        message_id=message.id, actor=AGENT_ONE, now=NOW + timedelta(seconds=30)
    )
    assert fact["recalled_at"] is not None
    stored = repo.get(message.id)
    assert stored.recalled_by == "agent:1"
    # 正文保留：审计查得到原文，撤回只影响读侧
    assert stored.content == "我看错了"


@pytest.mark.asyncio
async def test_owner_recalls_agent_message_and_own_message() -> None:
    repo = FakeChatRepo()
    recall = RecallDirectMessage(repo)

    agent_message = repo.add(agent_id=1, role=ChatRole.AGENT, content="买了银行")
    fact = await recall.execute(
        message_id=agent_message.id, actor=OWNER, now=NOW + timedelta(seconds=30)
    )
    assert fact["recalled_at"] is not None
    assert repo.get(agent_message.id).recalled_by == "human:7"

    mine = repo.add(agent_id=1, role=ChatRole.USER, content="指令发错了")
    fact = await recall.execute(
        message_id=mine.id, actor=OWNER, now=NOW + timedelta(seconds=30)
    )
    assert fact["recalled_at"] is not None
    assert repo.get(mine.id).recalled_by == "human:7"


@pytest.mark.asyncio
async def test_agent_cannot_recall_owner_message_or_other_agents() -> None:
    repo = FakeChatRepo()
    recall = RecallDirectMessage(repo)

    owner_message = repo.add(agent_id=1, role=ChatRole.USER, content="买入")
    foreign = repo.add(agent_id=2, role=ChatRole.AGENT, content="别人家的 agent")
    system = repo.add(agent_id=1, role=ChatRole.SYSTEM, content="系统提示")
    for message in (owner_message, foreign, system):
        with pytest.raises(NotFound) as raised:
            await recall.execute(message_id=message.id, actor=AGENT_ONE)
        assert raised.value.code == "chat.message_not_found"


@pytest.mark.asyncio
async def test_owner_cannot_recall_foreign_agents_or_system() -> None:
    repo = FakeChatRepo()
    recall = RecallDirectMessage(repo)

    foreign = repo.add(agent_id=2, role=ChatRole.AGENT, content="不在我名下")
    system = repo.add(agent_id=1, role=ChatRole.SYSTEM, content="系统提示")
    for message in (foreign, system):
        with pytest.raises(NotFound) as raised:
            await recall.execute(message_id=message.id, actor=OWNER)
        assert raised.value.code == "chat.message_not_found"

    # 别的用户也不能撤 agent 1 的
    other_owner = RecallActor(user_id=9, owned_agent_ids=frozenset({2}))
    owned = repo.add(agent_id=1, role=ChatRole.AGENT, content="我说的")
    with pytest.raises(NotFound):
        await recall.execute(message_id=owned.id, actor=other_owner)


@pytest.mark.asyncio
async def test_direct_recall_expired_after_window() -> None:
    repo = FakeChatRepo()
    message = repo.add(agent_id=1, role=ChatRole.AGENT, content="过了两分钟")
    for actor in (OWNER, AGENT_ONE):
        with pytest.raises(DomainError) as raised:
            await RecallDirectMessage(repo).execute(
                message_id=message.id, actor=actor, now=NOW + timedelta(seconds=121)
            )
        assert raised.value.code == "chat.recall_expired"
    assert isinstance(raised.value, ChatRecallExpired)
    assert raised.value.http_status == 400
    assert repo.get(message.id).recalled_at is None


@pytest.mark.asyncio
async def test_direct_recall_is_idempotent_and_keeps_first_actor() -> None:
    repo = FakeChatRepo()
    message = repo.add(agent_id=1, role=ChatRole.AGENT, content="说错了")
    recall = RecallDirectMessage(repo)
    first = await recall.execute(
        message_id=message.id, actor=AGENT_ONE, now=NOW + timedelta(seconds=10)
    )
    again = await recall.execute(
        message_id=message.id, actor=OWNER, now=NOW + timedelta(seconds=30)
    )
    assert again["recalled_at"] == first["recalled_at"]
    assert repo.get(message.id).recalled_by == "agent:1"


@pytest.mark.asyncio
async def test_recall_cancels_undispatched_queue_items_once() -> None:
    """撤回源消息时把还没派发的队列项一并软取消；重复撤回不再报告同一批 id。"""
    repo = FakeChatRepo()
    message = repo.add(agent_id=1, role=ChatRole.USER, content="发错了，别执行")
    repo.queued_item_ids[message.id] = [11, 12]

    assert repo.calls == []
    fact = await RecallDirectMessage(repo).execute(
        message_id=message.id, actor=OWNER, now=NOW + timedelta(seconds=10)
    )
    assert fact["cancelled_queue_item_ids"] == [11, 12]
    # 先取消队列项、再标记撤回（与 EditChatQueueItem.execute() 同一加锁顺序）。
    assert repo.calls == [
        "cancel_undispatched_chat_queue_items",
        "recall_chat_message",
    ]
    again = await RecallDirectMessage(repo).execute(
        message_id=message.id, actor=OWNER, now=NOW + timedelta(seconds=20)
    )
    # 幂等重撤只重复软取消，不再重复标记消息。
    assert repo.calls[-1] == "cancel_undispatched_chat_queue_items"
    assert repo.calls.count("recall_chat_message") == 1

    assert again["recalled_at"] == fact["recalled_at"]
    # 与真库同口径：第二次已经没有可取消的 queued/failed 项
    assert again["cancelled_queue_item_ids"] == []


@pytest.mark.asyncio
async def test_missing_message_is_not_found() -> None:
    with pytest.raises(NotFound):
        await RecallDirectMessage(FakeChatRepo()).execute(message_id=404, actor=OWNER)
