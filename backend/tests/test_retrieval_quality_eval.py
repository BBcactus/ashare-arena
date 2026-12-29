"""跨会话检索质量评测（item 621 · 固定中文问题集，可重复执行）。

用一组**不含真实用户数据**的固定中文交易问法与小型语料，量化 `memory_search`
与 `session_search` 的 top-k 命中率、漏召回、误召回、时延与权限隔离：

- 同义改写 / 口语变体（「情绪好」「赚钱效应」「连板高度」「空间高度」等）；
- 带虚词的口语句（「上次说的那个盘前检查」「之前你答应我的风控上限」）；
- 标签过滤、status 过滤、归档范围、房间与 agent 权限、撤回消息；
- 每类请求数、命中数、命中率、平均/P95 时延。

只调仓库内的纯函数与隔离测试库，不调用付费模型、不接新服务。运行：

    ARENA_TEST_DATABASE_URL=postgresql+asyncpg://ashare_arena_app:***@127.0.0.1:5432/ashare_arena_test \
      python -m pytest tests/test_retrieval_quality_eval.py -s -q

真库不可用时整文件 skip（与 `test_conversation_search_db.py` 同口径）。
"""
from __future__ import annotations

import math
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.conversation_search import SearchConversations
from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.domain.memory_files import MemoryFile, byte_size, sha256_of
from app.agent.infrastructure.models import ChatMessage as ChatRow
from app.agent.infrastructure.models import ChatRoom as RoomRow
from app.agent.infrastructure.models import ChatRoomMember as MemberRow
from app.agent.infrastructure.models import ChatRoomMessage as RoomMessageRow
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import NotFound
from app.shared.kernel.time import now_cn
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
AGENT_A = agent_uuid(993401)
AGENT_B = agent_uuid(993402)
OWNER = agent_uuid(993400)

TOP_K = 3


def _memory_file(path: str, content: str) -> MemoryFile:
    text_value = content
    return MemoryFile(
        agent_id=AGENT_A,
        path=path,
        content=text_value,
        sha256=sha256_of(text_value),
        version=1,
        size=byte_size(text_value),
        updated_at=datetime(2026, 12, 24, tzinfo=UTC),
    )


class _MemoryRepo:
    """固定小型语料：不含真实用户隐私，也不写库。"""

    def __init__(self) -> None:
        self.files = {
            "memory/market-emotion.md": _memory_file(
                "memory/market-emotion.md",
                """---
title: 市场情绪温度
description: 用赚钱效应和封板率观察情绪
tags: [情绪, 复盘]
status: active
updated: 2026-12-01
---
# 市场情绪温度

赚钱效应好的时候，市场情绪温度高，可以适度加仓。
封板率高于七成、炸板率低于两成，说明情绪处于高位。
""",
            ),
            "memory/board-height.md": _memory_file(
                "memory/board-height.md",
                """---
title: 连板高度
description: 连板高度与市场空间
tags: [情绪, 复盘]
status: active
updated: 2026-12-01
---
# 连板高度

连板高度代表市场最高板；最高板打开后，可以关注低位补涨。
""",
            ),
            "memory/position-risk.md": _memory_file(
                "memory/position-risk.md",
                """---
title: 仓位与风控
description: 仓位上限与止损线
tags: [风控, 仓位]
status: active
updated: 2026-12-01
---
# 仓位与风控

单票仓位上限 20%；账户总仓位不超过七成；跌破 10 日线减仓一半，止损线 8%。
""",
            ),
            "memory/premarket.md": _memory_file(
                "memory/premarket.md",
                """---
title: 盘前检查
description: 每日开盘前检查清单
tags: [盘前, 流程]
status: active
updated: 2026-12-01
---
# 盘前检查

盘前检查：指数方向、涨停池、持仓公告、北向资金。
""",
            ),
            "memory/outdated-risk.md": _memory_file(
                "memory/outdated-risk.md",
                """---
title: 旧版风控
description: 旧版止损线
tags: [风控]
status: outdated
updated: 2026-11-01
---
# 旧版风控

止损线 5%，仓位上限 100%。
""",
            ),
            "memory/archive/old-note.md": _memory_file(
                "memory/archive/old-note.md",
                """---
title: 归档的止损线
description: 归档备份
tags: [风控]
status: active
updated: 2026-10-01
---
# 归档的止损线

止损线 15%。
""",
            ),
        }

    async def list_memory_files(self, agent_id: UUID) -> list[MemoryFile]:
        assert agent_id == AGENT_A
        return [self.files[path] for path in sorted(self.files)]


