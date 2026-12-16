"""原话检索真库契约：可见范围、角色过滤、撤回标记、房间越权、分页与片段边界。

设计 §9：只查「调用方本来能看见的那条线」，中文用 PG 子串匹配，不引向量。
真库才能验证 ILIKE 转义、房间成员 join、跨 agent 不串；库连不上整文件 skip。
"""
from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application import conversation_search as search_module
from app.agent.application.conversation_search import SearchConversations
from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.application.prompt_snapshot import _recall_section
from app.agent.application.session_digest import EnqueueSessionDigest, RunSessionDigests
from app.agent.infrastructure import session_digest_repository as repo_module
from app.agent.infrastructure.models import ChatMessage as ChatRow
from app.agent.infrastructure.models import ChatRoom as RoomRow
from app.agent.infrastructure.models import ChatRoomMember as MemberRow
from app.agent.infrastructure.models import ChatRoomMessage as RoomMessageRow
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_cn
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
AGENT_A = agent_uuid(993291)
AGENT_B = agent_uuid(993292)
OWNER = agent_uuid(993290)


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "delete from chat_room_message where room_id in "
                "(select id from chat_room where owner_user_id = :o)"
            ),
            {"o": OWNER},
        )
        await session.execute(
            text(
                "delete from chat_room_member where room_id in "
                "(select id from chat_room where owner_user_id = :o)"
            ),
            {"o": OWNER},
        )
        await session.execute(text("delete from chat_room where owner_user_id = :o"), {"o": OWNER})
        for agent_id in (AGENT_A, AGENT_B):
            await session.execute(
                text("delete from agent_session_digest_item where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from agent_session_digest where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from agent_memory_file where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from chat_message where agent_id = :a"), {"a": agent_id}
            )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"原话检索真库契约需要 Postgres：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _say(role: str, content: str, *, agent_id=AGENT_A, recalled: bool = False) -> int:
    async with session_scope() as session:
        row = ChatRow(agent_id=agent_id, role=role, content=content)
        if recalled:
            row.recalled_at = now_cn()
        session.add(row)
        await session.flush()
        return row.id


async def _room(name: str = "早盘") -> int:
    async with session_scope() as session:
        row = RoomRow(owner_user_id=OWNER, name=name, kind="group")
        session.add(row)
        await session.flush()
        return row.id


async def _join(room_id: int, agent_id: UUID) -> None:
    async with session_scope() as session:
        session.add(MemberRow(room_id=room_id, agent_id=agent_id, role="agent"))


async def _room_say(room_id: int, sender_type: str, content: str, sender_id=None, recalled=False):
    async with session_scope() as session:
        row = RoomMessageRow(
            room_id=room_id, sender_type=sender_type, sender_id=sender_id, content=content
        )
        if recalled:
            row.recalled_at = now_cn()
        session.add(row)
        await session.flush()
        return row.id


def _search(repo) -> SearchConversations:
    return SearchConversations(repo)


async def test_private_search_returns_both_roles_but_not_system(db: None) -> None:
    user_id = await _say(
        "user",
        "前面还说别的。" * 40 + "上次说好跌破 10 日线就减仓，明天提醒我" + "后面还有别的话。" * 40,
    )
    agent_id = await _say("agent", "结论：跌破 10 日线减仓一半，明天盘前提醒")
    recalled_id = await _say("agent", "撤回过的旧说法：跌破 10 日线再说", recalled=True)
    await _say("system", "跌破 10 日线 —— 系统心跳，不该被检索")

    async with session_scope() as session:
        result = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="跌破 10 日线", scope="private"
        )

    ids = [item["message_id"] for item in result["items"]]
    assert user_id in ids and agent_id in ids
    assert all(item["role"] in {"user", "agent"} for item in result["items"])
    assert "系统心跳" not in str(result["items"])
    assert result["line"] == ""
    assert result["note"].startswith("只含你本来可见")

    by_id = {item["message_id"]: item for item in result["items"]}
    assert by_id[user_id]["role"] == "user"
    assert by_id[agent_id]["role"] == "agent"
    assert by_id[recalled_id]["recalled"] is True
    # 只返回片段：正文比查询长得多时也不返回整段
    assert len(by_id[user_id]["snippet"]) <= 170
    snip = by_id[user_id]["snippet"]
    assert snip.startswith("…") and snip.endswith("…")
    assert len(snip) <= 170
    # 上下文条数有界，且默认 1 条前后
    assert by_id[user_id]["context_count"] >= 1


