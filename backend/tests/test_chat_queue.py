"""服务端对话队列领域规则与派发用例（无数据库、无框架）。

真库 SQL / 路由契约见 `tests/test_chat_queue_db.py`。这里钉住：
- 严格顺序：队首未处理不能越过，不并发派发；
- 合并只在单聊 `merged` 且预算内；不截断、不跳条；
- 合并内容格式与 `prompt_claim.merged_payload` 对齐并保留源消息/batch/directive；
- 失败可重试、未派发可取消；不存在 pause / steer / resume 概念。
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agent.application.chat_queue import (
    CancelChatQueueItem,
    DispatchChatQueue,
    ListChatQueue,
    RetryChatQueueItem,
    build_directive_event,
)
from app.agent.domain.chat_queue import (
    ChatQueueError,
    ChatQueueItem,
    dm_idempotency_key,
    ensure_transition,
    merge_message_cost,
    plan_dispatch_group,
    render_merged_content,
    room_idempotency_key,
)
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound

AGENT = uuid.UUID("11111111-1111-1111-1111-111111111111")
NOW = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)


def make_item(
    id: int,
    content: str,
    *,
    status: str = "queued",
    scope: str = "dm",
    mode: str = "one-by-one",
    agent_id: uuid.UUID = AGENT,
    room_id: int | None = None,
    client_message_id: str | None = None,
    created_at: datetime | None = None,
) -> ChatQueueItem:
    return ChatQueueItem(
        id=id,
        agent_id=agent_id,
        scope=scope,
        idempotency_key=f"k-{id}",
        content=content,
        queue_mode=mode,
        status=status,
        room_id=room_id,
        client_message_id=client_message_id or f"cm-{id}",
        chat_message_id=id if scope == "dm" else None,
        room_message_id=id if scope == "room" else None,
        batch_id=f"turn-cm-{id}" if scope == "dm" else f"room{room_id}-cm-{id}-{agent_id}",
        created_at=created_at or NOW,
    )


class FakeQueue:
    """内存队列：只实现 port 语义；scope 异常时回滚到进入前快照。"""

    def __init__(self, items: list[ChatQueueItem], *, busy: bool = False) -> None:
        self.items = {item.id: item for item in items if item.id is not None}
        self.busy = busy
        self.emitted: list[dict] = []
        self.next_event_id = 100

    def snapshot(self) -> dict[int, ChatQueueItem]:
        return dict(self.items)

    def restore(self, snap: dict[int, ChatQueueItem]) -> None:
        self.items = snap

    async def ensure_item(self, item: ChatQueueItem, *, now=None) -> tuple[ChatQueueItem, bool]:
        for existing in self.items.values():
            if existing.idempotency_key == item.idempotency_key:
                return existing, False
        new_id = max(self.items, default=0) + 1
        stored = replace(item, id=new_id)
        self.items[new_id] = stored
        return stored, True

    async def get_item(self, item_id: int) -> ChatQueueItem | None:
        return self.items.get(item_id)

    async def get_item_by_key(self, key: str) -> ChatQueueItem | None:
        return next((i for i in self.items.values() if i.idempotency_key == key), None)

    async def list_items(
        self,
        *,
        agent_id=None,
        scope=None,
        room_id=None,
        statuses=None,
        after_id=None,
        limit=50,
    ) -> list[ChatQueueItem]:
        rows = sorted(self.items.values(), key=lambda i: i.id or 0)
        if agent_id is not None:
            rows = [i for i in rows if i.agent_id == agent_id]
        if scope is not None:
            rows = [i for i in rows if i.scope == scope]
        if room_id is not None:
            rows = [i for i in rows if i.room_id == room_id]
        if statuses:
            rows = [i for i in rows if i.status in statuses]
        if after_id is not None:
            rows = [i for i in rows if (i.id or 0) > after_id]
        return rows[:limit]

    async def lock_agent(self, agent_id: uuid.UUID) -> None:
        return None

    async def try_lock_agent(self, agent_id: uuid.UUID) -> bool:
        return True

    async def expire_claims(self, agent_id: uuid.UUID, *, now, max_attempts: int) -> list[ChatQueueItem]:
        changed = []
        for item in list(self.items.values()):
            if (
                item.agent_id == agent_id
                and item.status == "claimed"
                and item.lease_until is not None
                and item.lease_until <= now
            ):
                if item.attempts >= max_attempts:
                    updated = replace(
                        item,
                        status="failed",
                        error_code="chat.queue_dispatch_failed",
                        error_message="队列派发多次中断，已停止自动重试",
                        lease_until=None,
                        claimed_at=None,
                    )
                else:
                    updated = replace(item, status="queued", lease_until=None, claimed_at=None)
                self.items[item.id] = updated
                changed.append(updated)
        return changed

    async def agent_has_open_work(self, agent_id: uuid.UUID, *, now) -> bool:
        return self.busy

    async def claim_items(self, ids: list[int], *, now, lease_seconds: int) -> list[ChatQueueItem]:
        out = []
        for item_id in ids:
            item = self.items.get(item_id)
            if item is None or item.status != "queued":
                continue
            updated = replace(
                item,
                status="claimed",
                attempts=item.attempts + 1,
                claimed_at=now,
                lease_until=now + timedelta(seconds=lease_seconds),
            )
            self.items[item_id] = updated
            out.append(updated)
        return out

    async def mark_sent(
        self, ids: list[int], *, dispatch_batch_id: str, event_id: int | None, now
    ) -> list[ChatQueueItem]:
        out = []
        for item_id in ids:
            item = self.items.get(item_id)
            if item is None or item.status != "claimed":
                continue
            updated = replace(
                item,
                status="sent",
                dispatch_batch_id=dispatch_batch_id,
                event_id=event_id,
                sent_at=now,
                lease_until=None,
            )
            self.items[item_id] = updated
            out.append(updated)
        return out

    async def mark_failed(self, ids: list[int], *, code: str, message: str, now) -> list[ChatQueueItem]:
        out = []
        for item_id in ids:
            item = self.items.get(item_id)
            if item is None or item.status not in {"claimed", "queued"}:
                continue
            updated = replace(
                item,
                status="failed",
                error_code=code,
                error_message=message[:500],
                lease_until=None,
                claimed_at=None,
            )
            self.items[item_id] = updated
            out.append(updated)
        return out

    async def cancel_item(self, item_id: int, *, now) -> ChatQueueItem | None:
        item = self.items.get(item_id)
        if item is None or item.status not in {"queued", "failed"}:
            return None
        updated = replace(item, status="cancelled", cancelled_at=now)
        self.items[item_id] = updated
        return updated

    async def retry_item(self, item_id: int, *, now) -> ChatQueueItem | None:
        item = self.items.get(item_id)
        if item is None or item.status != "failed":
            return None
        updated = replace(
            item,
            status="queued",
            attempts=0,
            error_code=None,
            error_message=None,
            lease_until=None,
            claimed_at=None,
        )
        self.items[item_id] = updated
        return updated

    async def list_recoverable_agent_ids(self, *, now, limit: int = 200) -> list[uuid.UUID]:
        ids: list[uuid.UUID] = []
        for item in self.items.values():
            recoverable = item.status == "queued" or (
                item.status == "claimed"
                and item.lease_until is not None
                and item.lease_until <= now
            )
            if recoverable and item.agent_id not in ids:
                ids.append(item.agent_id)
        return ids[:limit]


class FakeEvents:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.fail = fail
        self.events: list = []
        self.next_id = 500

    async def execute(self, event, *, now=None, commit=True):
        if self.fail is not None:
            raise self.fail
        self.next_id += 1
        event_id = self.next_id
        self.events.append(event)
        return SimpleNamespace(
            event=SimpleNamespace(id=event_id), woken_agents=[event.subject_id]
        )


def scope_factory(queue: FakeQueue, events: FakeEvents):
    @asynccontextmanager
    async def factory():
        snap = queue.snapshot()
        try:
            yield SimpleNamespace(queue=queue, events=events)
        except Exception:
            queue.restore(snap)
            raise

    return factory


# ----------------------------------------------------------- 领域规则


def test_merge_cost_and_render_preserve_sources_and_separator() -> None:
    first = make_item(1, "第一条", mode="merged", created_at=datetime(2026, 12, 18, 0, 0, 1, tzinfo=UTC))
    second = make_item(2, "第二条", mode="merged", created_at=datetime(2026, 12, 18, 0, 0, 2, tzinfo=UTC))
    assert merge_message_cost(["abc", "de"]) == (3 + 40) + (2 + 40 + 2)
    rendered = render_merged_content([first, second])
    assert rendered == "[2026-12-18T08:00:01+08:00] 第一条\n\n[2026-12-18T08:00:02+08:00] 第二条"
    assert render_merged_content([replace(make_item(3, "无时间"), created_at=None)]) == "[时间未知] 无时间"


def test_plan_merged_dm_stops_at_budget_and_never_skips_or_truncates() -> None:
    pending = [
        make_item(1, "a" * 100, mode="merged"),
        make_item(2, "b" * 100, mode="merged"),
        make_item(3, "c" * 100, mode="merged"),
    ]
    # 100+40 + 2+100+40 = 282；再加第三条 → 424 > 400
    group = plan_dispatch_group(pending, max_chars=400)
    assert [i.id for i in group] == [1, 2]
    assert render_merged_content(group).endswith("b" * 100)
    assert len(group[0].content) == 100 and len(group[1].content) == 100

    # 第二条阻塞（claimed）时就停在第一条，不跳到第三条
    blocked = [pending[0], replace(pending[1], status="claimed"), pending[2]]
    assert [i.id for i in plan_dispatch_group(blocked, max_chars=10_000)] == [1]

    # 队首非 queued：不派发
    assert plan_dispatch_group(
        [replace(pending[0], status="failed"), pending[1]], max_chars=10_000
    ) == []
    assert plan_dispatch_group(
        [replace(pending[0], status="claimed"), pending[1]], max_chars=10_000
    ) == []


def test_plan_never_merges_one_by_one_room_agent_or_non_room() -> None:
    one_by_one = [
        make_item(1, "a", mode="one-by-one"),
        make_item(2, "b", mode="one-by-one"),
    ]
    assert [i.id for i in plan_dispatch_group(one_by_one, max_chars=10_000)] == [1]

    room = [
        make_item(1, "a", mode="merged", scope="room", room_id=7),
        make_item(2, "b", mode="merged", scope="room", room_id=7),
    ]
    assert [i.id for i in plan_dispatch_group(room, max_chars=10_000)] == [1]

    other_agent = uuid.UUID("22222222-2222-2222-2222-222222222222")
    mixed = [
        make_item(1, "a", mode="merged"),
        make_item(2, "b", mode="merged", agent_id=other_agent),
        make_item(3, "c", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(mixed, max_chars=10_000)] == [1]

    mixed_mode = [
        make_item(1, "a", mode="merged"),
        make_item(2, "b", mode="one-by-one"),
        make_item(3, "c", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(mixed_mode, max_chars=10_000)] == [1]


def test_build_merged_directive_keeps_source_ids_and_rejects_oversize() -> None:
    group = [
        make_item(1, "第一条", mode="merged", client_message_id="cm-1"),
        make_item(2, "第二条", mode="merged", client_message_id="cm-2"),
    ]
    event = build_directive_event(group, agent_id=AGENT)
    assert event.type == "human.directive"
    assert event.dedupe_key == "directive:2"
    assert event.payload["message_id"] == 2
    assert event.payload["merged_message_ids"] == [1, 2]
    assert event.payload["merged_batch_ids"] == ["turn-cm-1", "turn-cm-2"]
    assert event.payload["content"] == render_merged_content(group)
    assert [d["message_id"] for d in event.payload["directives"]] == [1, 2]
    assert [d["content"] for d in event.payload["directives"]] == ["第一条", "第二条"]

    room_group = [make_item(9, "群里", scope="room", room_id=7)]
    room_event = build_directive_event(room_group, agent_id=AGENT)
    assert room_event.dedupe_key == f"room-directive:9:{AGENT}"
    assert room_event.payload["message_id"] == 9
    assert "attachments" not in room_event.payload

    oversize = [
        make_item(1, "a" * 3000, mode="merged"),
        make_item(2, "b" * 2000, mode="merged"),
    ]
    with pytest.raises(InvalidArgument) as exc:
        build_directive_event(oversize, agent_id=AGENT)
    assert exc.value.code == "chat.queue_merged_too_long"
    assert "截断" in exc.value.message


def test_transitions_and_idempotency_keys() -> None:
    transitions = {
        "queued": {"claimed", "failed", "cancelled"},
        "claimed": {"sent", "queued", "failed"},
        "failed": {"queued", "cancelled"},
        "sent": set(),
        "cancelled": set(),
    }
    for source, targets in transitions.items():
        for target in ("queued", "claimed", "sent", "failed", "cancelled"):
            item = make_item(1, "x", status=source)
            if target in targets:
                ensure_transition(item, target)
            else:
                with pytest.raises(ChatQueueError):
                    ensure_transition(item, target)
    assert dm_idempotency_key(AGENT, "cm-1", 5) == f"dm:{AGENT}:cm-1"
    assert dm_idempotency_key(AGENT, None, 5) == f"dm:{AGENT}:message:5"
    assert room_idempotency_key(7, AGENT, "cm-1", 3) == f"room:7:{AGENT}:cm-1"
    assert room_idempotency_key(7, AGENT, None, 3) == f"room:7:{AGENT}:message:3"


# ----------------------------------------------------------- 派发用例


@pytest.mark.asyncio
async def test_dispatch_sends_head_once_and_stops_when_agent_busy() -> None:
    queue = FakeQueue(
        [
            make_item(1, "一"),
            make_item(2, "二"),
        ]
    )
    events = FakeEvents()
    scopes = scope_factory(queue, events)
    dispatch = DispatchChatQueue(scopes, now_fn=lambda: NOW)

    result = await dispatch.execute(AGENT)
    assert result["dispatched"] is True
    assert result["queue_item_ids"] == [1]
    assert result["merged"] is False
    assert [i["id"] for i in result["items"]] == [1]
    assert result["items"][0]["status"] == "sent"
    assert len(events.events) == 1
    assert events.events[0].payload["content"] == "一"

    queue.busy = True
    busy = await dispatch.execute(AGENT)
    assert busy == {"agent_id": str(AGENT), "dispatched": False, "reason": "busy"}
    assert events.events[-1].payload["content"] == "一"

    # 新监听器/新会话只知道 durable 队列：agent 空闲后第二条才派发（重启恢复同路径）
    queue.busy = False
    second = await dispatch.execute(AGENT)
    assert second["dispatched"] is True
    assert [i["id"] for i in second["items"]] == [2]
    assert [e.payload["content"] for e in events.events] == ["一", "二"]


@pytest.mark.asyncio
async def test_dispatch_failure_marks_failed_and_retry_can_redispatch() -> None:
    queue = FakeQueue([make_item(1, "会失败")], busy=True)
    events = FakeEvents()
    # blocked by busy 时事件不会调用；改为失败事件
    events.fail = InvalidArgument("合并消息超过上限", code="chat.queue_merged_too_long")
    # 绕过 planner 预算，让 build_directive_event 在 claim 之后抛 DomainError
    dispatch = DispatchChatQueue(
        scope_factory(queue, events), max_chars=10_000, now_fn=lambda: NOW
    )
    queue.busy = False
    # 人为超长内容（>4000）虽不会入队，但这里模拟业务校验在发布前失败
    queue.items[1] = replace(queue.items[1], content="x" * 4001)
    # planner 会因成本 4041 > 10000? 不会；build 阶段抛 InvalidArgument(chat.queue_merged_too_long)
    result = await dispatch.execute(AGENT)
    assert result["dispatched"] is False
    assert result["reason"] == "failed"
    assert result["error"]["code"] == "chat.queue_merged_too_long"
    assert queue.items[1].status == "failed"
    assert queue.items[1].error_code == "chat.queue_merged_too_long"
    # 失败路径走 mark_failed，不计新的 claim 尝试次数（回滚后 attempts 归 0）
    assert queue.items[1].attempts == 0
    assert events.events == []

    events.fail = None
    queue.items[1] = replace(queue.items[1], content="重试成功")
    retried = await RetryChatQueueItem(queue, now_fn=lambda: NOW).execute(1, agent_id=AGENT)
    assert retried["queued"] is True
    assert retried["item"]["status"] == "queued"
    assert retried["item"]["attempts"] == 0
    sent = await dispatch.execute(AGENT)
    assert sent["dispatched"] is True
    assert queue.items[1].status == "sent"
    assert len(events.events) == 1


@pytest.mark.asyncio
async def test_cancel_retry_list_state_machine_and_isolation() -> None:
    other = uuid.UUID("22222222-2222-2222-2222-222222222222")
    queue = FakeQueue(
        [
            make_item(1, "已发送", status="sent"),
            make_item(2, "待派发"),
            make_item(3, "失败项", status="failed"),
            make_item(4, "别的 agent", agent_id=other),
        ]
    )
    cancel = CancelChatQueueItem(queue, now_fn=lambda: NOW)
    retry = RetryChatQueueItem(queue, now_fn=lambda: NOW)

    with pytest.raises(NotFound) as nf:
        await cancel.execute(999, agent_id=AGENT)
    assert nf.value.code == "chat.queue_not_found"
    with pytest.raises(NotFound):
        await cancel.execute(4, agent_id=AGENT)
    with pytest.raises(Conflict) as sent:
        await cancel.execute(1, agent_id=AGENT)
    assert sent.value.code == "chat.queue_already_sent"

    cancelled = await cancel.execute(2, agent_id=AGENT)
    assert cancelled["cancelled"] is True
    assert cancelled["item"]["status"] == "cancelled"
    again = await cancel.execute(2, agent_id=AGENT)
    assert again["cancelled"] is False and again["reason"] == "already_cancelled"
    with pytest.raises(Conflict) as cannot_retry:
        await retry.execute(2, agent_id=AGENT)
    assert cannot_retry.value.code == "chat.queue_cancelled"

    failed_retry = await retry.execute(3, agent_id=AGENT)
    assert failed_retry["item"]["status"] == "queued"
    with pytest.raises(Conflict) as not_failed:
        await retry.execute(3, agent_id=AGENT)
    assert not_failed.value.code == "chat.queue_not_failed"

    listed = await ListChatQueue(queue).execute(agent_id=AGENT)
    assert [i["id"] for i in listed["items"]] == [3]
    assert listed["count"] == 1
    with pytest.raises(InvalidArgument):
        await ListChatQueue(queue).execute(agent_id=AGENT, statuses=["paused"])
