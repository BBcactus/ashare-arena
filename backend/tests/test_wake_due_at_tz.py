"""无时区的 `due_at` / `next_at` 不能让 500 冒出来（item 244，2026-11-26）。

实测事故：MCP `wake_schedule(due_at="2026-11-26T21:07:00")`（ISO 但不带时区）→
`TypeError: can't compare offset-naive and offset-aware datetimes`，落在
`backend/app/agent/application/workspace.py` 的 `if due_at <= now:`，HTTP 500。
工具描述只说「ISO 且必须是未来」，agent 很容易漏时区，所以入口就把 naive 按
**上海墙上时间**补 tzinfo（项目唯一 naive 约定，`to_cn`，见 `docs/time-semantics.md`），
用例层再兜一层，保证任何调用方都不会触发 TypeError。

覆盖：请求体等价（`AgendaBody` / `ScheduleWakeBody` / `WakeDoneBody.next_at`）、
`AddAgenda` 的兜底（naive 未来成功、naive/aware 过去都是 422 `InvalidArgument`）、
REST 层不再 500（naive 过去 422、naive 未来 200）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.api.routes import AgendaBody, ScheduleWakeBody
from app.agent.application.workspace import AddAgenda
from app.identity.api.deps import require_agent
from app.main import app as fastapi_app
from app.shared.events.api.routes import WakeDoneBody
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ, now_cn
from tests.identity_fixtures import agent_uuid
from tests.test_schedule_events import FakeAgentRepo

#: REST 用例要和 `api_client`（session 级事件循环）同一个 loop；纯用例用 auto 即可。
SESSION_LOOP = pytest.mark.asyncio(loop_scope="session")

#: 用例里的「现在」：与事故同一时刻，所有断言都相对它。
NOW = datetime(2026, 11, 26, 21, 5, tzinfo=CN_TZ)
FUTURE = datetime(2026, 12, 1, 9, 30, tzinfo=CN_TZ)
PAST = datetime(2026, 11, 26, 20, 0, tzinfo=CN_TZ)

#: 假身份用的 agent id 故意取大，避开共享库里真实 agent 的待办计数。
FAKE_AGENT_ID = agent_uuid(903_001)


def _fake_identity() -> SimpleNamespace:
    """路由只读 `identity.agent.id`（见 `routes.add_agenda` / `routes.schedule_wake`）。"""
    return SimpleNamespace(agent=SimpleNamespace(id=FAKE_AGENT_ID), api_key_id=1)


@pytest_asyncio.fixture(loop_scope="session")
async def fake_agent_identity() -> AsyncIterator[None]:
    async def _identity() -> SimpleNamespace:
        return _fake_identity()

    fastapi_app.dependency_overrides[require_agent] = _identity
    try:
        yield
    finally:
        fastapi_app.dependency_overrides.pop(require_agent, None)


# ------------------------------------------------- 1. 请求体：naive 按上海解释


def test_agenda_body_naive_equals_explicit_shanghai() -> None:
    naive = AgendaBody(question="看盘", due_at="2026-12-01T09:30:00")
    aware = AgendaBody(question="看盘", due_at="2026-12-01T09:30:00+08:00")

    assert naive.due_at.tzinfo is not None
    assert naive.due_at == aware.due_at == FUTURE


def test_schedule_wake_body_naive_equals_explicit_shanghai() -> None:
    naive = ScheduleWakeBody(due_at="2026-12-01T09:30:00", reason="盘后复盘")
    aware = ScheduleWakeBody(due_at="2026-12-01T09:30:00+08:00", reason="盘后复盘")

    assert naive.due_at == aware.due_at == FUTURE


def test_wake_done_next_at_is_normalized_and_none_stays_none() -> None:
    naive = WakeDoneBody(
        session_id="s1", outcome="acted", next_at="2026-12-01T09:30:00"
    )
    aware = WakeDoneBody(
        session_id="s1", outcome="acted", next_at="2026-12-01T09:30:00+08:00"
    )

    assert naive.next_at == aware.next_at == FUTURE
    assert WakeDoneBody(session_id="s1", outcome="noop").next_at is None


# --------------------------------------- 2. 用例兜底：绕开 REST 也不能 TypeError


async def test_add_agenda_accepts_naive_due_at_and_stores_shanghai_time() -> None:
    repo = FakeAgentRepo()
    fact = await AddAgenda(repo).execute(
        agent_id=1, kind="plan", question="看盘", due_at=FUTURE.replace(tzinfo=None), now=NOW
    )

    stored = next(iter(repo.agenda.values()))
    assert stored.due_at == FUTURE
    assert fact["due_at"] == FUTURE.isoformat()


@pytest.mark.parametrize("due_at", [PAST.replace(tzinfo=None), PAST], ids=["naive", "aware"])
async def test_add_agenda_past_due_at_is_invalid_argument(due_at: datetime) -> None:
    with pytest.raises(InvalidArgument, match="due_at"):
        await AddAgenda(FakeAgentRepo()).execute(
            agent_id=1, kind="plan", question="看盘", due_at=due_at, now=NOW
        )


# ------------------------------------------------- 3. REST：422 而不是 500


@SESSION_LOOP
async def test_rest_naive_past_due_at_is_422_not_500(
    api_client: AsyncClient, fake_agent_identity: None
) -> None:
    response = await api_client.post(
        "/api/v1/wake/schedule",
        json={"due_at": "2026-11-26T20:00:00", "reason": "过去的时点"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["message"] == "due_at 必须晚于当前时间"
    assert "TypeError" not in response.text


@SESSION_LOOP
async def test_rest_naive_future_due_at_is_accepted(
    api_client: AsyncClient, fake_agent_identity: None
) -> None:
    """事故原样重放：naive 未来时间应该落库成功，而不是 500。"""
    tag = f"item244-{uuid.uuid4().hex[:10]}"
    due_at = (now_cn() + timedelta(hours=2)).replace(microsecond=0)
    try:
        response = await api_client.post(
            "/api/v1/wake/schedule",
            json={"due_at": due_at.replace(tzinfo=None).isoformat(), "reason": tag},
        )

        assert response.status_code == 200, response.text
        fact = response.json()["data"]["fact"]
        # 落库后再读出来必须是同一个时刻（naive 按上海解释，不是 UTC 也不是本地漂移）
        assert datetime.fromisoformat(fact["due_at"]) == due_at
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM agenda_item WHERE question = :q"), {"q": tag}
            )
            await session.commit()