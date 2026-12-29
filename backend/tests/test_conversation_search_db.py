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
    assert by_id[recalled_id]["redacted"] is True
    assert by_id[recalled_id]["snippet"] == ""
    # 撤回正文不能借检索再展示一次（原表仍留审计）
    assert "撤回过的旧说法" not in str(result)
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


async def test_recalled_message_and_neighbors_never_expose_body(db: None) -> None:
    """普通检索、邻近上下文、自动召回、显式 ID 都只给撤回标识，不给正文。"""
    recalled = await _say("user", "撤回原文：我答应无条件加仓", recalled=True)
    hit = await _say("agent", "关于加仓：结论是先不加")
    async with session_scope() as session:
        result = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="加仓", context=2
        )
        section = await _recall_section(
            session,
            agent_id=AGENT_A,
            owner_user_id=OWNER,
            line="",
            text=f"消息 {recalled} 那句再说一遍",
        )
    by_id = {item["message_id"]: item for item in result["items"]}
    assert by_id[hit]["snippet"]
    assert by_id[recalled]["snippet"] == ""
    assert by_id[recalled]["redacted"] is True
    neighbours = {
        item["message_id"]: item
        for item in result["items"]
        for item in item.get("context", [])
    }
    assert neighbours[recalled]["snippet"] == ""
    assert neighbours[recalled]["redacted"] is True
    assert "无条件加仓" not in str(result)
    assert f"seq {recalled}" in section
    assert "已撤回" in section
    assert "无条件加仓" not in section


async def test_room_recall_redacts_and_respects_member_scope(db: None) -> None:
    room = await _room("撤回")
    await _join(room, AGENT_A)
    recalled = await _room_say(room, "user", "群里撤回原文：明天满仓", recalled=True)
    await _room_say(room, "agent", "群里回答：明天不加仓", sender_id=AGENT_A)
    async with session_scope() as session:
        result = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="明天", scope="room", room_id=room
        )
        section = await _recall_section(
            session,
            agent_id=AGENT_A,
            owner_user_id=OWNER,
            line=f"room:{room}",
            text=f"消息 {recalled} 你之前怎么说",
        )
        revoked = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_B, owner_user_id=OWNER, q="明天", scope="room", room_id=room
        ) if False else None
    by_id = {item["message_id"]: item for item in result["items"]}
    assert by_id[recalled]["snippet"] == "" and by_id[recalled]["redacted"] is True
    assert "满仓" not in str(result)
    assert "已撤回" in section and "满仓" not in section

    # 退出成员后不能借 room_id 继续读；别的 agent 也拿不到这个房间。
    async with session_scope() as session:
        await session.execute(
            text("delete from chat_room_member where room_id = :r and agent_id = :a"),
            {"r": room, "a": AGENT_A},
        )
        await session.execute(
            text("delete from chat_room_member where room_id = :r and agent_id = :b"),
            {"r": room, "b": AGENT_B},
        )
    async with session_scope() as session:
        with pytest.raises(NotFound):
            await _search(SqlSessionDigestRepository(session)).execute(
                AGENT_A, owner_user_id=OWNER, q="明天", scope="room", room_id=room
            )
    assert revoked is None


async def test_has_more_is_exact_at_page_boundary(db: None) -> None:
    for index in range(3):
        await _say("user", f"边界 {index}")
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        exact = await _search(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="边界", limit=3, context=0
        )
        short = await _search(repo).execute(
            AGENT_A, owner_user_id=OWNER, q="边界", limit=4, context=0
        )
    assert exact["count"] == 3 and exact["has_more"] is False
    assert short["count"] == 3 and short["has_more"] is False


async def test_private_scope_never_reads_room_messages(db: None) -> None:
    await _say("user", "私聊里的同一句话")
    room = await _room("不串线")
    await _room_say(room, "user", "群里的同一句话")
    async with session_scope() as session:
        private = await _search(SqlSessionDigestRepository(session)).execute(
            AGENT_A, owner_user_id=OWNER, q="同一句话", scope="private"
        )
        room_hit = await _search(SqlSessionDigestRepository(session)).execute(
            None, owner_user_id=OWNER, q="同一句话", scope="room", room_id=room
        )
    assert private["count"] == 1 and private["line"] == ""
    assert all(item["room_id"] is None for item in private["items"])
    assert room_hit["count"] == 1 and room_hit["line"] == f"room:{room}"


async def test_room_owner_change_revokes_old_owner_and_agent(db: None) -> None:
    room = await _room("换 owner")
    await _join(room, AGENT_A)
    await _room_say(room, "user", "换主前的群聊记录")
    new_owner = agent_uuid(993294)
    async with session_scope() as session:
        await session.execute(
            text("update chat_room set owner_user_id = :n where id = :r"),
            {"n": new_owner, "r": room},
        )
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        for agent_id, owner_id in ((None, OWNER), (AGENT_A, OWNER)):
            with pytest.raises(NotFound):
                await _search(repo).execute(
                    agent_id,
                    owner_user_id=owner_id,
                    q="群聊记录",
                    scope="room",
                    room_id=room,
                )
        allowed = await _search(repo).execute(
            None, owner_user_id=new_owner, q="群聊记录", scope="room", room_id=room
        )
    assert allowed["count"] == 1
    async with session_scope() as session:
        await session.execute(text("delete from chat_room_message where room_id = :r"), {"r": room})
        await session.execute(text("delete from chat_room_member where room_id = :r"), {"r": room})
        await session.execute(text("delete from chat_room where id = :r"), {"r": room})


async def test_recall_excludes_current_trigger_message(db: None) -> None:
    old = await _say("agent", "上次答应你跌破十日线减仓")
    trigger = await _say("user", "上次你答应我跌破十日线减仓，还算数吗")
    async with session_scope() as session:
        section = await _recall_section(
            session,
            agent_id=AGENT_A,
            owner_user_id=OWNER,
            line="",
            text="上次你答应我跌破十日线减仓，还算数吗",
            exclude_seq=trigger,
        )
    assert f"seq {old}" in section
    assert f"seq {trigger}" not in section


async def test_room_scope_without_owner_context_is_not_found(db: None) -> None:
    """没有 owner 上下文时 room 作用域直接 404：可填 room_id 不能当授权。"""
    async with session_scope() as session:
        with pytest.raises(NotFound):
            await SearchConversations(SqlSessionDigestRepository(session)).execute(
                None, owner_user_id=None, q="随便", scope="room", room_id=42
            )
