"""agent 任务板用例（item 111 / S5）——不连库的行为单测。

覆盖四条 done-means 里的三条可纯测部分：

- A 建任务 → B 拒绝 → A 再读（下次唤醒）看到 `declined` + 理由；
- depth 链 A→B→C→D 到第 4 跳（depth=3）被拒，错误码 `task.depth_exceeded`；
- 任务通知的 origin 是 `agent:{id}`，发布层给的是 **held**，`ensure_autoexec_allowed`
  仍然拦住自主下单——任务不带来 full / 下单权。

真库部分（迁移、审计、100 条 soak）在 `tests/test_agent_tasks_db.py`。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agent.application import tasks as task_uc
from app.agent.domain.models import AgentTask, AgentTaskStatus
from app.shared.events.domain.models import AccessLevel, access_for_origin
from app.shared.kernel.errors import Forbidden, InvalidArgument, RateLimited
from app.trading.application.autoexec_gate import ensure_autoexec_allowed

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


class FakeTaskRepo:
    """内存版仓储：只实现用例真正调用的方法。"""

    def __init__(self, existing: set[int] | None = None) -> None:
        self.rows: dict[int, AgentTask] = {}
        self._next = 1
        self.names = {1: "alpha", 2: "beta", 3: "gamma", 4: "delta"}
        self.existing = existing or {1, 2, 3, 4, 5}

    async def create_task(self, **kwargs) -> AgentTask:
        kwargs.pop("trace_id", None)
        task = AgentTask(
            id=self._next,
            status=AgentTaskStatus.PENDING,
            created_at=NOW,
            updated_at=NOW,
            from_agent_name=self.names.get(kwargs["from_agent_id"]),
            to_agent_name=self.names.get(kwargs["to_agent_id"]),
            **kwargs,
        )
        self.rows[task.id] = task
        self._next += 1
        return task

    async def get_task(self, task_id: int) -> AgentTask | None:
        return self.rows.get(task_id)

    async def list_tasks(
        self, *, agent_id: int, box: str = "received", status=None, limit=50, offset=0
    ):
        items = [row for row in self.rows.values() if _in_box(row, agent_id, box)]
        if status is not None:
            want = status.value if isinstance(status, AgentTaskStatus) else status
            items = [row for row in items if row.status.value == want]
        items.sort(key=lambda row: row.id, reverse=True)
        return items[offset : offset + limit], len(items)

    async def list_all_tasks(self, *, status=None, q=None, limit=50, offset=0):
        items = list(self.rows.values())
        if status is not None:
            want = status.value if isinstance(status, AgentTaskStatus) else status
            items = [row for row in items if row.status.value == want]
        needle = (q or "").strip().lower()
        if needle:
            items = [
                row
                for row in items
                if needle in row.title.lower()
                or needle in (row.brief or "").lower()
            ]
        items.sort(key=lambda row: row.id, reverse=True)
        return items[offset : offset + limit], len(items)

    async def claim_status(
        self, *, task_id, expected, target, decline_reason=None, result=None
    ):
        row = self.rows.get(task_id)
        if row is None or row.status is not expected:
            return None
        updated = replace(
            row,
            status=target,
            decline_reason=decline_reason
            if decline_reason is not None
            else row.decline_reason,
            result=result if result is not None else row.result,
            updated_at=NOW,
        )
        self.rows[task_id] = updated
        return updated

    async def count_out_since(self, *, from_agent_id: int, since: datetime) -> int:
        return sum(
            1
            for row in self.rows.values()
            if row.from_agent_id == from_agent_id and row.created_at >= since
        )

    async def count_in_since(self, *, to_agent_id: int, since: datetime) -> int:
        return sum(
            1
            for row in self.rows.values()
            if row.to_agent_id == to_agent_id and row.created_at >= since
        )

    async def count_pair_since(self, *, from_agent_id, to_agent_id, since) -> int:
        return sum(
            1
            for row in self.rows.values()
            if row.from_agent_id == from_agent_id
            and row.to_agent_id == to_agent_id
            and row.created_at >= since
        )

    async def agent_exists(self, agent_id: int) -> bool:
        return agent_id in self.existing


def _in_box(row: AgentTask, agent_id: int, box: str) -> bool:
    if box == "sent":
        return row.from_agent_id == agent_id
    if box == "all":
        return agent_id in (row.from_agent_id, row.to_agent_id)
    return row.to_agent_id == agent_id


class FakePublisher:
    def __init__(self) -> None:
        self.events = []

    async def execute(self, event, *, now=None):
        self.events.append(event)
        woken = (
            [int(event.payload["agent_id"])]
            if event.type == task_uc.TASK_ASSIGNED_EVENT
            else []
        )
        return SimpleNamespace(event=SimpleNamespace(id=len(self.events)), woken_agents=woken)


def _assign(repo: FakeTaskRepo, publish: FakePublisher | None = None, **kw) -> task_uc.AssignTask:
    params = {
        "repo": repo,
        "publish": publish,
        "max_depth": 2,
        "out_per_day": 3,
        "in_per_day": 10,
        "pair_per_day": 5,
        "now": lambda: NOW,
    }
    params.update(kw)
    return task_uc.AssignTask(**params)


@pytest.mark.asyncio
async def test_decline_visible_to_sender_on_next_list() -> None:
    repo = FakeTaskRepo()
    publisher = FakePublisher()

    created = await _assign(repo, publisher).execute(
        from_agent_id=1, to_agent_id=2, title="帮我看看银行板块", brief="只要结论"
    )
    task_id = created["task"]["id"]
    assert created["task"]["status"] == "pending"
    assert created["task"]["depth"] == 0
    assert publisher.events[-1].type == task_uc.TASK_ASSIGNED_EVENT
    assert publisher.events[-1].payload["agent_id"] == 2  # 定向：只投目标
    assert publisher.events[-1].severity == 2  # P2，不是 P0

    declined = await task_uc.DeclineTask(repo, publish=publisher).execute(
        agent_id=2, task_id=task_id, reason="超出我的 mandate"
    )
    assert declined["task"]["status"] == "declined"
    assert declined["task"]["decline_reason"] == "超出我的 mandate"
    assert publisher.events[-1].type == task_uc.TASK_STATUS_EVENT
    assert publisher.events[-1].payload["agent_id"] == 1  # 回执投回发起方

    # A 下次唤醒读 task_list（而不是被回执叫醒）就能看到 declined
    inbox = await task_uc.ListTasks(repo).execute(agent_id=1, box="sent")
    assert inbox["items"][0]["status"] == "declined"
    assert inbox["items"][0]["decline_reason"] == "超出我的 mandate"


@pytest.mark.asyncio
async def test_accept_then_complete() -> None:
    repo = FakeTaskRepo()
    created = await _assign(repo).execute(from_agent_id=1, to_agent_id=2, title="复核")
    task_id = created["task"]["id"]

    accepted = await task_uc.AcceptTask(repo).execute(agent_id=2, task_id=task_id)
    assert accepted["task"]["status"] == "accepted"

    done = await task_uc.CompleteTask(repo).execute(
        agent_id=2, task_id=task_id, result="复核完成，无异常"
    )
    assert done["task"]["status"] == "done"
    assert done["task"]["result"] == "复核完成，无异常"

    with pytest.raises(Exception) as again:
        await task_uc.CompleteTask(repo).execute(agent_id=2, task_id=task_id)
    assert getattr(again.value, "code", "") == task_uc.CODE_INVALID_STATE


@pytest.mark.asyncio
async def test_depth_three_is_rejected() -> None:
    repo = FakeTaskRepo()
    # A(1)→B(2) depth 0；B→C(3) depth 1；C→D(4) depth 2；D→A depth 3 拒
    first = await _assign(repo).execute(from_agent_id=1, to_agent_id=2, title="1->2")
    second = await _assign(repo).execute(
        from_agent_id=2, to_agent_id=3, title="2->3", parent_task_id=first["task"]["id"]
    )
    third = await _assign(repo).execute(
        from_agent_id=3, to_agent_id=4, title="3->4", parent_task_id=second["task"]["id"]
    )
    assert (first["task"]["depth"], second["task"]["depth"], third["task"]["depth"]) == (
        0,
        1,
        2,
    )

    with pytest.raises(InvalidArgument) as exc:
        await _assign(repo).execute(
            from_agent_id=4,
            to_agent_id=1,
            title="4->1",
            parent_task_id=third["task"]["id"],
        )
    assert exc.value.code == task_uc.CODE_DEPTH_EXCEEDED
    assert exc.value.detail["depth"] == 3
    assert exc.value.detail["max_depth"] == 2
    assert len(repo.rows) == 3  # 被拒的任务不落库


@pytest.mark.asyncio
async def test_parent_must_be_addressed_to_sender() -> None:
    repo = FakeTaskRepo()
    first = await _assign(repo).execute(from_agent_id=1, to_agent_id=2, title="给 B")
    # C 拿 A→B 的任务当父任务，想借 depth/上下文 —— 拒
    with pytest.raises(Forbidden) as exc:
        await _assign(repo).execute(
            from_agent_id=3,
            to_agent_id=4,
            title="偷父任务",
            parent_task_id=first["task"]["id"],
        )
    assert exc.value.code == task_uc.CODE_PARENT_NOT_OWNED


@pytest.mark.asyncio
async def test_daily_out_quota() -> None:
    repo = FakeTaskRepo()
    for i in range(3):
        await _assign(repo).execute(from_agent_id=1, to_agent_id=2 + i % 2, title=f"t{i}")
    with pytest.raises(RateLimited) as exc:
        await _assign(repo).execute(from_agent_id=1, to_agent_id=4, title="第四条")
    assert exc.value.code == task_uc.CODE_QUOTA_EXCEEDED
    assert exc.value.detail["scope"] == "out"
    assert exc.value.detail["used"] == 3
    assert exc.value.detail["limit"] == 3


@pytest.mark.asyncio
async def test_self_assign_and_missing_target() -> None:
    repo = FakeTaskRepo()
    with pytest.raises(InvalidArgument) as exc:
        await _assign(repo).execute(from_agent_id=1, to_agent_id=1, title="自己")
    assert exc.value.code == task_uc.CODE_SELF_ASSIGN

    with pytest.raises(Exception) as missing:
        await _assign(repo).execute(from_agent_id=1, to_agent_id=99, title="谁")
    assert getattr(missing.value, "code", "") == task_uc.CODE_TARGET_NOT_FOUND


@pytest.mark.asyncio
async def test_task_notification_is_held_and_autoexec_still_blocks() -> None:
    """任务通知不带来 full / 下单权：origin=agent:1 → held → autoexec 仍拒。"""
    repo = FakeTaskRepo()
    publisher = FakePublisher()
    await _assign(repo, publisher).execute(from_agent_id=1, to_agent_id=2, title="派活")

    event = publisher.events[-1]
    assert event.origin == "agent:1"
    assert access_for_origin(event.origin) is AccessLevel.HELD

    with pytest.raises(Forbidden) as exc:
        ensure_autoexec_allowed(
            enabled=False,
            agent_id=2,
            session_access=access_for_origin(event.origin),
            session_id="run-for-task",
        )
    assert exc.value.code == "risk.autoexec_disabled"

    # 任务本身也不写任何 access 字段——用例只碰 agent_task 与事件
    assert all(row.to_agent_id == 2 for row in repo.rows.values())


# ---------------- 后台任务板（跨 agent 只读列表） ----------------


@pytest.mark.asyncio
async def test_admin_board_sees_every_pair_with_receipt() -> None:
    """任务板不分收/发件箱：两条无关的派活都要在，回执理由跟着回来。"""
    repo = FakeTaskRepo()
    first = await _assign(repo).execute(from_agent_id=1, to_agent_id=2, title="研究白酒")
    await _assign(repo).execute(from_agent_id=3, to_agent_id=4, title="复盘半导体")
    await task_uc.DeclineTask(repo).execute(
        agent_id=2, task_id=first["task"]["id"], reason="超出我的 mandate"
    )

    board = await task_uc.ListAllTasks(repo).execute()

    assert board["total"] == 2
    assert [item["title"] for item in board["items"]] == ["复盘半导体", "研究白酒"]
    declined = board["items"][1]
    assert declined["status"] == "declined"
    assert declined["decline_reason"] == "超出我的 mandate"
    assert (declined["from_agent_id"], declined["to_agent_id"]) == (1, 2)


@pytest.mark.asyncio
async def test_admin_board_filters_status_and_keyword() -> None:
    repo = FakeTaskRepo()
    kept = await _assign(repo).execute(
        from_agent_id=1, to_agent_id=2, title="研究白酒", brief="只看高端"
    )
    await _assign(repo).execute(from_agent_id=3, to_agent_id=4, title="复盘半导体")
    await task_uc.AcceptTask(repo).execute(agent_id=2, task_id=kept["task"]["id"])

    by_status = await task_uc.ListAllTasks(repo).execute(status="accepted")
    assert [item["id"] for item in by_status["items"]] == [kept["task"]["id"]]

    by_title = await task_uc.ListAllTasks(repo).execute(q="半导体")
    assert [item["title"] for item in by_title["items"]] == ["复盘半导体"]

    # brief 也参与搜索，否则后台按「高端」找不到只看高端的活
    by_brief = await task_uc.ListAllTasks(repo).execute(q="高端")
    assert [item["id"] for item in by_brief["items"]] == [kept["task"]["id"]]


@pytest.mark.asyncio
async def test_admin_board_rejects_unknown_status() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await task_uc.ListAllTasks(FakeTaskRepo()).execute(status="archive")

    assert exc.value.code == "task.invalid_status"
