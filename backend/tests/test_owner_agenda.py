"""owner 在日历上给 agent 留一件事（item 127）。

要证明的不是「多了一张备忘」：`wake=true` 的那条必须在 `due_at` **真的叫醒 agent**，
而且走的是既有那一套派发（普通议程 → `agent.agenda_due`），不是另写的定时器。
所以这里用 `test_schedule_events` 的同一组替身（`FakeAgentRepo` + `FakeEventStore`），
把时钟注入成 `AFTER_DUE`。

另覆盖：`wake=false` 到点只落 done 不投事件、幂等（同一 owner/agent/时点/标题只留一条）、
时区守门（naive / +09:00 一律拒）、删除权限（agent 自己写的 403、别人的 404）、
以及日历读侧的 `kind=owner_agenda` 与 `created_by`。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.agent.application.calendar import GetCalendar, entry_item
from app.agent.application.wake import AgendaDispatcher
from app.agent.application.workspace import (
    AddOwnerAgenda,
    DeleteOwnerAgenda,
    owner_due_at,
)
from app.agent.domain.agenda_origin import (
    is_owner_origin,
    is_wake_muted,
    owner_origin,
    owner_user_id,
)
from app.agent.domain.calendar import CalendarEntry, CalendarEntryKind, agenda_entry_kind
from app.agent.domain.models import AgendaKind, AgendaStatus
from app.shared.events.domain.render import render_event
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid, user_uuid
from tests.test_schedule_events import (
    AFTER_DUE,
    DUE,
    NOW,
    FakeAgentRepo,
    FakeEventStore,
)

OWNER = user_uuid(2)


async def _leave(repo, **overrides) -> dict:
    kwargs = {
        "agent_id": agent_uuid(1),
        "owner_user_id": OWNER,
        "title": "明早开盘看竞价",
        "body": "盯 600000 的集合竞价，量能不到昨天的六成就算了。",
        "due_at": DUE,
        "now": NOW,
    }
    kwargs.update(overrides)
    return await AddOwnerAgenda(repo).execute(**kwargs)


# ------------------------------------------------------------------ origin 编码


def test_owner_origin_round_trip() -> None:
    assert owner_origin(OWNER) == f"owner:{OWNER}"
    assert owner_origin(OWNER, wake=False) == f"owner:{OWNER};nowake"
    assert is_owner_origin(f"owner:{OWNER}") and is_owner_origin(f"owner:{OWNER};nowake")
    assert not is_owner_origin(f"agent:{agent_uuid(1)}") and not is_owner_origin("human:2")
    assert owner_user_id(f"owner:{OWNER};nowake") == OWNER
    assert owner_user_id(f"agent:{agent_uuid(1)}") is None
    assert is_wake_muted(f"owner:{OWNER};nowake") and not is_wake_muted(f"owner:{OWNER}")


def test_agenda_entry_kind_separates_owner_from_agent() -> None:
    """三类来源各有自己的日历 kind：人留的不能被算成 agent 的议程或唤醒。"""
    assert agenda_entry_kind(f"owner:{OWNER}") is CalendarEntryKind.OWNER_AGENDA
    assert agenda_entry_kind(f"owner:{OWNER};nowake") is CalendarEntryKind.OWNER_AGENDA
    assert agenda_entry_kind(f"agent:{agent_uuid(7)}") is CalendarEntryKind.AGENDA
    assert agenda_entry_kind(f"agent:{agent_uuid(7)};schedule=schedule.reflect") is CalendarEntryKind.WAKE


# ------------------------------------------------------------------ 写入


async def test_owner_entry_is_written_as_owner_origin_agenda() -> None:
    repo = FakeAgentRepo()
    fact = await _leave(repo)

    assert fact["created"] is True
    assert fact["created_by"] == f"owner:{OWNER}"
    assert fact["wake"] is True
    assert fact["due_at"] == "2026-11-23T15:30:00+08:00"
    item = repo.agenda[fact["agenda_id"]]
    assert item.agent_id == agent_uuid(1)
    assert item.question == "明早开盘看竞价"  # title 进 question：日历与事件标题都用它
    assert item.body and item.body.startswith("盯 600000")
    assert item.status is AgendaStatus.PENDING
    assert item.kind is AgendaKind.PLAN


async def test_same_owner_same_slot_same_title_is_idempotent() -> None:
    """重复提交（双击 / 前端重试）不该变成两次唤醒；换标题就是另一件事。"""
    repo = FakeAgentRepo()
    first = await _leave(repo)
    second = await _leave(repo)

    assert second["created"] is False
    assert second["agenda_id"] == first["agenda_id"]
    assert len(repo.agenda) == 1

    other = await _leave(repo, title="明早开盘看竞价（补充）")
    assert other["created"] is True
    assert len(repo.agenda) == 2


async def test_due_at_must_be_aware_and_cn_or_utc() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(InvalidArgument, match="时区"):
        await _leave(repo, due_at=datetime(2026, 11, 23, 15, 30))
    # 别的偏移（+09:00）也拒：同一条提醒不能因为调用方时区不同而在错的时刻叫醒 agent
    with pytest.raises(InvalidArgument, match="只接受"):
        await _leave(
            repo,
            due_at=datetime(2026, 11, 23, 15, 30, tzinfo=timezone(timedelta(hours=9))),
        )
    assert repo.agenda == {}  # 校验失败不留半条


async def test_utc_due_at_is_accepted_as_the_same_instant() -> None:
    repo = FakeAgentRepo()
    fact = await _leave(repo, due_at=DUE.astimezone(UTC))
    assert fact["created"] is True
    assert repo.agenda[fact["agenda_id"]].due_at == DUE  # 同一时刻，落库时区不影响比较


async def test_title_and_body_limits_and_window() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(InvalidArgument, match="title 必填"):
        await _leave(repo, title="   ")
    with pytest.raises(InvalidArgument, match="title 最多 40 字"):
        await _leave(repo, title="标" * 41)
    with pytest.raises(InvalidArgument, match="body 最多 2000 字"):
        await _leave(repo, body="文" * 2001)
    with pytest.raises(InvalidArgument, match="必须晚于当前时间"):
        await _leave(repo, due_at=NOW - timedelta(minutes=1))
    with pytest.raises(InvalidArgument, match="最远 30 天"):
        owner_due_at(NOW + timedelta(days=31), now=NOW)


# ------------------------------------------------------------------ 到点真的唤醒


async def test_owner_entry_wakes_the_agent_at_due_time() -> None:
    """item 127 的核心：到点真的叫醒它，走的是既有 `agent.agenda_due` 那套派发。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "agent.*")
    long_body = "正文" * 200  # 400 字，超过事件摘要上限：证明整段随 payload 交给 agent
    fact = await _leave(repo, body=long_body)

    # 到点前不投
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE - timedelta(minutes=5)) == 0
    assert store.events == [] and store.wakes == []

    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    assert store.types() == ["agent.agenda_due"]
    event = store.events[0]
    assert event.subject_type == "agenda" and event.subject_id == str(fact["agenda_id"])
    assert event.payload["from_owner"] is True
    assert event.payload["created_by"] == f"owner:{OWNER}"
    assert event.payload["question"] == "明早开盘看竞价"
    assert event.payload["body"] == long_body  # 正文完整，不被摘要口径截断
    assert [wake.agent_id for wake in store.wakes] == [agent_uuid(1)]  # 订阅的 agent 真的入队了
    assert repo.agenda[fact["agenda_id"]].status is AgendaStatus.DUE

    # 同一条议程只叫一次（dedupe_key = agenda_due:{id}）
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 0
    assert len(store.wakes) == 1


