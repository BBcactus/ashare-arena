"""对话 / 自选单测（不连库）。

覆盖：用户指令落库 + `human.directive` 定向投递、消息长度与 limit 边界、
agent 回灌、自选规范化/去重/上限/删除、按来源过滤。
连库语义（唯一约束、索引）由 `alembic upgrade head` + 迁移冒烟覆盖。
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agent.application.activity import GetActivity, category_of
from app.agent.application.chat import (
    ACK_PENDING,
    AppendAgentReply,
    ListMessages,
    ListPendingDirectives,
    SendDirective,
)
from app.agent.application.watchlist import (
    AddWatch,
    ListWatch,
    ListWatchForAgents,
    RemoveWatch,
    WatchBadRequest,
)
from app.agent.domain.models import (
    MAX_WATCH_ITEMS,
    ChatMessage,
    ChatRole,
    Note,
    WatchItem,
    WatchOnTrigger,
    WatchSource,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    RunRecord,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.support_events import RecordingSubscriptionSkips

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


class FakeAgentRepo:
    """chat_message + watch_item 的内存实现。"""

    def __init__(self) -> None:
        self.chat: list[ChatMessage] = []
        self.watch: list[WatchItem] = []
        self._next_chat = 1
        self._next_watch = 1

    async def create_chat_message(
        self,
        *,
        agent_id: int,
        role: ChatRole | str,
        content: str,
        trace_id: str | None = None,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        meta: dict | None = None,
    ) -> ChatMessage:
        message = ChatMessage(
            id=self._next_chat,
            agent_id=agent_id,
            role=ChatRole(str(role)),
            content=content,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta=meta or {},
            created_at=NOW,
        )
        self._next_chat += 1
        self.chat.append(message)
        return message

    async def ensure_chat_message(
        self,
        *,
        agent_id: int,
        role: ChatRole | str,
        content: str,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> tuple[ChatMessage, bool]:
        for message in self.chat:
            if message.agent_id != agent_id:
                continue
            if client_message_id is not None and message.client_message_id == client_message_id:
                return message, False
            if (
                client_message_id is None
                and batch_id is not None
                and message.batch_id == batch_id
                and message.role == ChatRole(str(role))
            ):
                return message, False
        message = await self.create_chat_message(
            agent_id=agent_id,
            role=role,
            content=content,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta=meta,
        )
        return message, True

    async def list_chat_messages(
        self,
        *,
        agent_id: int,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[ChatMessage]:
        rows = [m for m in self.chat if m.agent_id == agent_id]
        if after_id is not None:
            rows = [m for m in rows if m.id > after_id]
        if before_id is not None:
            rows = [m for m in rows if m.id < before_id]
        return rows[-limit:]

    async def list_pending_directives(
        self, *, agent_id: int, after_id: int | None = None, limit: int = 50
    ) -> list[ChatMessage]:
        answered = {
            m.batch_id
            for m in self.chat
            if m.agent_id == agent_id and m.role == ChatRole.AGENT and m.batch_id
        }
        rows = [
            m
            for m in self.chat
            if m.agent_id == agent_id
            and m.role == ChatRole.USER
            and m.batch_id is not None
            and m.batch_id not in answered
        ]
        if after_id is not None:
            rows = [m for m in rows if m.id >= after_id]
        return rows[:limit]

    async def create_watch_item(
        self,
        *,
        agent_id: int,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
        conditions: list[dict] | None = None,
        on_trigger: WatchOnTrigger | str = WatchOnTrigger.EVERY,
        expires_at: datetime | None = None,
        add_price=None,
        add_change_pct=None,
        add_quote_at: datetime | None = None,
    ) -> WatchItem:
        item = WatchItem(
            id=self._next_watch,
            agent_id=agent_id,
            code=code,
            name=name,
            source=WatchSource(str(source)),
            note=note,
            created_at=NOW,
            conditions=list(conditions or []),
            on_trigger=WatchOnTrigger(str(on_trigger)),
            expires_at=expires_at,
            add_price=add_price,
            add_change_pct=add_change_pct,
            add_quote_at=add_quote_at,
        )
        self._next_watch += 1
        self.watch.append(item)
        return item

    async def list_watch_items(
        self, *, agent_id: int, source: WatchSource | str | None = None
    ) -> list[WatchItem]:
        rows = [w for w in self.watch if w.agent_id == agent_id]
        if source is not None:
            rows = [w for w in rows if w.source == WatchSource(str(source))]
        return rows

    async def get_watch_item(
        self, *, agent_id: int, code: str, source: WatchSource | str
    ) -> WatchItem | None:
        for item in self.watch:
            if (
                item.agent_id == agent_id
                and item.code == code
                and item.source == WatchSource(str(source))
            ):
                return item
        return None

    async def delete_watch_item(
        self, *, agent_id: int, code: str, source: WatchSource | str | None = None
    ) -> int:
        before = len(self.watch)
        self.watch = [
            w
            for w in self.watch
            if not (
                w.agent_id == agent_id
                and w.code == code
                and (source is None or w.source == WatchSource(str(source)))
            )
        ]
        return before - len(self.watch)

    async def count_watch_items(
        self, *, agent_id: int, source: WatchSource | str | None = None
    ) -> int:
        return len(await self.list_watch_items(agent_id=agent_id, source=source))


class FakeStore(RecordingSubscriptionSkips):
    """事件端口最小实现：只关心「发出来了」和「投给了谁」。"""

    def __init__(self) -> None:
        self.events: list[EventRecord] = []
        self.by_dedupe: dict[str, EventRecord] = {}
        self.policies: dict[int, WakePolicyRecord] = {}
        self.wakes: list[tuple[int, int]] = []  # (event_id, agent_id)
        self._next = 1

    def subscribe(self, agent_id: int, on: Sequence[str] = ("human.directive",)) -> None:
        self.policies[agent_id] = WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=list(on),
            subscribe_where={},
            priority=2,
            budget={"max_wakes_per_day": 100},
        )

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        key = event.dedupe_key or f"{event.type}:{self._next}"
        existing = self.by_dedupe.get(key)
        if existing is not None:
            return existing, False
        record = EventRecord(
            id=self._next,
            type=event.type,
            severity=event.severity if event.severity is not None else 0,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=key,
            origin=event.origin or "rule",
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self._next += 1
        self.events.append(record)
        self.by_dedupe[key] = record
        return record, True

    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        return list(self.policies.values())

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.wakes.append((event_id, agent_id))
        return True

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return sum(1 for _, a in self.wakes if a == agent_id)
    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        # 这个 fake 不记 event_type/status：入过队就算「队列里还有没认领的」
        return any(a == agent_id for _, a in self.wakes)


    async def commit(self) -> None:
        return None


# ------------------------------------------------------------------ 对话


class FakeConversationRepo:
    """只实现 ack 需要的两步：开会话 + 追加事件（source_event_id 幂等）。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict, str]] = []
        self._seen: set[str] = set()

    async def get_or_create_conversation(self, *, agent_id: int, title: str = ""):
        return SimpleNamespace(id=1, agent_id=agent_id)

    async def append_events(self, *, conversation_id: int, batch_id: str, events):
        stored = []
        for kind, payload, source_event_id in events:
            if source_event_id in self._seen:
                continue
            self._seen.add(source_event_id)
            self.events.append((batch_id, str(kind), dict(payload), source_event_id))
            stored.append((kind, payload, source_event_id))
        return stored