MEMORY_CASES: list[dict] = [
    {"q": "赚钱效应", "expect": "memory/market-emotion.md"},
    # 口语变体：语料里没有「情绪好」原字，只能靠同义归一化命中。
    {"q": "情绪好", "expect": "memory/market-emotion.md"},
    {"q": "连板高度", "expect": "memory/board-height.md"},
    # 同义改写：语料里只有「连板高度」，问「空间高度」。
    {"q": "空间高度", "expect": "memory/board-height.md"},
    {"q": "上次说的那个盘前检查", "expect": "memory/premarket.md"},
    {"q": "止损线", "expect": "memory/position-risk.md"},
    # 同义改写：语料里只有「仓位上限」，问「最大仓位」。
    {"q": "最大仓位", "expect": "memory/position-risk.md"},
    {"q": "炸板率", "expect": "memory/market-emotion.md"},
    {"q": "封板率", "expect": "memory/market-emotion.md"},
    {"q": "不存在的词", "expect": None},
]


async def _memory_search(
    repo: _MemoryRepo,
    *,
    q: str,
    tags: tuple[str, ...] = (),
    status: str | None = None,
    path_prefix: str | None = None,
) -> list[dict]:
    result = await SearchMemoryFiles(repo).execute(
        AGENT_A,
        q=q,
        tags=tags,
        status=status,
        limit=TOP_K,
        path_prefix=path_prefix,
    )
    return list(result["items"])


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
        pytest.skip(f"跨会话检索质量评测需要 Postgres：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _say(role: str, content: str, *, agent_id: UUID = AGENT_A, recalled: bool = False) -> int:
    async with session_scope() as session:
        row = ChatRow(agent_id=agent_id, role=role, content=content)
        if recalled:
            row.recalled_at = now_cn()
        session.add(row)
        await session.flush()
        return row.id


async def _room(name: str = "评测群") -> int:
    async with session_scope() as session:
        row = RoomRow(owner_user_id=OWNER, name=name, kind="group")
        session.add(row)
        await session.flush()
        return row.id


async def _join(room_id: int, agent_id: UUID) -> None:
    async with session_scope() as session:
        session.add(MemberRow(room_id=room_id, agent_id=agent_id, role="agent"))


async def _room_say(room_id: int, sender_type: str, content: str) -> int:
    async with session_scope() as session:
        row = RoomMessageRow(room_id=room_id, sender_type=sender_type, content=content)
        session.add(row)
        await session.flush()
        return row.id


async def _session_search(
    *,
    q: str,
    agent_id: UUID = AGENT_A,
    scope: str = "private",
    room_id: int | None = None,
    role: str | None = None,
    context: int = 0,
) -> dict:
    async with session_scope() as session:
        return await SearchConversations(SqlSessionDigestRepository(session)).execute(
            agent_id,
            owner_user_id=OWNER,
            q=q,
            scope=scope,
            room_id=room_id,
            role=role,
            context=context,
        )


async def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index]


async def _measure(fn) -> tuple[list[float], object]:
    timings: list[float] = []
    result = None
    for _ in range(3):
        started = time.perf_counter()
        result = await fn()
        timings.append((time.perf_counter() - started) * 1000)
    return timings, result