async def test_private_search_is_scoped_to_one_agent(db: None) -> None:
    await _say("user", "A 的私有承诺", agent_id=AGENT_A)
    await _say("user", "B 的私有承诺", agent_id=AGENT_B)

    async with session_scope() as session:
        result = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="私有承诺", scope="private"
        )
    assert result["count"] == 1
    assert result["items"][0]["snippet"].startswith("A 的私有承诺")


async def test_filters_pagination_and_limits(db: None) -> None:
    for index in range(3):
        await _say("user", f"第 {index} 条关于银行的问题")
        await _say("agent", f"第 {index} 条关于银行的回答")

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        page1 = await _search(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="银行", limit=2, context=0
        )
        page2 = await _search(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="银行", limit=2, offset=2, context=0
        )
        only_user = await _search(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="银行", role="user", context=0
        )
        future = await _search(repo).execute(
            AGENT_A,
            owner_user_id=OWNER,
            q="银行",
            since=now_cn() + timedelta(days=1),
            context=0,
        )

    assert page1["count"] == 2 and page1["has_more"] is True
    assert page2["count"] == 2
    assert {i["message_id"] for i in page1["items"]}.isdisjoint(
        {i["message_id"] for i in page2["items"]}
    )
    assert only_user["count"] == 3
    assert all(item["role"] == "user" for item in only_user["items"])
    assert future["count"] == 0
    # 时间倒序
    ids = [item["message_id"] for item in page1["items"]]
    assert ids == sorted(ids, reverse=True)


async def test_invalid_arguments_are_rejected(db: None) -> None:
    async with session_scope() as session:
        search = _search(SqlSessionDigestRepository(session))
        for kwargs in (
            {"q": "  "},
            {"q": "x" * 201},
            {"q": "银行", "scope": "public"},
            {"q": "银行", "role": "system"},
            {"q": "银行", "limit": 0},
            {"q": "银行", "limit": 51},
            {"q": "银行", "offset": -1},
            {"q": "银行", "scope": "private", "room_id": 1},
        ):
            with pytest.raises(InvalidArgument):
                await search.execute(AGENT_A, owner_user_id=OWNER, **kwargs)


async def test_room_search_requires_membership_and_owner(db: None) -> None:
    room = await _room()
    await _join(room, AGENT_A)
    await _room_say(room, "user", "群里说的银行跌破支撑")
    await _room_say(room, "agent", "群里的回复：先看量能", sender_id=AGENT_A)
    await _room_say(room, "system", "群系统提示")

    async with session_scope() as session:
        result = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="银行", scope="room", room_id=room
        )
    assert result["count"] == 1
    assert result["items"][0]["role"] == "user"
    assert result["items"][0]["room_id"] == room
    assert result["line"] == f"room:{room}"

    # 非成员 agent：404，不泄露房间是否存在
    async with session_scope() as session:
        with pytest.raises(NotFound):
            await _search(SqlSessionDigestRepository(session)).execute(
                AGENT_B, owner_user_id=OWNER, q="银行", scope="room", room_id=room
            )
    # 别的 owner 用自己的 owner 身份也查不到
    async with session_scope() as session:
        with pytest.raises(NotFound):
            await _search(SqlSessionDigestRepository(session)).execute(
                AGENT_A, owner_user_id=agent_uuid(993293), q="银行", scope="room", room_id=room
            )
    # 缺 room_id 直接拒绝（不默认落到私聊）
    async with session_scope() as session:
        with pytest.raises(InvalidArgument):
            await _search(SqlSessionDigestRepository(session)).execute(
                AGENT_A, owner_user_id=OWNER, q="银行", scope="room"
            )
    # line 与 room_id 不一致：拒绝伪造
    async with session_scope() as session:
        with pytest.raises(InvalidArgument):
            await _search(SqlSessionDigestRepository(session)).execute(
                AGENT_A, owner_user_id=OWNER, q="银行", scope="room", room_id=room, line="room:999"
            )