async def test_send_directive_persists_and_wakes_only_target() -> None:
    repo = FakeAgentRepo()
    store = FakeStore()
    store.subscribe(agent_uuid(1))
    store.subscribe(agent_uuid(2))

    fact = await SendDirective(repo, PublishEvent(store)).execute(
        agent_id=agent_uuid(1), content="看下 600000 为什么涨停"
    )

    assert fact["message"]["role"] == "user"
    assert fact["message"]["content"] == "看下 600000 为什么涨停"
    assert repo.chat[0].meta["origin"] == f"human:{agent_uuid(1)}"
    assert fact["event_id"] == 1
    # 定向投递：只有 agent 1 被唤醒
    assert store.wakes == [(1, agent_uuid(1))]
    assert fact["woken_agents"] == [agent_uuid(1)]
    assert store.events[0].type == "human.directive"
    assert store.events[0].payload["target_agent_id"] == agent_uuid(1)


async def test_send_directive_acks_before_listener_claims() -> None:
    """发完立刻有一条 progress：前端 1 秒内必有可见状态，不用本地计时猜。"""
    repo = FakeAgentRepo()
    store = FakeStore()
    store.subscribe(agent_uuid(1))
    conversations = FakeConversationRepo()

    fact = await SendDirective(repo, PublishEvent(store), conversations=conversations).execute(
        agent_id=agent_uuid(1), content="在吗", client_message_id="c-ack"
    )

    assert fact["batch_id"] == "turn-c-ack"
    assert conversations.events == [
        ("turn-c-ack", "progress", {"message": ACK_PENDING}, "turn-c-ack:ack")
    ]