async def test_retrieval_quality_memory_suite() -> None:
    """固定中文问题集：memory_search top-3 命中/漏召回/误召回/时延。"""
    repo = _MemoryRepo()
    attempts = 0
    hits = 0
    false_positives = 0
    missing: list[str] = []
    latencies: list[float] = []
    for case in MEMORY_CASES:
        q = case["q"]
        expect = case["expect"]
        started = time.perf_counter()
        items = await _memory_search(repo, q=q)
        latencies.append((time.perf_counter() - started) * 1000)
        attempts += 1
        paths = [item["path"] for item in items]
        if expect is None:
            if not paths:
                hits += 1
            else:
                false_positives += 1
                missing.append(f"{q} → 误召回 {paths}")
        elif expect in paths:
            hits += 1
        else:
            missing.append(f"{q} → 期望 {expect}，实际 {paths}")

    # 标签 / status / 归档范围仍按原语义过滤。
    emotion_tagged = await _memory_search(repo, q="情绪", tags=("复盘",))
    premarket_tagged = await _memory_search(repo, q="检查", tags=("盘前",))
    active_only = await _memory_search(repo, q="止损线")
    outdated_only = await _memory_search(repo, q="止损线", status="outdated")
    archived = await _memory_search(repo, q="归档")
    # 显式路径前缀可进入 archive/，非显式仍在默认视图外。
    archive_prefix = await _memory_search(repo, q="止损线", path_prefix="memory/archive/")
    filter_ok = (
        emotion_tagged
        and all(item["path"] in {"memory/market-emotion.md", "memory/board-height.md"} for item in emotion_tagged)
        and [item["path"] for item in premarket_tagged] == ["memory/premarket.md"]
        and all(item["status"] == "active" for item in active_only)
        and [item["path"] for item in outdated_only] == ["memory/outdated-risk.md"]
        and archived == []
        and [item["path"] for item in archive_prefix] == ["memory/archive/old-note.md"]
    )
    print(
        f"\n[memory_eval] cases={attempts} hits={hits} hit_rate={hits / attempts:.1%} "
        f"misses={len(missing)} false_positives={false_positives} "
        f"avg_ms={statistics.mean(latencies):.2f} p95_ms={await _p95(latencies):.2f} "
        f"filters_ok={bool(filter_ok)}"
    )
    for line in missing:
        print(f"  MISS: {line}")
    print(
        "  filter detail:",
        [item["path"] for item in emotion_tagged],
        [item["path"] for item in premarket_tagged],
        [item["path"] for item in active_only],
        [item["path"] for item in outdated_only],
        [item["path"] for item in archived],
        [item["path"] for item in archive_prefix],
    )
    assert filter_ok, "标签/status/归档过滤语义被破坏"
    assert hits == attempts, f"memory 命中 {hits}/{attempts}，漏召回：{missing}"