async def test_owner_can_search_own_room_but_not_other_rooms(db: None) -> None:
    room = await _room()
    await _join(room, AGENT_A)
    await _room_say(room, "user", "房主自己的群聊记录")

    async with session_scope() as session:
        own = await _search(SqlSessionDigestRepository(session)).execute(
            None, owner_user_id=OWNER, q="群聊记录", scope="room", room_id=room
        )
        with pytest.raises(NotFound):
            await _search(SqlSessionDigestRepository(session)).execute(
                None,
                owner_user_id=agent_uuid(993293),
                q="群聊记录",
                scope="room",
                room_id=room,
            )
    assert own["count"] == 1


async def test_rotation_digest_then_new_session_can_recall_both_sides(db: None) -> None:
    """端到端：切会话登记 → 后台 worker 实际消费 → 新会话按原话查到双方原文。

    同时锁三件事：旧区间不重播（重跑 due=0）、摘要不进默认主题检索、无向量依赖。
    """
    first = await _say("user", "上次你答应我跌破 10 日线就减仓")
    reply = await _say("agent", "对，跌破 10 日线减半，明天盘前提醒你")

    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=AGENT_A, line="", cutoff_seq=reply
        )
    stats = await RunSessionDigests(SqlSessionDigestRepository).execute()
    assert stats["written"] == 1

    # 新会话（同一 agent 的新一轮）按原话检索：双方可见最终答复都在
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        found = await SearchConversations(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="跌破 10 日线", context=1
        )
        digest_files = await SqlAgentRepository(session).list_memory_files(AGENT_A)
        topic_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            AGENT_A, q="跌破", source="topic"
        )
        session_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            AGENT_A, q="跌破", source="session"
        )

    assert {first, reply} <= {item["message_id"] for item in found["items"]}
    assert {item["role"] for item in found["items"]} >= {"user", "agent"}
    assert found["items"][0]["context"]  # 能顺着邻近上下文核对
    assert any(row.path.startswith("memory/session/") for row in digest_files)
    assert topic_hits["count"] == 0
    assert session_hits["count"] >= 1

    # 重投/重启不重播旧区间
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=AGENT_A, line="", cutoff_seq=reply
        )
    assert (await RunSessionDigests(SqlSessionDigestRepository).execute())["due"] == 0
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(AGENT_A, limit=10)
    assert len(items) == 1

    # 文件优先：检索/摘要链路不依赖向量或 Embedding
    source = inspect.getsource(search_module) + inspect.getsource(repo_module)
    imports = [
        line for line in source.splitlines() if line.startswith(("import ", "from "))
    ]
    assert all("embedding" not in line.lower() for line in imports)
    assert all("pgvector" not in line.lower() for line in imports)


async def test_recall_section_resolves_explicit_room_message_id(db: None) -> None:
    """房间里显式引用 #id 也要直取，且只有 owner+成员能拿到；换 Agent 不能偷看。"""
    room = await _room("显式引用")
    await _join(room, AGENT_A)
    mid = await _room_say(
        room, "agent", "我之前说过：不碰连板高位股", sender_id=AGENT_A
    )
    async with session_scope() as session:
        section = await _recall_section(
            session,
            agent_id=AGENT_A,
            owner_user_id=OWNER,
            line=f"room:{room}",
            text=f"你 # {mid} 说过什么",
        )
        foreign = await SqlSessionDigestRepository(session).find_room_message(
            agent_id=AGENT_B,
            owner_user_id=OWNER,
            room_id=room,
            message_id=mid,
        )
    assert "不碰连板高位股" in section
    assert f"seq {mid}" in section
    assert "历史材料" in section
    assert foreign is None