async def test_send_directive_skips_ack_without_batch() -> None:
    """老入口（`/chat/messages`，不带 client_message_id）没有 batch，写不了回执。"""
    repo = FakeAgentRepo()
    store = FakeStore()
    store.subscribe(agent_uuid(1))
    conversations = FakeConversationRepo()

    await SendDirective(repo, PublishEvent(store), conversations=conversations).execute(
        agent_id=agent_uuid(1), content="老入口"
    )

    assert conversations.events == []


async def test_human_directive_coalesces_to_one_pending_wake() -> None:
    """离线连发几条：事件照旧落库（消息不丢），队列里只留一条唤醒（醒来合并成一轮）。"""
    repo = FakeAgentRepo()
    store = FakeStore()
    store.subscribe(agent_uuid(1))
    case = SendDirective(repo, PublishEvent(store))

    await case.execute(agent_id=agent_uuid(1), content="第一条", client_message_id="c-1")
    second = await case.execute(agent_id=agent_uuid(1), content="第二条", client_message_id="c-2")

    assert [e.payload["content"] for e in store.events] == ["第一条", "第二条"]
    assert store.wakes == [(1, agent_uuid(1))]
    assert second["event_id"] == 2
    assert second["woken_agents"] == []


async def test_list_pending_directives_returns_unanswered_in_order() -> None:
    repo = FakeAgentRepo()
    first = await repo.create_chat_message(
        agent_id=1, role=ChatRole.USER, content="a", batch_id="turn-a"
    )
    second = await repo.create_chat_message(
        agent_id=1, role=ChatRole.USER, content="b", batch_id="turn-b"
    )
    # 老入口没有 batch：不参与合并（它自己会单独起一轮）
    await repo.create_chat_message(agent_id=1, role=ChatRole.USER, content="无 batch")
    await repo.create_chat_message(
        agent_id=2, role=ChatRole.USER, content="别人的", batch_id="turn-x"
    )

    rows = await ListPendingDirectives(repo).execute(agent_id=1)
    assert [r["content"] for r in rows] == ["a", "b"]

    # after_id = 触发唤醒的那条：更早的（上一轮已经合并过的）不再重复发送
    rows = await ListPendingDirectives(repo).execute(agent_id=1, after_id=second.id)
    assert [r["content"] for r in rows] == ["b"]

    # 已有 agent 回复的 batch 不算未处理
    await repo.create_chat_message(
        agent_id=1, role=ChatRole.AGENT, content="答 a", batch_id="turn-a"
    )
    rows = await ListPendingDirectives(repo).execute(agent_id=1, after_id=first.id)
    assert [r["content"] for r in rows] == ["b"]

    with pytest.raises(InvalidArgument):
        await ListPendingDirectives(repo).execute(agent_id=1, limit=0)


async def test_send_directive_rejects_blank_and_accepts_long_text() -> None:
    repo = FakeAgentRepo()
    case = SendDirective(repo, PublishEvent(FakeStore()))
    with pytest.raises(InvalidArgument):
        await case.execute(agent_id=1, content="   ")
    assert repo.chat == []
    long_text = "x" * 4001 + "😀"
    await case.execute(agent_id=1, content=long_text)
    assert [m.content for m in repo.chat] == [long_text]


