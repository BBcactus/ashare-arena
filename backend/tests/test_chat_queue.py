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

from app.agent.application.chat import ATTACHMENT_PLACEHOLDER
from app.agent.application.chat_queue import (
    CancelChatQueueItem,
    DispatchChatQueue,
    EditChatQueueItem,
    ListChatQueue,
    PromoteChatQueueItem,
    RetryChatQueueItem,
    build_directive_event,
)
from app.agent.domain.chat_queue import (
    MAX_PRIORITY_ITEMS_PER_AGENT,
    ChatQueueAgentState,
    ChatQueueError,
    ChatQueueItem,
    dm_idempotency_key,
    ensure_transition,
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
    version: int = 0,
    priority_order: int | None = None,
    attachments: list[dict] | None = None,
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
        version=version,
        priority_order=priority_order,
        attachments=list(attachments or []),
    )


class FakeQueue:
    """内存队列：只实现 port 语义；scope 异常时回滚到进入前快照。"""

    def __init__(
        self,
        items: list[ChatQueueItem],
        *,
        busy: bool = False,
        listener_online: bool = True,
        agent_status: str = "active",
        agent_exists: bool = True,
        agent_deleted: bool = False,
    ) -> None:
        self.items = {item.id: item for item in items if item.id is not None}
        self.busy = busy
        self.listener_online = listener_online
        self.agent_status = agent_status
        self.agent_exists = agent_exists
        self.agent_deleted = agent_deleted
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
        rows = sorted(
            self.items.values(),
            key=lambda i: (i.priority_order is None, i.priority_order or 0, i.id or 0),
        )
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
                        version=item.version + 1,
                        error_code="chat.queue_dispatch_failed",
                        error_message="队列派发多次中断，已停止自动重试",
                        lease_until=None,
                        claimed_at=None,
                    )
                else:
                    updated = replace(
                        item,
                        status="queued",
                        version=item.version + 1,
                        lease_until=None,
                        claimed_at=None,
                    )
                self.items[item.id] = updated
                changed.append(updated)
        return changed

    async def agent_has_open_work(self, agent_id: uuid.UUID, *, now) -> bool:
        return self.busy

    async def agent_delivery_state(
        self, agent_id: uuid.UUID, *, now
    ) -> ChatQueueAgentState:
        return ChatQueueAgentState(
            exists=self.agent_exists,
            status=self.agent_status if self.agent_exists else None,
            deleted_at=now if self.agent_deleted else None,
            listener_last_seen_at=now if self.listener_online else None,
            has_open_work=await self.agent_has_open_work(agent_id, now=now),
        )

    async def claim_items(self, ids: list[int], *, now, lease_seconds: int) -> list[ChatQueueItem]:
        out = []
        for item_id in ids:
            item = self.items.get(item_id)
            if item is None or item.status != "queued":
                continue
            updated = replace(
                item,
                status="claimed",
                version=item.version + 1,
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
                version=item.version + 1,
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
                version=item.version + 1,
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
        updated = replace(item, status="cancelled", version=item.version + 1, cancelled_at=now)
        self.items[item_id] = updated
        return updated

    async def retry_item(self, item_id: int, *, now) -> ChatQueueItem | None:
        item = self.items.get(item_id)
        if item is None or item.status != "failed":
            return None
        updated = replace(
            item,
            status="queued",
            version=item.version + 1,
            attempts=0,
            error_code=None,
            error_message=None,
            lease_until=None,
            claimed_at=None,
        )
        self.items[item_id] = updated
        return updated

    async def update_queued_content(
        self, item_id: int, *, content: str, expected_version: int, now
    ) -> ChatQueueItem | None:
        item = self.items.get(item_id)
        if item is None or item.status != "queued" or item.version != expected_version:
            return None
        updated = replace(
            item, content=content, version=item.version + 1, updated_at=now
        )
        self.items[item_id] = updated
        return updated

    async def promote_item(
        self, item_id: int, *, agent_id: uuid.UUID, expected_version: int, now
    ) -> ChatQueueItem | None:
        item = self.items.get(item_id)
        if (
            item is None
            or item.agent_id != agent_id
            or item.status != "queued"
            or item.priority_order is not None
            or item.version != expected_version
        ):
            return None
        next_order = (
            max(
                (i.priority_order for i in self.items.values() if i.agent_id == agent_id and i.priority_order is not None),
                default=0,
            )
            + 1
        )
        updated = replace(
            item,
            priority_order=next_order,
            version=item.version + 1,
            updated_at=now,
        )
        self.items[item_id] = updated
        return updated

    async def count_open_priority_items(self, agent_id: uuid.UUID) -> int:
        return sum(
            1
            for i in self.items.values()
            if i.agent_id == agent_id
            and i.priority_order is not None
            and i.status in {"queued", "claimed", "failed"}
        )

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
    rendered = render_merged_content([first, second])
    assert rendered == "[2026-12-18T08:00:01+08:00] 第一条\n\n[2026-12-18T08:00:02+08:00] 第二条"
    assert render_merged_content([replace(make_item(3, "无时间"), created_at=None)]) == "[时间未知] 无时间"


def test_plan_merged_dm_merges_every_contiguous_item_without_char_cap() -> None:
    long_a = "长" * 3001
    long_b = "😀" * 2000
    pending = [
        make_item(1, long_a, mode="merged"),
        make_item(2, long_b, mode="merged"),
        make_item(3, "c" * 100, mode="merged"),
    ]
    # 解除 4000 字上限后：连续可合并项全部进同一批，不截断也不跳过
    group = plan_dispatch_group(pending)
    assert [i.id for i in group] == [1, 2, 3]
    assert [i.content for i in group] == [long_a, long_b, "c" * 100]
    assert len(render_merged_content(group)) > 5000

    # 第二条阻塞（claimed）时就停在第一条，不跳到第三条
    blocked = [pending[0], replace(pending[1], status="claimed"), pending[2]]
    assert [i.id for i in plan_dispatch_group(blocked)] == [1]

    # 队列中途遇到优先项：普通批次在它之前停止，优先项单独派发
    prioritized = [pending[0], replace(pending[1], priority_order=1), pending[2]]
    assert [i.id for i in plan_dispatch_group(prioritized)] == [1]

    # 队首非 queued：不派发
    assert plan_dispatch_group(
        [replace(pending[0], status="failed"), pending[1]]
    ) == []
    assert plan_dispatch_group(
        [replace(pending[0], status="claimed"), pending[1]]
    ) == []


def test_plan_never_merges_one_by_one_room_agent_or_non_room() -> None:
    one_by_one = [
        make_item(1, "a", mode="one-by-one"),
        make_item(2, "b", mode="one-by-one"),
    ]
    assert [i.id for i in plan_dispatch_group(one_by_one)] == [1]

    room = [
        make_item(1, "a", mode="merged", scope="room", room_id=7),
        make_item(2, "b", mode="merged", scope="room", room_id=7),
    ]
    assert [i.id for i in plan_dispatch_group(room)] == [1]

    other_agent = uuid.UUID("22222222-2222-2222-2222-222222222222")
    mixed = [
        make_item(1, "a", mode="merged"),
        make_item(2, "b", mode="merged", agent_id=other_agent),
        make_item(3, "c", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(mixed)] == [1]

    mixed_mode = [
        make_item(1, "a", mode="merged"),
        make_item(2, "b", mode="one-by-one"),
        make_item(3, "c", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(mixed_mode)] == [1]


def test_build_merged_directive_keeps_source_ids_and_full_long_content() -> None:
    group = [
        make_item(1, "第一条", mode="merged", client_message_id="cm-1"),
        make_item(2, "第二条", mode="merged", client_message_id="cm-2"),
    ]
    event = build_directive_event(group, agent_id=AGENT)
    assert event.type == "human.directive"
    assert event.dedupe_key == "directive:2"
    assert event.payload["message_id"] == 2
    assert event.payload["queue_dispatched"] is True
    assert event.payload["merged_message_ids"] == [1, 2]
    assert event.payload["merged_batch_ids"] == ["turn-cm-1", "turn-cm-2"]
    assert event.payload["content"] == render_merged_content(group)
    assert [d["message_id"] for d in event.payload["directives"]] == [1, 2]
    assert [d["content"] for d in event.payload["directives"]] == ["第一条", "第二条"]

    room_group = [make_item(9, "群里", scope="room", room_id=7)]
    room_event = build_directive_event(room_group, agent_id=AGENT)
    assert room_event.dedupe_key == f"room-directive:9:{AGENT}"
    assert room_event.payload["message_id"] == 9
    assert room_event.payload["queue_dispatched"] is True
    assert "attachments" not in room_event.payload

    oversized = [
        make_item(1, "a" * 3001, mode="merged"),
        make_item(2, "😀" * 2000, mode="merged"),
    ]
    merged_long = build_directive_event(oversized, agent_id=AGENT)
    assert merged_long.payload["content"] == render_merged_content(oversized)
    assert "a" * 3001 in merged_long.payload["content"]
    assert "😀" * 2000 in merged_long.payload["content"]
    assert [d["content"] for d in merged_long.payload["directives"]] == [
        "a" * 3001,
        "😀" * 2000,
    ]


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
async def test_dispatch_takes_clock_only_after_agent_lock() -> None:
    """时钟必须在拿到 agent 锁之后取（并发派发不会各发一条的根因）。

    先取时钟再等锁时，先派发者在本事务里新建的 wake（`run_after` = 它取到的较晚
    now）对等锁者手里的旧 now 不可见，`agent_has_open_work` 判不出 busy，
    两个 dispatcher 会各派发一条。
    """

    class RecordingLockQueue(FakeQueue):
        def __init__(self, items: list[ChatQueueItem]) -> None:
            super().__init__(items)
            self.lock_acquired = False

        async def lock_agent(self, agent_id: uuid.UUID) -> None:
            await super().lock_agent(agent_id)
            self.lock_acquired = True

    queue = RecordingLockQueue([make_item(1, "一")])
    captured_after_lock: list[bool] = []

    def now_fn() -> datetime:
        captured_after_lock.append(queue.lock_acquired)
        return NOW

    result = await DispatchChatQueue(
        scope_factory(queue, FakeEvents()), now_fn=now_fn
    ).execute(AGENT)
    assert result["dispatched"] is True
    assert captured_after_lock == [True]


@pytest.mark.asyncio
async def test_dispatch_shrinks_to_claimed_subset_when_item_cancelled_before_claim() -> None:
    """list 到 claim 之间某项被取消（取消不拿 agent 锁）：只派发真被 claim 的子集。"""

    class CancelFirstOnClaimQueue(FakeQueue):
        async def claim_items(self, ids, *, now, lease_seconds):
            first = self.items.get(ids[0])
            if first is not None and first.status == "queued":
                self.items[ids[0]] = replace(
                    first,
                    status="cancelled",
                    version=first.version + 1,
                    cancelled_at=now,
                )
            return await super().claim_items(ids, now=now, lease_seconds=lease_seconds)

    queue = CancelFirstOnClaimQueue(
        [
            make_item(1, "一", mode="merged"),
            make_item(2, "二", mode="merged"),
        ]
    )
    events = FakeEvents()
    result = await DispatchChatQueue(
        scope_factory(queue, events), now_fn=lambda: NOW
    ).execute(AGENT)

    assert result["dispatched"] is True
    assert result["queue_item_ids"] == [2]
    assert result["merged"] is False
    assert result["merged_message_ids"] == []
    assert result["merged_batch_ids"] == []
    assert result["batch_id"] == "turn-cm-2"
    assert [item["id"] for item in result["items"]] == [2]
    assert [item["status"] for item in result["items"]] == ["sent"]
    assert queue.items[1].status == "cancelled"
    assert queue.items[1].attempts == 0
    assert queue.items[2].status == "sent"
    assert len(events.events) == 1
    payload = events.events[0].payload
    assert payload["content"] == "二"
    assert payload["message_id"] == 2
    assert "merged_message_ids" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize("priority_order", [None, 1])
async def test_dispatch_returns_claim_conflict_when_only_item_cancelled_before_claim(
    priority_order: int | None,
) -> None:
    """整组被取消（单条或优先项）：不写事件、不留下 claimed 行，返回 claim_conflict。"""

    class CancelAllOnClaimQueue(FakeQueue):
        async def claim_items(self, ids, *, now, lease_seconds):
            for item_id in ids:
                item = self.items.get(item_id)
                if item is not None and item.status == "queued":
                    self.items[item_id] = replace(
                        item,
                        status="cancelled",
                        version=item.version + 1,
                        cancelled_at=now,
                    )
            return await super().claim_items(ids, now=now, lease_seconds=lease_seconds)

    queue = CancelAllOnClaimQueue(
        [make_item(1, "被取消", priority_order=priority_order)]
    )
    events = FakeEvents()
    result = await DispatchChatQueue(
        scope_factory(queue, events), now_fn=lambda: NOW
    ).execute(AGENT)

    assert result == {
        "agent_id": str(AGENT),
        "dispatched": False,
        "reason": "claim_conflict",
    }
    assert events.events == []
    assert queue.items[1].status == "cancelled"
    assert queue.items[1].attempts == 0
    assert queue.items[1].version == 1
    assert [i for i in queue.items.values() if i.status == "claimed"] == []


@pytest.mark.asyncio
async def test_dispatch_failure_marks_failed_and_retry_can_redispatch() -> None:
    queue = FakeQueue([make_item(1, "会失败")], busy=True)
    events = FakeEvents()
    # blocked by busy 时事件不会调用；改为失败事件
    events.fail = InvalidArgument("事件写入失败", code="chat.queue_event_failed")
    dispatch = DispatchChatQueue(scope_factory(queue, events), now_fn=lambda: NOW)
    queue.busy = False
    queue.items[1] = replace(queue.items[1], content="x" * 4001)
    # 正文超过旧 4000 上限不再被截断，正常走到发布阶段；发布失败按失败路径落库
    result = await dispatch.execute(AGENT)
    assert result["dispatched"] is False
    assert result["reason"] == "failed"
    assert result["error"]["code"] == "chat.queue_event_failed"
    assert queue.items[1].status == "failed"
    assert queue.items[1].error_code == "chat.queue_event_failed"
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


# ------------------------------------------------- 编辑 / 立即发送（priority follow-up）


def test_plan_never_merges_priority_items_into_normal_batch() -> None:
    priority_first = [
        make_item(1, "抢发", mode="merged", priority_order=1),
        make_item(2, "普通", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(priority_first)] == [1]

    # 即使调用方传入顺序异常，合并循环也在遇到优先项前停止，不把优先项吞进普通合并
    pending = [
        make_item(3, "普通一", mode="merged"),
        make_item(4, "优先", mode="merged", priority_order=1),
        make_item(5, "普通二", mode="merged"),
    ]
    assert [i.id for i in plan_dispatch_group(pending)] == [3]
    assert make_item(1, "x", priority_order=1).is_priority is True
    assert make_item(2, "x").is_priority is False
    assert make_item(3, "x").can_promote is True
    assert make_item(4, "x", priority_order=1).can_promote is False
    assert make_item(5, "x", status="claimed").can_edit is False


@pytest.mark.asyncio
async def test_promote_waits_for_active_turn_then_priority_fifo_before_normal_queue() -> None:
    queue = FakeQueue(
        [
            make_item(1, "普通一"),
            make_item(2, "普通二"),
            make_item(3, "提升一"),
            make_item(4, "提升二"),
        ],
        busy=True,
    )
    events = FakeEvents()
    dispatch = DispatchChatQueue(scope_factory(queue, events), now_fn=lambda: NOW)
    promote = PromoteChatQueueItem(queue, now_fn=lambda: NOW)

    # 当前 model/tool turn 正在进行：立即发送只提升持久队列顺序，不打断、不派发第二条 prompt
    first = await promote.execute(3, expected_version=0, agent_id=AGENT)
    second = await promote.execute(4, expected_version=0, agent_id=AGENT)
    assert first["promoted"] is True and first["priority_order"] == 1
    assert second["promoted"] is True and second["priority_order"] == 2
    assert first["item"]["is_priority"] is True
    assert first["item"]["can_promote"] is False
    busy = await dispatch.execute(AGENT)
    assert busy == {"agent_id": str(AGENT), "dispatched": False, "reason": "busy"}
    assert queue.items[3].status == queue.items[4].status == "queued"
    assert events.events == []

    # 重复点击立即发送是幂等 no-op，不会重复换序
    replay = await promote.execute(3, expected_version=1, agent_id=AGENT)
    assert replay["promoted"] is False
    assert replay["reason"] == "already_priority"
    assert replay["item"]["priority_order"] == 1

    # 当前轮完成：先派发所有优先项（按提升先后 FIFO），再恢复普通队列原 FIFO
    queue.busy = False
    sent1 = await dispatch.execute(AGENT)
    assert sent1["queue_item_ids"] == [3]
    assert sent1["merged"] is False
    queue.busy = True  # 优先项开启了下一轮，下一项必须等这轮完成
    assert (await dispatch.execute(AGENT))["reason"] == "busy"
    queue.busy = False
    sent2 = await dispatch.execute(AGENT)
    assert sent2["queue_item_ids"] == [4]
    queue.busy = True
    assert (await dispatch.execute(AGENT))["reason"] == "busy"
    queue.busy = False
    normal1 = await dispatch.execute(AGENT)
    assert normal1["queue_item_ids"] == [1]
    queue.busy = True
    assert (await dispatch.execute(AGENT))["reason"] == "busy"
    queue.busy = False
    normal2 = await dispatch.execute(AGENT)
    assert normal2["queue_item_ids"] == [2]
    assert [e.payload["content"] for e in events.events] == [
        "提升一",
        "提升二",
        "普通一",
        "普通二",
    ]


@pytest.mark.asyncio
async def test_edit_queued_keeps_identity_idempotency_and_attachments_through_dispatch() -> None:
    class FakeChatRepo:
        def __init__(self) -> None:
            self.updated: list[tuple[uuid.UUID, int, str]] = []
            self.touch = True

        async def update_chat_message_content(
            self, *, agent_id: uuid.UUID, message_id: int, content: str
        ) -> bool:
            if not self.touch:
                return False
            self.updated.append((agent_id, message_id, content))
            return True

    attachments = [{"id": "att-1", "name": "研报.pdf", "mime": "application/pdf"}]
    queue = FakeQueue(
        [
            make_item(
                1,
                "旧文本",
                version=2,
                attachments=attachments,
                client_message_id="cm-keep",
                created_at=datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC),
            )
        ]
    )
    repo = FakeChatRepo()
    edit = EditChatQueueItem(queue, chat_repo=repo, now_fn=lambda: NOW)

    res = await edit.execute(1, content="  新文本  ", expected_version=2, agent_id=AGENT)
    assert res["edited"] is True
    assert res["attachments_kept"] == 1
    assert res["item"]["id"] == 1
    assert queue.items[1].idempotency_key == "k-1"
    assert "idempotency_key" not in res["item"]
    assert res["item"]["client_message_id"] == "cm-keep"
    assert res["item"]["content"] == "新文本"
    assert res["item"]["version"] == 3
    assert res["item"]["attachments"] == attachments
    assert queue.items[1].version == 3
    assert repo.updated == [(AGENT, 1, "新文本")]
    # 源消息只原地改正文，不新建第二条消息/队列项/事件
    assert list(queue.items) == [1]

    # 只有附件时编辑为空 → 保留附件并落占位符，不丢附件
    placeholder = await edit.execute(1, content=" ", expected_version=3, agent_id=AGENT)
    assert placeholder["item"]["content"] == ATTACHMENT_PLACEHOLDER
    assert placeholder["item"]["attachments"] == attachments
    assert placeholder["item"]["version"] == 4

    # 旧版本编辑被 CAS 拒绝，不覆盖已更新内容
    with pytest.raises(Conflict) as stale:
        await edit.execute(1, content="过期覆盖", expected_version=3, agent_id=AGENT)
    assert stale.value.code == "chat.queue_version_conflict"
    assert queue.items[1].content == ATTACHMENT_PLACEHOLDER
    assert queue.items[1].attachments == attachments

    # 刷新后看到最新 version，再编辑成功
    listed = await ListChatQueue(queue).execute(agent_id=AGENT)
    assert listed["items"][0]["version"] == 4
    latest = await edit.execute(1, content="最终正文", expected_version=4, agent_id=AGENT)
    assert latest["item"]["version"] == 5

    # 派发时发送的是编辑后的正文，附件继续带着
    events = FakeEvents()
    dispatched = await DispatchChatQueue(
        scope_factory(queue, events), now_fn=lambda: NOW
    ).execute(AGENT)
    assert dispatched["dispatched"] is True
    assert events.events[0].payload["content"] == "最终正文"
    assert events.events[0].payload["attachments"] == attachments
    assert dispatched["items"][0]["attachments"] == attachments

    # 源消息不存在/不可编辑时不得留下已改队列项
    queue.items[1] = replace(queue.items[1], status="queued", version=5)
    repo.touch = False
    with pytest.raises(Conflict) as missing_source:
        await edit.execute(1, content="源消息缺失", expected_version=5, agent_id=AGENT)
    assert missing_source.value.code == "chat.queue_state_changed"
    queue.items[1] = replace(queue.items[1], content="最终正文", version=5)


@pytest.mark.asyncio
async def test_edit_validation_state_conflicts_and_room_scope() -> None:
    class FakeRoomRepo:
        def __init__(self) -> None:
            self.updated: list[tuple[int, int, str]] = []

        async def update_message_content(
            self, *, room_id: int, message_id: int, content: str
        ) -> bool:
            self.updated.append((room_id, message_id, content))
            return True

    other = uuid.UUID("22222222-2222-2222-2222-222222222222")
    queue = FakeQueue(
        [
            make_item(1, "普通", client_message_id="cm-1"),
            make_item(2, "已认领", status="claimed"),
            make_item(3, "已发送", status="sent"),
            make_item(4, "已取消", status="cancelled"),
            make_item(5, "失败项", status="failed"),
            make_item(6, "别人的", agent_id=other),
            make_item(7, "房间消息", scope="room", room_id=9, client_message_id="cm-7"),
        ]
    )
    chat_repo = SimpleNamespace(
        update_chat_message_content=lambda **_: _true()
    )
    edit = EditChatQueueItem(
        queue, chat_repo=chat_repo, room_repo=FakeRoomRepo(), now_fn=lambda: NOW
    )

    with pytest.raises(NotFound):
        await edit.execute(999, content="x", expected_version=0, agent_id=AGENT)
    with pytest.raises(NotFound):
        await edit.execute(6, content="x", expected_version=0, agent_id=AGENT)
    with pytest.raises(NotFound):
        await edit.execute(7, content="x", expected_version=0, agent_id=AGENT, room_id=10)
    for item_id, code in [
        (2, "chat.queue_in_progress"),
        (3, "chat.queue_already_sent"),
        (4, "chat.queue_cancelled"),
        (5, "chat.queue_not_queued"),
    ]:
        with pytest.raises(Conflict) as blocked:
            await edit.execute(item_id, content="x", expected_version=0, agent_id=AGENT)
        assert blocked.value.code == code

    # 版本不一致优先于内容写入
    with pytest.raises(Conflict) as version_conflict:
        await edit.execute(1, content="x", expected_version=99, agent_id=AGENT)
    assert version_conflict.value.code == "chat.queue_version_conflict"
    with pytest.raises(InvalidArgument) as blank:
        await edit.execute(1, content="   ", expected_version=0, agent_id=AGENT)
    assert "不能为空" in blank.value.message
    with pytest.raises(InvalidArgument) as slash:
        await edit.execute(1, content="/new", expected_version=0, agent_id=AGENT)
    assert slash.value.code == "chat.command_not_message"
    assert queue.items[1].content == "普通"
    assert queue.items[7].content == "房间消息"

    # 超过旧 4000/2000 上限的长正文不再被拒，编辑后原样落库
    long_dm = "字" * 4001 + "😀"
    long_room = "房" * 2001 + "😀"
    dm_long = await edit.execute(1, content=long_dm, expected_version=0, agent_id=AGENT)
    assert dm_long["item"]["content"] == long_dm
    room_long = await edit.execute(
        7, content=long_room, expected_version=0, agent_id=AGENT, room_id=9
    )
    assert room_long["item"]["content"] == long_room
    assert edit.room_repo.updated[-1] == (9, 7, long_room)

    room_edit = await edit.execute(
        7, content="房间改后", expected_version=1, agent_id=AGENT, room_id=9
    )
    assert room_edit["item"]["content"] == "房间改后"
    assert edit.room_repo.updated == [(9, 7, long_room), (9, 7, "房间改后")]


async def _true() -> bool:
    return True


@pytest.mark.asyncio
async def test_edit_and_promote_lose_race_to_claim_without_mutation() -> None:
    class ClaimOnLockQueue(FakeQueue):
        """模拟编辑/提升拿到 agent 锁前，dispatcher 已把该项 claim 走。"""

        def __init__(self, items: list[ChatQueueItem], target_id: int) -> None:
            super().__init__(items)
            self.target_id = target_id

        async def lock_agent(self, agent_id: uuid.UUID) -> None:
            item = self.items[self.target_id]
            self.items[self.target_id] = replace(
                item, status="claimed", version=item.version + 1, attempts=item.attempts + 1
            )

    chat_repo = SimpleNamespace(update_chat_message_content=lambda **_: _true())
    edit_queue = ClaimOnLockQueue([make_item(1, "原文", version=0)], target_id=1)
    edit = EditChatQueueItem(edit_queue, chat_repo=chat_repo, now_fn=lambda: NOW)
    with pytest.raises(Conflict) as edit_race:
        await edit.execute(1, content="不能覆盖", expected_version=0, agent_id=AGENT)
    assert edit_race.value.code == "chat.queue_in_progress"
    assert edit_queue.items[1].content == "原文"
    assert edit_queue.items[1].status == "claimed"

    promote_queue = ClaimOnLockQueue([make_item(1, "原文", version=0)], target_id=1)
    promote = PromoteChatQueueItem(promote_queue, now_fn=lambda: NOW)
    with pytest.raises(Conflict) as promote_race:
        await promote.execute(1, expected_version=0, agent_id=AGENT)
    assert promote_race.value.code == "chat.queue_in_progress"
    assert promote_queue.items[1].priority_order is None
    assert promote_queue.items[1].status == "claimed"


@pytest.mark.asyncio
async def test_promote_non_queued_conflicts_version_and_priority_limit() -> None:
    other = uuid.UUID("22222222-2222-2222-2222-222222222222")
    items = [
        make_item(1, "可提升", version=3),
        make_item(2, "已认领", status="claimed"),
        make_item(3, "已发送", status="sent"),
        make_item(4, "已取消", status="cancelled"),
        make_item(5, "失败项", status="failed"),
        make_item(6, "别人的", agent_id=other),
        make_item(7, "已是优先", priority_order=1),
    ]
    queue = FakeQueue(items)
    promote = PromoteChatQueueItem(queue, now_fn=lambda: NOW)

    with pytest.raises(NotFound):
        await promote.execute(999, agent_id=AGENT)
    with pytest.raises(NotFound):
        await promote.execute(6, agent_id=AGENT)
    for item_id, code in [
        (2, "chat.queue_in_progress"),
        (3, "chat.queue_already_sent"),
        (4, "chat.queue_cancelled"),
        (5, "chat.queue_not_queued"),
    ]:
        with pytest.raises(Conflict) as blocked:
            await promote.execute(item_id, agent_id=AGENT)
        assert blocked.value.code == code
    with pytest.raises(Conflict) as stale:
        await promote.execute(1, expected_version=2, agent_id=AGENT)
    assert stale.value.code == "chat.queue_version_conflict"

    replay = await promote.execute(7, expected_version=0, agent_id=AGENT)
    assert replay["promoted"] is False
    assert replay["reason"] == "already_priority"
    assert replay["priority_order"] == 1

    # 未完成优先项达到上限后拒绝继续插队，普通队列仍可入队/派发，不会无限饿死
    many = [make_item(1, "可提升", version=0)]
    for idx in range(MAX_PRIORITY_ITEMS_PER_AGENT):
        many.append(
            make_item(
                100 + idx,
                f"优先{idx}",
                status="failed" if idx % 2 else "queued",
                priority_order=idx + 1,
            )
        )
    full = FakeQueue(many)
    full_promote = PromoteChatQueueItem(full, now_fn=lambda: NOW)
    with pytest.raises(Conflict) as quota:
        await full_promote.execute(1, expected_version=0, agent_id=AGENT)
    assert quota.value.code == "chat.queue_priority_limit"
    assert full.items[1].priority_order is None
    # 失败优先项若被取消则释放名额
    await CancelChatQueueItem(full, now_fn=lambda: NOW).execute(101, agent_id=AGENT)
    promoted = await full_promote.execute(1, expected_version=0, agent_id=AGENT)
    assert promoted["promoted"] is True
    assert promoted["priority_order"] == MAX_PRIORITY_ITEMS_PER_AGENT + 1
