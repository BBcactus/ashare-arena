"""投递账本（`event_delivery`）+ `agent.reply` 回复事件（设计 §4.1–§4.4 / §6 S1）。

不连库：事件中枢用最小 FakeStore（带 `add_deliveries`），回复链路用现有
`FakeChatRepo` / `FakeConversationRepo` / `FakeRoomRepo`。真库只测一件事——
`add_deliveries` 的 `ON CONFLICT DO NOTHING` 幂等（假表测不出来）。
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from app.agent.application.rooms import room_batch_id
from app.agent.application.turns import AppendTurnEvents
from app.agent.domain.models import ConversationEventKind
from app.notification.application import dispatch
from app.notification.application.channels import PlanChannelDeliveries
from app.notification.domain.channels import FEISHU_CHANNEL, ChannelBinding
from app.notification.domain.models import Notification
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import AGENT_REPLY_TYPE
from app.shared.events.domain.models import EventRecord, NewDelivery, NewEvent
from tests.identity_fixtures import agent_uuid, user_uuid
from tests.test_notifications import FakeNotificationRepo
from tests.test_rooms import FakeRoomRepo
from tests.test_turn_stream import FakeChatRepo, FakeConversationRepo

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
DONE = ConversationEventKind.DONE


# -- Fake 事件仓储 ------------------------------------------------------------


class FakeDeliveryScope:
    """房间成员/归属投影：这些用例只关心投递账本，固定 agent 1 在房内。"""

    async def owners_of(self, agent_ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID | None]:
        return {agent_id: None for agent_id in agent_ids}

    async def room_member_ids(self, room_id: int) -> frozenset[uuid.UUID]:
        return frozenset({agent_uuid(1)})


class FakeStore:
    """最小事件仓储：append / add_deliveries / list_policies / commit。

    `list_policies` 故意抛错：`agent.reply` 必须走 `wake_agents=False`，一旦读了
    wake_policy 就说明唤醒闸被绕过。
    """

    def __init__(self, session: Any = None) -> None:
        self.session = session
        self.events: list[EventRecord] = []
        self.deliveries: list[NewDelivery] = []
        self._delivery_keys: set[tuple] = set()
        self.commits = 0

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        for existing in self.events:
            if existing.dedupe_key == event.dedupe_key:
                return existing, False
        record = EventRecord(
            id=len(self.events) + 1,
            type=event.type,
            severity=int(event.severity if event.severity is not None else 2),
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=event.payload,
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self.events.append(record)
        return record, True

    async def add_deliveries(self, items: list[NewDelivery]) -> int:
        added = 0
        for item in items:
            key = (
                item.event_id,
                item.consumer_kind,
                item.consumer_id,
                item.mode,
            )
            if key in self._delivery_keys:
                continue
            self._delivery_keys.add(key)
            self.deliveries.append(item)
            added += 1
        return added

    async def list_policies(self) -> list:
        raise AssertionError("agent.reply 不应读 wake_policy（wake_agents=False）")

    async def commit(self) -> None:
        self.commits += 1


class FakeDirectory:
    def __init__(self, name: str = "alpha") -> None:
        self.name = name

    async def get_many(self, agent_ids) -> dict:
        return {agent_id: SimpleNamespace(id=agent_id, name=self.name) for agent_id in agent_ids}


class FakeSession:
    @asynccontextmanager
    async def begin_nested(self):
        yield self


class _EmptyResult:
    def scalar_one_or_none(self) -> None:
        return None


class _RecordingSession:
    """只记录 SQL、不连库：用来断言仓储查询的 WHERE 口径。"""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _EmptyResult:
        self.statements.append(statement)
        return _EmptyResult()


class FakeChannelRepo:
    """按用户返回通知绑定；按 `notify`/`enabled` 过滤，模拟 `notification_binding` 契约。"""

    def __init__(
        self,
        bindings: dict[uuid.UUID, ChannelBinding] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._bindings = bindings or {}
        self._error = error
        self.calls: list[tuple[str, uuid.UUID]] = []

    async def notification_binding(
        self, *, channel: str, user_id: uuid.UUID
    ) -> ChannelBinding | None:
        self.calls.append((channel, user_id))
        if self._error is not None:
            raise self._error
        binding = self._bindings.get(user_id)
        if binding is None or not binding.notify or not binding.enabled:
            return None
        return binding


def _feishu_binding(*, notify: bool = True, external_id: str = "ou_owner") -> ChannelBinding:
    return ChannelBinding(
        id=3,
        owner_user_id=user_uuid(7),
        channel=FEISHU_CHANNEL,
        external_type="user",
        external_id=external_id,
        target_kind="user",
        target_id=str(user_uuid(7)),
        direction="both",
        enabled=True,
        notify=notify,
    )


def _notification(*, nid: int = 5, title: str = "止损提醒", body: str = "600000 触及止损") -> Notification:
    return Notification(
        recipient_user_id=user_uuid(7),
        kind="risk_warning",
        severity=0,
        title=title,
        body=body,
        payload={},
        event_id=11,
        dedupe_key=uuid.uuid4().hex,
        id=nid,
        created_at=NOW,
    )


def _reply_events(store: FakeStore) -> list[EventRecord]:
    return [event for event in store.events if event.type == AGENT_REPLY_TYPE]


# -- agent.reply 发布 ---------------------------------------------------------


async def test_dm_turn_publishes_one_agent_reply_without_waking() -> None:
    store = FakeStore()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    agent = agent_uuid(1)

    fact = await AppendTurnEvents(
        conversations,  # type: ignore[arg-type]
        chat,  # type: ignore[arg-type]
        events=PublishEvent(store, delivery_scope=FakeDeliveryScope()),  # type: ignore[arg-type]
        directory=FakeDirectory("alpha"),  # type: ignore[arg-type]
    ).execute(
        agent_id=agent,
        batch_id="turn-c1",
        events=[(DONE, {"text": "看好银行"}, "e1")],
    )

    replies = _reply_events(store)
    assert len(replies) == 1
    reply = replies[0]
    assert reply.subject_type == "agent"
    assert reply.subject_id == str(agent)
    assert reply.origin == f"agent:{agent}"
    assert reply.dedupe_key == f"reply:{agent}:turn-c1"
    assert reply.severity == 2
    assert reply.payload["agent_id"] == str(agent)
    assert reply.payload["agent_name"] == "alpha"
    assert reply.payload["batch_id"] == "turn-c1"
    assert reply.payload["message_id"] == str(fact["message"]["id"])
    assert reply.payload["content"] == "看好银行"
    assert reply.payload["content_format"] == "markdown"
    assert reply.payload["mentions"] == []
    assert "room_id" not in reply.payload
    # wake_agents=False：不进 wake_policy、不提交（提交归路由外层）
    assert store.commits == 0


async def test_group_turn_publishes_agent_reply_with_room_fields() -> None:
    store = FakeStore()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    rooms = FakeRoomRepo()
    agent = agent_uuid(1)
    room = await rooms.create_room(owner_user_id=user_uuid(7), name="早盘", agent_ids=[agent])

    fact = await AppendTurnEvents(
        conversations,  # type: ignore[arg-type]
        chat,  # type: ignore[arg-type]
        rooms,  # type: ignore[arg-type]
        events=PublishEvent(store, delivery_scope=FakeDeliveryScope()),  # type: ignore[arg-type]
    ).execute(
        agent_id=agent,
        batch_id=room_batch_id(room.id, agent, "c1"),
        events=[(DONE, {"text": "群里的回答"}, "e1")],
    )

    replies = _reply_events(store)
    assert len(replies) == 1
    payload = replies[0].payload
    assert payload["room_id"] == str(room.id)
    assert payload["room_name"] == "早盘"
    assert payload["message_id"] == str(fact["message"]["id"])
    assert payload["content"] == "群里的回答"

    # 投递规划钩子同时跑：群聊 → room 行，external_ref 指回群消息
    rows = [row for row in store.deliveries if row.consumer_kind == "room"]
    assert len(rows) == 1
    assert rows[0].consumer_id == str(room.id)
    assert rows[0].status == "acked"
    assert rows[0].external_ref == str(fact["message"]["id"])


async def test_agent_reply_deduped_when_listener_repushes_same_batch() -> None:
    store = FakeStore()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    rooms = FakeRoomRepo()
    agent = agent_uuid(1)
    room = await rooms.create_room(owner_user_id=user_uuid(7), name="早盘", agent_ids=[agent])
    batch = room_batch_id(room.id, agent, "c1")
    use_case = AppendTurnEvents(
        conversations,  # type: ignore[arg-type]
        chat,  # type: ignore[arg-type]
        rooms,  # type: ignore[arg-type]
        events=PublishEvent(store, delivery_scope=FakeDeliveryScope()),  # type: ignore[arg-type]
    )
    events = [(DONE, {"text": "看好银行"}, "e1")]

    await use_case.execute(agent_id=agent, batch_id=batch, events=events)
    await use_case.execute(agent_id=agent, batch_id=batch, events=events)

    assert len(_reply_events(store)) == 1
    assert len([row for row in store.deliveries if row.consumer_kind == "room"]) == 1


# -- PlanChannelDeliveries ----------------------------------------------------


def _event(payload: dict, *, event_type: str = AGENT_REPLY_TYPE) -> EventRecord:
    return EventRecord(
        id=11,
        type=event_type,
        severity=2,
        subject_type="agent",
        subject_id=str(agent_uuid(1)),
        payload=payload,
        dedupe_key=uuid.uuid4().hex,
        origin=f"agent:{agent_uuid(1)}",
        trace_id="t-1",
        as_of=NOW,
        created_at=NOW,
    )


async def test_plan_writes_user_row_for_dm_reply() -> None:
    store = FakeStore(session=object())
    contacts = FakeNotificationRepo()
    planner = PlanChannelDeliveries(repo_factory=lambda session: contacts)

    rows = await planner.execute(
        store,  # type: ignore[arg-type]
        _event({"agent_id": str(agent_uuid(1)), "message_id": 99}),
    )

    assert len(rows) == 1
    assert rows[0].consumer_kind == "user"
    assert rows[0].consumer_id == str(user_uuid(7))
    assert rows[0].mode == "targeted"
    assert rows[0].status == "acked"
    assert rows[0].external_ref == "99"
    assert rows[0].payload == {"message_id": 99}
    assert store.deliveries == rows


async def test_plan_skips_platform_agent_without_owner() -> None:
    store = FakeStore(session=object())
    contacts = FakeNotificationRepo()  # agent_uuid(2) 的 owner_user_id 为 None
    planner = PlanChannelDeliveries(repo_factory=lambda session: contacts)

    rows = await planner.execute(
        store,  # type: ignore[arg-type]
        _event({"agent_id": str(agent_uuid(2)), "message_id": 100}),
    )

    assert rows == []
    assert store.deliveries == []


async def test_plan_writes_room_row_for_group_reply() -> None:
    store = FakeStore()
    planner = PlanChannelDeliveries()

    rows = await planner.execute(
        store,  # type: ignore[arg-type]
        _event({"agent_id": str(agent_uuid(1)), "message_id": 7, "room_id": 3}),
    )

    assert [row.consumer_kind for row in rows] == ["room"]
    assert rows[0].consumer_id == "3"
    assert rows[0].external_ref == "7"


@pytest.mark.parametrize("event_type", ["room.message", "room.mention"])
async def test_plan_ignores_room_social_events(event_type: str) -> None:
    """社交事实不是输出事实：拿 room.mention 当通道源会按 @ 人数重复推送。"""
    store = FakeStore(session=object())
    planner = PlanChannelDeliveries(repo_factory=lambda session: FakeNotificationRepo())

    rows = await planner.execute(
        store,  # type: ignore[arg-type]
        _event({"agent_id": str(agent_uuid(1)), "message_id": 1}, event_type=event_type),
    )

    assert rows == []
    assert store.deliveries == []


# -- 通知补账本行 -------------------------------------------------------------


async def test_dispatch_records_notification_delivery(monkeypatch) -> None:
    store = FakeStore(session=FakeSession())

    async def fake_notify_owner(session, event, *, repo=None):
        return Notification(
            recipient_user_id=user_uuid(7),
            kind="risk_warning",
            severity=0,
            title="止损提醒",
            body="600000 触及止损",
            payload={},
            event_id=event.id,
            dedupe_key=event.dedupe_key,
            id=5,
            created_at=NOW,
        )

    monkeypatch.setattr(dispatch, "notify_owner", fake_notify_owner)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    rows = [row for row in store.deliveries if row.consumer_kind == "notification"]
    assert len(rows) == 1
    assert rows[0].consumer_id == str(user_uuid(7))
    assert rows[0].status == "acked"
    assert rows[0].external_ref == "5"
    assert rows[0].payload == {"notification_id": 5}


def _patch_dispatch(
    monkeypatch,
    *,
    created: list[Notification],
    channel_repo: FakeChannelRepo,
) -> None:
    async def fake_notify_owner(session, event, *, repo=None):
        return created

    async def fake_notify_operators(session, event, *, repo=None):
        return []

    monkeypatch.setattr(dispatch, "notify_owner", fake_notify_owner)
    monkeypatch.setattr(dispatch, "notify_operators", fake_notify_operators)
    monkeypatch.setattr(dispatch, "_channel_repo_factory", lambda session: channel_repo)


async def test_dispatch_derives_feishu_row_for_notification_binding(monkeypatch) -> None:
    """有通知绑定的收件人：站内信之外再派生一行飞书待投递（payload=title/body）。"""
    store = FakeStore(session=FakeSession())
    repo = FakeChannelRepo({user_uuid(7): _feishu_binding()})
    _patch_dispatch(monkeypatch, created=[_notification()], channel_repo=repo)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    feishu = [row for row in store.deliveries if row.consumer_kind == FEISHU_CHANNEL]
    assert len(feishu) == 1
    row = feishu[0]
    assert row.consumer_id == "ou_owner"
    assert row.mode == "targeted"
    assert row.status == "delivered"
    assert row.payload == {
        "receive_id_type": "open_id",
        "title": "止损提醒",
        "body": "600000 触及止损",
    }
    assert repo.calls == [(FEISHU_CHANNEL, user_uuid(7))]
    # 站内信的账本行照常落，两个通道各一行且互不覆盖
    assert [r.consumer_kind for r in store.deliveries] == ["notification", FEISHU_CHANNEL]


async def test_dispatch_without_binding_writes_only_notification_row(monkeypatch) -> None:
    """没有绑定不写飞书行：通知只落站内信，不是「漏推」。"""
    store = FakeStore(session=FakeSession())
    repo = FakeChannelRepo()
    _patch_dispatch(monkeypatch, created=[_notification()], channel_repo=repo)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    assert [row.consumer_kind for row in store.deliveries] == ["notification"]
    assert repo.calls == [(FEISHU_CHANNEL, user_uuid(7))]


async def test_dispatch_skips_binding_with_notify_false(monkeypatch) -> None:
    """绑定了飞书但没勾「接收通知」：不派生，站内信照常。"""
    store = FakeStore(session=FakeSession())
    repo = FakeChannelRepo({user_uuid(7): _feishu_binding(notify=False)})
    _patch_dispatch(monkeypatch, created=[_notification()], channel_repo=repo)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    assert [row.consumer_kind for row in store.deliveries] == ["notification"]


async def test_dispatch_keeps_notification_row_when_binding_lookup_fails(
    monkeypatch,
) -> None:
    """绑定查询失败只丢外部行，不能把已经写好的站内信账本行一起丢掉。"""
    store = FakeStore(session=FakeSession())
    repo = FakeChannelRepo(error=RuntimeError("binding query down"))
    _patch_dispatch(monkeypatch, created=[_notification()], channel_repo=repo)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    assert [row.consumer_kind for row in store.deliveries] == ["notification"]
    assert store.deliveries[0].external_ref == "5"


async def test_dispatch_dedupes_feishu_rows_per_open_id(monkeypatch) -> None:
    """同一批两条站内信命中同一绑定（owner 兼任运营者）时只推一条飞书。"""
    store = FakeStore(session=FakeSession())
    repo = FakeChannelRepo({user_uuid(7): _feishu_binding()})
    created = [_notification(nid=5), _notification(nid=6, title="数据新鲜度")]
    _patch_dispatch(monkeypatch, created=created, channel_repo=repo)
    event = _event({"agent_id": str(agent_uuid(1))}, event_type="risk.stop_loss")

    await dispatch.dispatch_on_event(store, event)  # type: ignore[arg-type]

    feishu = [row for row in store.deliveries if row.consumer_kind == FEISHU_CHANNEL]
    assert len(feishu) == 1
    assert feishu[0].payload["title"] == "止损提醒"


async def test_notification_binding_query_requires_user_notify_and_enabled() -> None:
    """仓储查询条件（notify=false 在 SQL 层就被排除，不会走到应用层）。"""
    from sqlalchemy.dialects import postgresql

    from app.notification.infrastructure.channel_repository import SqlChannelRepository

    session = _RecordingSession()
    binding = await SqlChannelRepository(session).notification_binding(  # type: ignore[arg-type]
        channel=FEISHU_CHANNEL, user_id=user_uuid(7)
    )

    assert binding is None
    sql = str(
        session.statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "channel_binding.channel = 'feishu'" in sql
    assert "channel_binding.external_type = 'user'" in sql
    assert "channel_binding.target_kind = 'user'" in sql
    assert f"channel_binding.target_id = '{user_uuid(7)}'" in sql
    assert "channel_binding.notify IS true" in sql
    # `enabled` 必须写裸列才命中部分唯一索引
    # `ux_channel_binding_active_outbound`（roadmap #26）；`IS true` 用不上。
    # 断言整段 WHERE 邻接，避免被 SELECT 列清单里的 `channel_binding.enabled` 假绿。
    assert (
        "channel_binding.notify IS true AND channel_binding.enabled"
        " AND channel_binding.direction IN ('outbound', 'both')"
    ) in sql
    assert "channel_binding.enabled IS true" not in sql
    assert "channel_binding.direction IN ('outbound', 'both')" in sql


# -- 真库：ON CONFLICT DO NOTHING --------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
async def test_add_deliveries_is_idempotent_in_postgres() -> None:
    """唯一键 `(event_id, consumer_kind, consumer_id, mode)` 冲突时静默跳过。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    # 全局池可能被别的用例建在另一个 event loop 上（asyncpg 会抛
    # 「attached to a different loop」），这里自建 NullPool 引擎，用完即释放。
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_scope = async_sessionmaker(engine, expire_on_commit=False)

    dedupe = f"test-event-delivery:{uuid.uuid4().hex}"
    try:
        async with session_scope() as session:
            event_id = (
                await session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, "
                        "payload, dedupe_key, origin, trace_id, as_of) "
                        "VALUES ('agent.reply', 2, 'agent', :subject, '{}'::jsonb, "
                        ":dedupe, 'agent:test', 't', now()) RETURNING id"
                    ),
                    {"subject": str(agent_uuid(1)), "dedupe": dedupe},
                )
            ).scalar_one()
            store = SqlEventStore(session)
            row = NewDelivery(
                event_id=event_id,
                consumer_kind="user",
                consumer_id=str(user_uuid(7)),
                mode="targeted",
                status="acked",
                external_ref="1",
            )

            first = await store.add_deliveries([row])
            second = await store.add_deliveries([row])
            count = (
                await session.execute(
                    text("SELECT count(*) FROM event_delivery WHERE event_id = :event_id"),
                    {"event_id": event_id},
                )
            ).scalar_one()
            await session.execute(
                text("DELETE FROM event_delivery WHERE event_id = :event_id"),
                {"event_id": event_id},
            )
            await session.execute(
                text("DELETE FROM event WHERE dedupe_key = :dedupe"), {"dedupe": dedupe}
            )
    except ProgrammingError:
        pytest.skip("本地库缺 event_delivery（需 alembic upgrade head）")
    except DBAPIError:
        pytest.skip("本地无可用 PG（与其他 *_db 用例同口径）")
    finally:
        await engine.dispose()

    assert (first, second, count) == (1, 0, 1)