async def test_list_messages_orders_and_supports_after_id() -> None:
    repo = FakeAgentRepo()
    for i in range(5):
        await repo.create_chat_message(agent_id=1, role=ChatRole.USER, content=f"m{i}")
    await repo.create_chat_message(agent_id=2, role=ChatRole.USER, content="other")

    page = await ListMessages(repo).execute(agent_id=1)
    assert [r["content"] for r in page["items"]] == ["m0", "m1", "m2", "m3", "m4"]
    assert page["count"] == 5
    assert page["has_more"] is False

    tail = await ListMessages(repo).execute(agent_id=1, after_id=3)
    assert [r["content"] for r in tail["items"]] == ["m3", "m4"]
    assert tail["has_more"] is False

    with pytest.raises(InvalidArgument):
        await ListMessages(repo).execute(agent_id=1, limit=0)
    # 对话页是展示用的游标分页，上限 50（item 223）；200 是读侧全量拉的场景，别混用
    with pytest.raises(InvalidArgument):
        await ListMessages(repo).execute(agent_id=1, limit=51)


async def test_list_messages_before_id_pages_backwards() -> None:
    repo = FakeAgentRepo()
    for i in range(5):
        await repo.create_chat_message(agent_id=1, role=ChatRole.USER, content=f"m{i}")
    ids = [m.id for m in repo.chat]
    last = ids[-1]

    # 末页：游标是最新一条（不含），往前翻 2 条 → 返回最靠近游标的 m2,m3，更早的还有
    first = await ListMessages(repo).execute(agent_id=1, before_id=last, limit=2)
    assert [r["content"] for r in first["items"]] == ["m2", "m3"]
    assert first["has_more"] is True

    # 继续往前：游标换成这一页最早一条，翻到只剩两条（m0,m1），前面没有了
    older = await ListMessages(repo).execute(agent_id=1, before_id=first["items"][0]["id"], limit=2)
    assert [r["content"] for r in older["items"]] == ["m0", "m1"]
    assert older["has_more"] is False

    # 空页：游标已经是第一条，前面没有消息
    empty = await ListMessages(repo).execute(agent_id=1, before_id=ids[0], limit=2)
    assert empty == {"items": [], "count": 0, "has_more": False}

    with pytest.raises(InvalidArgument):
        await ListMessages(repo).execute(agent_id=1, after_id=1, before_id=last)


async def test_append_agent_reply_keeps_role_and_meta() -> None:
    repo = FakeAgentRepo()
    fact = await AppendAgentReply(repo).execute(
        agent_id=1,
        content="拒单：超过单票上限",
        role=ChatRole.SYSTEM,
        trace_id="t-1",
        meta={"reason": "risk"},
    )
    assert fact["role"] == "system"
    assert fact["trace_id"] == "t-1"
    assert fact["meta"] == {"reason": "risk"}

    with pytest.raises(InvalidArgument):
        await AppendAgentReply(repo).execute(agent_id=1, content="  ")


# ------------------------------------------------------------------ 自选


async def test_add_watch_normalizes_and_dedupes() -> None:
    repo = FakeAgentRepo()
    fact = await AddWatch(repo).execute(agent_id=1, code="sh600000", name="浦发银行")
    assert fact["code"] == "600000"
    assert fact["source"] == "user"

    with pytest.raises(Conflict):
        await AddWatch(repo).execute(agent_id=1, code="600000")


async def test_add_watch_rejects_garbage_code_without_writing() -> None:
    """入口校验只有一处（`normalize_watch_target`）：REST `POST /watchlist` 与 MCP
    `watch_create` 都走 `AddWatch`，既不是 6 位个股、也不是指数短键/`market` 的代码
    当场 400，不落库（2026-11-30 脏自选事故的入口侧闸门）。"""
    repo = FakeAgentRepo()
    for bad in ("1234567", "not-a-code", "6OOO00", "market-index"):
        with pytest.raises(WatchBadRequest):
            await AddWatch(repo).execute(agent_id=1, code=bad)
    assert repo.watch == []


async def test_add_watch_keeps_index_and_breadth_targets_behind_conditions() -> None:
    """指数/涨跌家数是产品支持的自选目标（item 264），入口不能当脏代码拒掉；
    它们没有客观涨跌停可退，所以条件必填。下游个股口径由消费侧按类型过滤。"""
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest):
        await AddWatch(repo).execute(agent_id=1, code="market")
    assert repo.watch == []

    fact = await AddWatch(repo).execute(
        agent_id=1,
        code="market",
        conditions=[{"metric": "advancing_count", "op": ">=", "value": "30"}],
    )
    assert fact["code"] == "market"
    assert fact["target_kind"] == "breadth"
    assert [item.code for item in repo.watch] == ["market"]