async def test_wake_false_marks_done_without_waking() -> None:
    """关了唤醒：到点只把这条议程收掉，不投事件、不入队。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "agent.*")
    fact = await _leave(repo, wake=False)
    assert fact["created_by"] == f"owner:{OWNER};nowake"

    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 0
    assert store.events == [] and store.wakes == []
    assert repo.agenda[fact["agenda_id"]].status is AgendaStatus.DONE


def test_owner_agenda_due_is_rendered_as_a_user_message() -> None:
    """事件标题要说清「人留的」，摘要优先正文——这是 agent 在活动流里看到的那一行。"""
    title, summary = render_event(
        "agent.agenda_due",
        {
            "question": "明早开盘看竞价",
            "kind": "plan",
            "created_by": f"owner:{OWNER}",
            "from_owner": True,
            "body": "盯 600000 的集合竞价。",
        },
    )
    assert title.startswith("用户留言 · 明早开盘看竞价")
    assert summary == "盯 600000 的集合竞价。"
    # agent 自排的议程不变
    title, _ = render_event("agent.agenda_due", {"question": "复盘", "kind": "review"})
    assert title == "复盘议程 · 复盘"


# ------------------------------------------------------------------ 删除与权限


async def test_owner_can_delete_own_entry_only() -> None:
    repo = FakeAgentRepo()
    fact = await _leave(repo)
    await DeleteOwnerAgenda(repo).execute(
        agent_id=agent_uuid(1), owner_user_id=OWNER, agenda_id=fact["agenda_id"]
    )
    assert repo.agenda == {}

    # agent 自己排的议程：人不能替它删（403，不是 404——它确实在我的 agent 名下）
    own = await repo.create_agenda(
        agent_id=agent_uuid(1), kind=AgendaKind.REVIEW, question="复盘", due_at=DUE, created_by=f"agent:{agent_uuid(1)}"
    )
    with pytest.raises(Forbidden, match="只能删除自己"):
        await DeleteOwnerAgenda(repo).execute(
            agent_id=agent_uuid(1), owner_user_id=OWNER, agenda_id=own.id
        )
    assert own.id in repo.agenda

    # 别人的议程 / 不属于这个 agent / 别人留的：一律 404
    with pytest.raises(NotFound):
        await DeleteOwnerAgenda(repo).execute(
            agent_id=agent_uuid(1), owner_user_id=OWNER, agenda_id=own.id + 99
        )
    with pytest.raises(NotFound):
        await DeleteOwnerAgenda(repo).execute(
            agent_id=agent_uuid(2), owner_user_id=OWNER, agenda_id=own.id
        )
    stranger = await repo.create_agenda(
        agent_id=agent_uuid(1), kind=AgendaKind.PLAN, question="别人的留言", due_at=DUE, created_by="owner:9"
    )
    with pytest.raises(NotFound):
        await DeleteOwnerAgenda(repo).execute(
            agent_id=agent_uuid(1), owner_user_id=OWNER, agenda_id=stranger.id
        )


# ------------------------------------------------------------------ 读接口


async def test_calendar_entry_carries_owner_kind_and_created_by() -> None:
    entry = CalendarEntry(
        kind=CalendarEntryKind.OWNER_AGENDA,
        entry_id="agenda:11",
        agent_id=agent_uuid(1),
        agent_name="ag1",
        title="明早开盘看竞价",
        at=DUE,
        status=str(AgendaStatus.PENDING),
        source="agenda_item",
        created_by=f"owner:{OWNER}",
    )
    payload = entry_item(entry)
    assert payload["kind"] == "owner_agenda"
    assert payload["created_by"] == f"owner:{OWNER}"
    assert payload["status"] == "未到期"


# ------------------------------------------------------------------ 路由层（归属）


class _FakeSession:
    """`session_scope()` 的替身：仓储构造函数只把它存成属性，不会碰它。"""

    async def commit(self) -> None:
        return None


@asynccontextmanager
async def _fake_scope():
    yield _FakeSession()


class _FakeUser:
    username = "alice"

    class user:
        id = 7


async def test_route_404s_before_touching_other_peoples_agent(monkeypatch):
    """别人的 / 不存在的 agent：先钉归属，抛 404，绝不写库。"""
    from app.identity.api import user_routes as routes

    class _GetMyAgent:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, owner_user_id: int, agent_id: int, *, include_deleted=True):
            raise NotFound("agent 不存在", code="agent.not_owned")

    monkeypatch.setattr(routes, "GetMyAgent", _GetMyAgent)
    monkeypatch.setattr(routes, "session_scope", _fake_scope)

    body = routes.OwnerCalendarEntryBody(
        title="留给它的一句话", due_at=DUE, wake=True
    )
    with pytest.raises(NotFound):
        await routes.create_my_agent_calendar_entry(user=_FakeUser(), agent_id=agent_uuid(99), body=body)
    with pytest.raises(NotFound):
        await routes.delete_my_agent_calendar_entry(
            user=_FakeUser(), agent_id=agent_uuid(99), agenda_id=1
        )


async def test_route_passes_user_as_owner_and_audits(monkeypatch):
    """路由把登录用户当 owner 传给用例，并落一条 append-only 审计。"""
    from app.identity.api import user_routes as routes

    captured: dict[str, object] = {}
    audits: list[object] = []

    class _GetMyAgent:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, owner_user_id: int, agent_id: int, *, include_deleted=True):
            captured["owner_check"] = (owner_user_id, agent_id)

    class _AddOwnerAgenda:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, **kwargs):
            captured["kwargs"] = kwargs
            return {
                "agenda_id": 5,
                "title": kwargs["title"],
                "body": kwargs.get("body"),
                "due_at": "2026-11-23T15:30:00+08:00",
                "wake": kwargs["wake"],
                "created_by": "owner:7",
                "status": "pending",
                "created": True,
            }

    async def _audit(session, record):
        audits.append(record)

    monkeypatch.setattr(routes, "GetMyAgent", _GetMyAgent)
    monkeypatch.setattr(routes, "AddOwnerAgenda", _AddOwnerAgenda)
    monkeypatch.setattr(routes, "audit_record", _audit)
    monkeypatch.setattr(routes, "session_scope", _fake_scope)

    body = routes.OwnerCalendarEntryBody(
        title="留给它的一句话", body="正文", due_at=DUE, wake=True
    )
    payload = await routes.create_my_agent_calendar_entry(
        user=_FakeUser(), agent_id=agent_uuid(3), body=body
    )
    assert payload["data"]["agenda_id"] == 5
    assert captured["owner_check"] == (7, agent_uuid(3))
    assert captured["kwargs"]["owner_user_id"] == 7
    assert captured["kwargs"]["agent_id"] == agent_uuid(3)
    assert captured["kwargs"]["wake"] is True
    record = audits[0]
    assert record.actor_type == "owner"
    assert record.actor_id == "alice"
    assert record.action == "calendar.entry_create"
    assert record.subject_type == "agenda"
    assert record.subject_id == "5"


async def test_calendar_read_buckets_owner_entry_on_its_due_date() -> None:
    """留完立刻能在对应日期看到：读侧按 due_at 的北京日期分桶。"""

    class _Repo:
        async def collect_entries(self, *, agent_ids, start, end):
            return [
                CalendarEntry(
                    kind=CalendarEntryKind.OWNER_AGENDA,
                    entry_id="agenda:11",
                    agent_id=agent_uuid(1),
                    agent_name="ag1",
                    title="明早开盘看竞价",
                    at=DUE,
                    status="pending",
                    source="agenda_item",
                    created_by=f"owner:{OWNER}",
                )
            ]

        async def collect_stats(self, *, agent_ids, start, end):
            return {}

    result = await GetCalendar(_Repo()).execute(
        [1], start=DUE.astimezone(CN_TZ).date(), end=DUE.astimezone(CN_TZ).date()
    )
    entries = result.fact["days"][0]["entries"]
    assert [item["kind"] for item in entries] == ["owner_agenda"]
    assert entries[0]["created_by"] == f"owner:{OWNER}"