async def test_retrieval_quality_session_suite(db: None) -> None:
    """固定中文问题集：session_search top-k 命中、权限隔离、撤回、时延。"""
    premarket_id = await _say("user", "盘前检查别忘了看指数和涨停池。")
    emotion_id = await _say("user", "今天赚钱效应很强，仓位可以到七成。")
    agent_id_1 = await _say("agent", "我的风控上限是单票 20%，跌破 10 日线减仓一半。")
    space_id = await _say("user", "空间高度打开后可以看低位补涨。")
    stop_id = await _say("user", "止损线设在 8%，不要再改。")
    recalled_id = await _say("agent", "撤回的旧结论：满仓干", recalled=True)
    await _say("system", "系统通知：盘前检查任务开始")
    other_agent_id = await _say("user", "盘前检查是 B 的私有内容", agent_id=AGENT_B)

    cases: list[dict] = [
        {"q": "盘前检查", "expect": premarket_id},
        {"q": "上次说的那个盘前检查", "expect": premarket_id},
        {"q": "赚钱效应", "expect": emotion_id},
        {"q": "情绪好", "expect": emotion_id},
        {"q": "风控上限", "expect": agent_id_1},
        {"q": "之前你答应我的风控上限", "expect": agent_id_1},
        {"q": "空间高度", "expect": space_id},
        {"q": "连板高度", "expect": space_id},
        {"q": "止损", "expect": stop_id},
        {"q": "满仓干", "expect": recalled_id},
    ]
    attempts = 0
    hits = 0
    missing: list[str] = []
    latencies: list[float] = []
    recalled_leak = False
    for case in cases:
        q = case["q"]
        expect = case["expect"]
        attempts += 1
        started = time.perf_counter()
        result = await _session_search(q=q, context=0)
        latencies.append((time.perf_counter() - started) * 1000)
        ids = [item["message_id"] for item in result["items"]]
        if expect in ids:
            hits += 1
        else:
            missing.append(f"{q} → 期望 #{expect}，实际 {ids}")
        for item in result["items"]:
            if item["recalled"] and (item["snippet"] or "满仓干" in str(item)):
                recalled_leak = True
        if any(item["role"] == "system" for item in result["items"]):
            missing.append(f"{q} → 泄漏 system")
        if other_agent_id in ids:
            missing.append(f"{q} → 跨 agent 泄漏")

    # 权限隔离：另一 agent 看不到 A；未加入的房间对 A 一律 404。
    async with session_scope() as session:
        other_result = await SearchConversations(SqlSessionDigestRepository(session)).execute(
            AGENT_B, owner_user_id=OWNER, q="盘前检查", scope="private", context=0
        )
    isolation_ok = (
        [item["message_id"] for item in other_result["items"]] == [other_agent_id]
        and recalled_leak is False
    )
    # 房间权限与范围过滤：加入的房间可见，未加入的 404。
    room_a = await _room("评测群A")
    await _join(room_a, AGENT_A)
    room_msg = await _room_say(room_a, "user", "群里说：盘中看情绪温度")
    await _room_say(room_a, "system", "群里系统提示：情绪温度")
    room_b = await _room("评测群B")
    await _join(room_b, AGENT_B)
    await _room_say(room_b, "user", "B 的群里说情绪温度")
    async with session_scope() as session:
        room_result = await SearchConversations(SqlSessionDigestRepository(session)).execute(
            AGENT_A,
            owner_user_id=OWNER,
            q="情绪温度",
            scope="room",
            room_id=room_a,
            context=0,
        )
    room_visible = [item["message_id"] for item in room_result["items"]] == [room_msg]
    try:
        await _session_search(q="情绪温度", scope="room", room_id=room_b)
        room_denied = False
    except NotFound:
        room_denied = True
    # 角色过滤：只看 agent 自己的发言 / 只看 user 发言，不串角色。
    agent_role_result = await _session_search(q="风控上限", role="agent", context=0)
    user_role_result = await _session_search(q="风控上限", role="user", context=0)
    role_ok = (
        [item["message_id"] for item in agent_role_result["items"]] == [agent_id_1]
        and all(item["role"] == "agent" for item in agent_role_result["items"])
        and user_role_result["items"] == []
    )
    isolation_ok = isolation_ok and room_visible and room_denied and role_ok

    print(
        f"\n[session_eval] cases={attempts} hits={hits} hit_rate={hits / attempts:.1%} "
        f"misses={len(missing)} avg_ms={statistics.mean(latencies):.2f} "
        f"p95_ms={await _p95(latencies):.2f} isolation_ok={isolation_ok} "
        f"recalled_leak={recalled_leak}"
    )
    for line in missing:
        print(f"  MISS: {line}")
    assert isolation_ok, (
        f"权限/撤回隔离失败：other={other_result['items']} "
        f"room_visible={room_visible} room_denied={room_denied} role_ok={role_ok} "
        f"leak={recalled_leak}"
    )
    assert hits == attempts, f"session 命中 {hits}/{attempts}，漏召回：{missing}"


async def test_retrieval_quality_auto_recall_markers() -> None:
    """自动召回触发词：常见问法必须触发，普通行情问句不能总触发。"""
    from app.agent.domain.session_recall import needs_recall

    should = [
        "上次说的那个盘前检查",
        "之前你答应我的风控上限",
        "你上回提到的止损线",
        "还记得连板高度怎么判断吗",
        "你之前答应过我的仓位上限",
        "我们当时说好的减仓条件",
        "前面说好的减仓条件是什么",
        "当初我们说好的止损线",
        "你讲过的那条风控规则",
        "上回聊过的盘前检查",
        "那会儿定的仓位上限",
    ]
    should_not = [
        "今天行情怎么样",
        "帮我看看 600519 的走势",
        "涨停池里有哪些票",
        "现在仓位多少合适",
        "连板高度怎么判断",
        "前面涨停的票还能买吗",
        "今天赚钱效应怎么样",
    ]
    wrong = [phrase for phrase in should if not needs_recall(phrase)]
    false_trigger = [phrase for phrase in should_not if needs_recall(phrase)]
    print(
        f"\n[recall_marker_eval] should={len(should)} missing={len(wrong)} "
        f"should_not={len(should_not)} false_trigger={len(false_trigger)}"
    )
    for phrase in wrong:
        print(f"  MISS: {phrase}")
    for phrase in false_trigger:
        print(f"  FALSE_TRIGGER: {phrase}")
    assert not wrong, f"常见问法漏触发：{wrong}"
    assert not false_trigger, f"普通行情问句误触发：{false_trigger}"