async def test_add_watch_caps_total_items() -> None:
    repo = FakeAgentRepo()
    for i in range(MAX_WATCH_ITEMS):
        await repo.create_watch_item(agent_id=1, code=f"{i:06d}")
    with pytest.raises(Conflict):
        await AddWatch(repo).execute(agent_id=1, code="600001")


async def test_list_watch_filters_by_source() -> None:
    repo = FakeAgentRepo()
    await AddWatch(repo).execute(agent_id=1, code="600000", source=WatchSource.USER)
    await AddWatch(repo).execute(agent_id=1, code="000001", source=WatchSource.AGENT)

    user_rows = await ListWatch(repo).execute(agent_id=1, source=WatchSource.USER)
    assert [r["code"] for r in user_rows] == ["600000"]

    agent_rows = await ListWatch(repo).execute(agent_id=1, source=WatchSource.AGENT)
    assert [r["code"] for r in agent_rows] == ["000001"]

    assert len(await ListWatch(repo).execute(agent_id=1)) == 2


async def test_remove_watch_reports_missing() -> None:
    repo = FakeAgentRepo()
    await AddWatch(repo).execute(agent_id=1, code="600000")
    fact = await RemoveWatch(repo).execute(agent_id=1, code="600000")
    assert fact == {"code": "600000", "removed": 1}

    with pytest.raises(NotFound):
        await RemoveWatch(repo).execute(agent_id=1, code="600000")


async def test_list_watch_for_agents_merges_owned_agents() -> None:
    """用户视角：跨 agent 合并，条目带归属；传 agent_id 只留该 agent 的。"""
    repo = FakeAgentRepo()
    await AddWatch(repo).execute(agent_id=1, code="600000", source=WatchSource.USER)
    await AddWatch(repo).execute(agent_id=2, code="000001", source=WatchSource.AGENT)
    await AddWatch(repo).execute(agent_id=3, code="600519", source=WatchSource.USER)

    owned = [(1, "阿甲"), (2, "阿乙")]
    rows = await ListWatchForAgents(repo).execute(agents=owned)
    assert [(r["code"], r["agent_name"]) for r in rows] == [
        ("600000", "阿甲"),
        ("000001", "阿乙"),
    ]
    assert [r["agent_id"] for r in rows] == [1, 2]

    only = await ListWatchForAgents(repo).execute(agents=owned, agent_id=2)
    assert [r["code"] for r in only] == ["000001"]

    # 传了不在名下的 agent：空列表，不抛错（不泄露别人的 id 是否存在）
    assert await ListWatchForAgents(repo).execute(agents=owned, agent_id=3) == []


async def test_list_watch_for_agents_filters_source_and_empty_owner() -> None:
    repo = FakeAgentRepo()
    await AddWatch(repo).execute(agent_id=1, code="600000", source=WatchSource.USER)
    await AddWatch(repo).execute(agent_id=1, code="000001", source=WatchSource.AGENT)

    agent_rows = await ListWatchForAgents(repo).execute(
        agents=[(1, "阿甲")], source=WatchSource.AGENT
    )
    assert [r["code"] for r in agent_rows] == ["000001"]

    # 用户名下一个 agent 都没有：空列表，不报错
    assert await ListWatchForAgents(repo).execute(agents=[]) == []


# -- 活动流 ---------------------------------------------------------------


class FakeActivityRepo:
    """活动流只需要三个只读方法。"""

    def __init__(self, *, notes=(), plans=(), agenda=()) -> None:
        self._notes = list(notes)
        self._plans = list(plans)
        self._agenda = list(agenda)

    async def list_notes(self, *, agent_id, subject=None, limit=50):
        return self._notes[:limit]

    async def list_plans(self, *, agent_id, status=None, limit=50):
        return self._plans[:limit]

    async def list_agenda(self, *, agent_id, status=None, limit=50):
        return self._agenda[:limit]


class FakeRunStore:
    def __init__(self, runs, wakes=(), events=()) -> None:
        self._runs = list(runs)
        self._wakes = list(wakes)
        self._events = list(events)

    async def list_runs(self, agent_id: int, limit: int = 50):
        return self._runs[:limit]

    async def list_wakes(self, *, agent_id=None, status=None, limit=50):
        return self._wakes[:limit]

    async def list_events_by_ids(self, ids):
        wanted = set(ids)
        return [event for event in self._events if event.id in wanted]


