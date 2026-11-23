"""DM 未读 / 已读游标测试（`docs/chat-ui.md` §2.2）：未读口径、游标只前进、越权 404。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.agent.application.chat import ListDmInbox, MarkDmRead
from app.agent.domain.models import ChatMessage, ChatRole
from app.shared.kernel.errors import NotFound

NOW = datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)


class FakeChatRepo:
    """内存版 AgentRepositoryPort 的 DM 部分：与 SQL 实现同口径（role + 游标）。"""

    def __init__(self) -> None:
        self.messages: list[ChatMessage] = []
        self.cursors: dict[tuple[int, int], int] = {}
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

    async def latest_chat_messages(
        self, *, agent_ids: list[int]
    ) -> dict[int, ChatMessage]:
        out: dict[int, ChatMessage] = {}
        for message in self.messages:
            if message.agent_id in agent_ids:
                out[message.agent_id] = message
        return out

    async def unread_dm_counts(
        self, *, principal_id: int, agent_ids: list[int]
    ) -> dict[int, int]:
        out: dict[int, int] = {}
        for agent_id in agent_ids:
            cursor = self.cursors.get((principal_id, agent_id), 0)
            out[agent_id] = sum(
                1
                for message in self.messages
                if message.agent_id == agent_id
                and message.role is ChatRole.AGENT
                and message.id > cursor
            )
        return out

    async def set_dm_read_cursor(
        self, *, principal_id: int, agent_id: int, last_read_id: int
    ) -> int:
        key = (principal_id, agent_id)
        cursor = max(int(last_read_id), self.cursors.get(key, 0))
        self.cursors[key] = cursor
        return cursor


@pytest.mark.asyncio
async def test_no_cursor_counts_all_agent_messages_as_unread() -> None:
    repo = FakeChatRepo()
    repo.add(agent_id=1, role=ChatRole.AGENT, content="我看好银行")
    repo.add(agent_id=1, role=ChatRole.AGENT, content="也在看券商")
    repo.add(agent_id=1, role=ChatRole.USER, content="收到")  # 自己发的不算未读
    repo.add(agent_id=2, role=ChatRole.AGENT, content="早盘提示")

    fact = await ListDmInbox(repo).execute(principal_id=7, agent_ids=[1, 2])

    by_agent = {item["agent_id"]: item for item in fact["items"]}
    assert by_agent[1]["unread"] == 2
    assert by_agent[2]["unread"] == 1
    assert fact["total_unread"] == 3
    assert by_agent[1]["last_message"]["content"] == "收到"
    assert by_agent[1]["last_message"]["role"] == "user"


@pytest.mark.asyncio
async def test_mark_dm_read_clears_unread_and_is_idempotent() -> None:
    repo = FakeChatRepo()
    first = repo.add(agent_id=1, role=ChatRole.AGENT, content="第一条")
    repo.add(agent_id=1, role=ChatRole.AGENT, content="第二条")
    read = MarkDmRead(repo)

    fact = await read.execute(
        principal_id=7, agent_id=1, last_read_id=first.id, allowed_agent_ids={1}
    )
    assert fact == {"agent_id": 1, "last_read_id": first.id, "unread": 0}

    # 还剩一条没读
    inbox = await ListDmInbox(repo).execute(principal_id=7, agent_ids=[1])
    assert inbox["items"][0]["unread"] == 1

    latest = repo.messages[-1].id
    await read.execute(
        principal_id=7, agent_id=1, last_read_id=latest, allowed_agent_ids={1}
    )
    inbox = await ListDmInbox(repo).execute(principal_id=7, agent_ids=[1])
    assert inbox["items"][0]["unread"] == 0
    assert inbox["total_unread"] == 0

    # 重复调用幂等
    again = await read.execute(
        principal_id=7, agent_id=1, last_read_id=latest, allowed_agent_ids={1}
    )
    assert again["last_read_id"] == latest


@pytest.mark.asyncio
async def test_mark_dm_read_never_moves_cursor_backwards() -> None:
    repo = FakeChatRepo()
    first = repo.add(agent_id=1, role=ChatRole.AGENT, content="第一条")
    second = repo.add(agent_id=1, role=ChatRole.AGENT, content="第二条")
    read = MarkDmRead(repo)

    await read.execute(
        principal_id=7, agent_id=1, last_read_id=second.id, allowed_agent_ids={1}
    )
    # 更小的 id 不会把游标退回去
    fact = await read.execute(
        principal_id=7, agent_id=1, last_read_id=first.id, allowed_agent_ids={1}
    )
    assert fact["last_read_id"] == second.id
    # 未读仍为 0（游标停在最新）
    inbox = await ListDmInbox(repo).execute(principal_id=7, agent_ids=[1])
    assert inbox["items"][0]["unread"] == 0


@pytest.mark.asyncio
async def test_mark_dm_read_rejects_foreign_agent() -> None:
    repo = FakeChatRepo()
    with pytest.raises(NotFound) as raised:
        await MarkDmRead(repo).execute(
            principal_id=7, agent_id=9, last_read_id=1, allowed_agent_ids={1, 2}
        )
    assert raised.value.code == "agent.not_found"
    # 越权不落游标
    assert repo.cursors == {}


@pytest.mark.asyncio
async def test_inbox_empty_when_no_agents() -> None:
    fact = await ListDmInbox(FakeChatRepo()).execute(principal_id=7, agent_ids=[])
    assert fact == {"items": [], "count": 0, "total_unread": 0}
