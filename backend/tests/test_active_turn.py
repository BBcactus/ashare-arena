"""自动唤醒轮的 turn 事件流（item 219）：batch 命名 + 「是否还在跑」的只读投影。

规则唤醒没有用户消息，前端派生不出 batch（`chat-turns.ts` 只认 user 消息）。平台侧
给这一轮一个确定的 batch（`turn-run-{run_id}`），并在它还在跑时通过
`GET /api/v1/chat/active-turn` 告诉前端——跑完立刻回 null，历史轮次不重放。

不连库：仓储投影（run_record + 事件载荷）由 `SqlAgentRepository.latest_running_turn`
实现，这里只锁用例与命名口径。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import UUID

from sqlalchemy.dialects import postgresql

from app.agent.application.chat import GetActiveTurn
from app.agent.domain.models import ActiveTurn
from app.agent.infrastructure.sql_repository import _turn_count_stmt
from app.agent.listener.daemon import turn_batch_of
from app.shared.events.domain.turn_batch import turn_batch_for_wake, wake_turn_batch
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 25, 15, 0, 0, tzinfo=CN_TZ)


class FakeRepo:
    """只要 `latest_running_turn`：用例不碰别的仓储方法。"""

    def __init__(self, turn: ActiveTurn | None) -> None:
        self.turn = turn
        self.asked: list[int] = []

    async def latest_running_turn(self, agent_id: int) -> ActiveTurn | None:
        self.asked.append(agent_id)
        return self.turn


def test_rule_wake_batch_is_derived_from_run_id() -> None:
    # 同一个 run 重投 / 重试必须是同一个 batch（幂等靠 run.id + 事件唯一索引）
    assert wake_turn_batch(42) == "turn-run-42"
    assert turn_batch_for_wake(42, {"code": "603360"}) == "turn-run-42"


def test_human_directive_keeps_its_payload_batch() -> None:
    # 人工指令的 batch 是发布时生成的 turn-{client_message_id}，不能被 run 主键覆盖
    assert turn_batch_for_wake(42, {"batch_id": "turn-c-1"}) == "turn-c-1"


def test_claim_item_batch_prefers_payload_then_top_level() -> None:
    # 人工轮：载荷里就有 batch，顶层同值
    assert (
        turn_batch_of({"batch_id": "turn-c-1", "event_payload": {"batch_id": "turn-c-1"}})
        == "turn-c-1"
    )
    # 规则唤醒：载荷没有 batch，用回执顶层的 turn-run-{run_id}
    assert turn_batch_of({"batch_id": "turn-run-7", "event_payload": {}}) == "turn-run-7"
    # 老服务端两者都没有 → 空串，listener 走老路径（直接写 chat_message）
    assert turn_batch_of({"event_payload": {}}) == ""


def test_active_turn_returns_running_batch() -> None:
    turn = ActiveTurn(
        batch_id="turn-run-42",
        session_id="wake:88",
        origin="rule",
        started_at=NOW,
        turn_index=7,
    )
    repo = FakeRepo(turn)

    fact = asyncio.run(GetActiveTurn(repo).execute(agent_id=3))

    assert repo.asked == [3]
    assert fact["batch_id"] == "turn-run-42"
    assert fact["session_id"] == "wake:88"
    assert fact["origin"] == "rule"
    # 轮次序号原样透出：前端拿它显示「第 N 轮」，不在用例层再算
    assert fact["turn_index"] == 7


def test_active_turn_is_null_when_nothing_is_running() -> None:
    # 跑完就没有 batch：前端据此退订，已结束的轮次不重放
    fact = asyncio.run(GetActiveTurn(FakeRepo(None)).execute(agent_id=3))

    assert fact == {
        "batch_id": None,
        "session_id": None,
        "origin": None,
        "started_at": None,
        "turn_index": None,
    }


def _turn_count_sql(*, room_id: int | None) -> str:
    return str(
        _turn_count_stmt(agent_id=UUID(int=7), room_id=room_id, before_run_id=42)
        .compile(dialect=postgresql.dialect())
    )


def test_turn_count_sql_is_scoped_per_conversation() -> None:
    """计数必须收窄到「同一个 agent + 当前对话」，且只数本轮之前的 run。

    不连库锁形状：删掉 `agent_id` / `room_id` 条件就会把别人的轮次也算进来，
    DB 不可用时这条也能拦住。
    """
    dm = _turn_count_sql(room_id=None)
    assert "count(*)" in dm
    assert "run_record.agent_id" in dm
    assert "run_record.id <" in dm
    assert "run_record.room_id IS NULL" in dm

    room = _turn_count_sql(room_id=901)
    assert "run_record.room_id = " in room
    assert "run_record.room_id IS NULL" not in room