def _event_record(**overrides) -> EventRecord:
    base = {
        "id": 5,
        "type": "market.limit_up",
        "severity": 1,
        "subject_type": "stock",
        "subject_id": "600000",
        "payload": {"code": "600000", "name": "浦发银行"},
        "dedupe_key": "limit_up:600000",
        "origin": "rule",
        "trace_id": "trace-abc",
        "as_of": datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
        "created_at": datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
    }
    base.update(overrides)
    return EventRecord(**base)


def test_activity_merges_and_sorts_newest_first() -> None:
    run = RunRecord(
        id=1,
        agent_id=1,
        session_id="wake:9",
        state="ok",
        outcome="acted",
        token_used=0,
        started_at=datetime(2026, 11, 20, 2, 0, tzinfo=UTC),  # 10:00 上海
        ended_at=datetime(2026, 11, 20, 2, 1, tzinfo=UTC),
        origin="rule",
        access="held",
    )
    wake = WakeItem(
        id=9,
        agent_id=1,
        event_id=5,
        priority=1,
        status="done",
        attempts=1,
        run_after=None,
        claimed_at=None,
        created_at=datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
    )
    note = Note(
        id=1,
        agent_id=1,
        subject="600000",
        claim="封单很强",
        evidence="盘口",
        confidence=0.7,
        as_of=datetime(2026, 11, 20, 3, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 20, 3, 0, tzinfo=UTC),  # 11:00
    )
    activity = GetActivity(
        FakeActivityRepo(notes=[note]),
        FakeRunStore([run], wakes=[wake], events=[_event_record()]),
    )

    fact = (asyncio.run(activity.execute(1, limit=10))).fact

    assert [item["kind"] for item in fact["items"]] == ["note", "wake"]
    wake_item = fact["items"][1]
    # 唤醒项带着源事件：分类来自事件类型，标题是人话，关联对象可点开
    assert wake_item["category"] == "market"
    # 标题按 payload 落到具体标的（item 125）：只写「涨停」等于没告诉人哪只
    assert wake_item["title"] == "被唤醒 · 600000 浦发银行 涨停"
    assert wake_item["event_type"] == "market.limit_up"
    assert wake_item["trace_id"] == "trace-abc"
    assert wake_item["detail"]["access"] == "held"
    assert wake_item["detail"]["status"] == "done"
    assert wake_item["related"] == [
        {"type": "code", "label": "股票", "value": "600000"}
    ]
    assert wake_item["at"].startswith("2026-11-20T10:00")
    # note 归「记忆」
    assert fact["items"][0]["category"] == "memory"


def test_activity_filters_by_category() -> None:
    wake = WakeItem(
        id=9,
        agent_id=1,
        event_id=5,
        priority=1,
        status="done",
        attempts=1,
        run_after=None,
        claimed_at=None,
        created_at=datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
    )
    note = Note(
        id=1,
        agent_id=1,
        subject="600000",
        claim="封单很强",
        evidence="盘口",
        confidence=0.7,
        as_of=datetime(2026, 11, 20, 3, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 20, 3, 0, tzinfo=UTC),
    )
    activity = GetActivity(
        FakeActivityRepo(notes=[note]),
        FakeRunStore([], wakes=[wake], events=[_event_record()]),
    )

    market = (asyncio.run(activity.execute(1, limit=10, category="market"))).fact
    assert [item["kind"] for item in market["items"]] == ["wake"]
    assert market["category"] == "market"

    # 非法分类退化成「不过滤」，不能 500
    everything = (asyncio.run(activity.execute(1, limit=10, category="nope"))).fact
    assert {item["kind"] for item in everything["items"]} == {"wake", "note"}
    assert everything["category"] is None


def test_category_of_maps_event_prefixes() -> None:
    assert str(category_of("trading.order_filled")) == "trade"
    assert str(category_of("market.limit_up")) == "market"
    assert str(category_of("risk.stop_loss")) == "risk"
    assert str(category_of("agent.agenda_due")) == "plan"
    assert str(category_of("human.directive")) == "system"
    assert str(category_of("")) == "system"
