"""用户作用域活动流（item 158）：`GET /my/activity`。

为什么还要这个接口：`GET /activity` 是 **agent 通道**（agent 只看自己），owner 在群聊
页没有「我名下所有 agent 都在忙什么」的视角。这里按登录用户聚合，每条带
`agent_id` / `agent_name`，归属过滤与越权 404 都在路由层完成。

两层覆盖：
1. 单测（不连库）：多个 agent 合成一条倒序时间线、按 agent 筛选、分类筛选、
   分页 `total` 是下界且 `truncated` 自报；同时守 `GetActivity` 的 agent 语义没被改。
2. 真库用例：401（未登录）/ 404（agent 不在名下，防枚举）/ 200（信封与真实 note）。
DB 不可用时真库用例整段 skip（与 `conftest.api_client` 同口径）。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.application.activity import GetActivity, ListMyActivity
from app.agent.domain.models import Note
from app.shared.kernel.time import CN_TZ

LOOP_SCOPE = "session"
from tests.identity_fixtures import agent_uuid, principal_uuid, user_uuid

OWNER_ID = user_uuid(999158)
ACTOR = "test-my-activity"

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)


# --------------------------------------------------------------------------- 单测


class FakeActivityRepo:
    """按 agent_id 过滤的内存实现：归属口径必须能被用例证明。"""

    def __init__(self, *, notes=(), plans=(), agenda=()) -> None:
        self._notes = list(notes)
        self._plans = list(plans)
        self._agenda = list(agenda)

    async def list_notes(self, *, agent_id, subject=None, limit=50):
        return [note for note in self._notes if note.agent_id == agent_id][:limit]

    async def list_plans(self, *, agent_id, status=None, limit=50):
        return [plan for plan in self._plans if plan.agent_id == agent_id][:limit]

    async def list_agenda(self, *, agent_id, status=None, limit=50):
        return [item for item in self._agenda if item.agent_id == agent_id][:limit]


class FakeRunStore:
    def __init__(self, runs=(), wakes=(), events=()) -> None:
        self._runs = list(runs)
        self._wakes = list(wakes)
        self._events = list(events)

    async def list_runs(self, agent_id: int, limit: int = 50):
        return [run for run in self._runs if run.agent_id == agent_id][:limit]

    async def list_wakes(self, *, agent_id=None, status=None, limit=50):
        return [wake for wake in self._wakes if wake.agent_id == agent_id][:limit]

    async def list_events_by_ids(self, ids):
        wanted = set(ids)
        return [event for event in self._events if event.id in wanted]


def _note(note_id: int, agent_id: int, *, hour: int) -> Note:
    at = datetime(2026, 11, 20, hour, 0, tzinfo=UTC)
    return Note(
        id=note_id,
        agent_id=agent_id,
        subject="600000",
        claim=f"封单很强-{note_id}",
        evidence="盘口",
        confidence=0.7,
        as_of=at,
        created_at=at,
    )


def _activity(notes=()) -> ListMyActivity:
    return ListMyActivity(FakeActivityRepo(notes=notes), FakeRunStore())


def test_merges_agents_newest_first_with_attribution() -> None:
    fact = asyncio.run(
        _activity([_note(1, agent_id=1, hour=2), _note(2, agent_id=2, hour=3)]).execute(
            agents=[(1, "稳妥一号"), (2, "激进二号")]
        )
    ).fact

    assert [item["agent_id"] for item in fact["items"]] == [2, 1]
    assert [item["agent_name"] for item in fact["items"]] == ["激进二号", "稳妥一号"]
    assert fact["count"] == 2
    assert fact["agent_id"] is None
    assert fact["pagination"] == {
        "page": 1,
        "page_size": 50,
        "total": 2,
        "total_pages": 1,
    }
    assert fact["truncated"] is False
    assert fact["complete"] is True


def test_agent_channel_still_sees_only_itself() -> None:
    """`GET /activity` 的 agent 语义不变：只返回自己的条目，且不带 agent 归属字段。"""
    repo = FakeActivityRepo(
        notes=[_note(1, agent_id=1, hour=2), _note(2, agent_id=2, hour=3)]
    )
    fact = asyncio.run(GetActivity(repo, FakeRunStore()).execute(1, limit=10)).fact

    assert [item["title"] for item in fact["items"]] == ["记笔记 · 600000"]
    assert "agent_id" not in fact["items"][0]


def test_filters_by_agent() -> None:
    fact = asyncio.run(
        _activity([_note(1, agent_id=1, hour=2), _note(2, agent_id=2, hour=3)]).execute(
            agents=[(1, "稳妥一号"), (2, "激进二号")], agent_id=1
        )
    ).fact

    assert [item["agent_id"] for item in fact["items"]] == [1]
    assert fact["agent_id"] == 1
    assert fact["count"] == 1


def test_category_filter_applies_to_merged_feed() -> None:
    notes = [_note(1, agent_id=1, hour=2), _note(2, agent_id=2, hour=3)]
    agents = [(1, "稳妥一号"), (2, "激进二号")]

    memory = asyncio.run(_activity(notes).execute(agents=agents, category="memory")).fact
    assert memory["category"] == "memory"
    assert len(memory["items"]) == 2

    # 非法分类退化成「不过滤」，与 `GetActivity` 同口径
    bogus = asyncio.run(_activity(notes).execute(agents=agents, category="bogus")).fact
    assert bogus["category"] is None
    assert len(bogus["items"]) == 2


def test_paginates_with_lower_bound_total() -> None:
    notes = [_note(index, agent_id=1, hour=index) for index in (1, 2, 3)]
    activity = _activity(notes)
    agents = [(1, "稳妥一号")]

    first = asyncio.run(activity.execute(agents=agents, page=1, page_size=2)).fact
    assert [item["detail"]["claim"] for item in first["items"]] == [
        "封单很强-3",
        "封单很强-2",
    ]
    # total 是下界（每个 agent 只多取 1 条），但「还有下一页」必须自报
    assert first["pagination"] == {
        "page": 1,
        "page_size": 2,
        "total": 3,
        "total_pages": 2,
    }
    assert first["truncated"] is True
    assert first["complete"] is False

    second = asyncio.run(activity.execute(agents=agents, page=2, page_size=2)).fact
    assert [item["detail"]["claim"] for item in second["items"]] == ["封单很强-1"]
    # `truncated` 的口径是「本页不是全部」，不是「还有下一页」：第 2 页只装下 1 条
    assert second["truncated"] is True
    assert second["complete"] is False


def test_empty_scope_returns_empty_page_not_gap() -> None:
    fact = asyncio.run(_activity().execute(agents=[])).fact

    assert fact["items"] == []
    assert fact["count"] == 0
    assert fact["pagination"]["total"] == 0
    assert fact["truncated"] is False


# ----------------------------------------------------------------------- 真库路由


def _user_ctx():
    from app.identity.application.users import UserContext
    from app.identity.domain.models import UserAccount as DomainUser

    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=principal_uuid(999158),
            username=ACTOR,
            display_name=ACTOR,
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=principal_uuid(999158),
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def activity_client() -> AsyncIterator[AsyncClient]:
    """真 app + 冒充业主的 `require_user`。

    **函数级**：`dependency_overrides` 挂在进程里唯一的 `app` 上，session 级会把
    「冒充业主 999158」泄漏到后面所有模块。
    """
    from app.identity.api.deps import require_user
    from app.main import app
    from app.shared.infra.db import session_scope

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"真库用例需要 backend/.env 的 DATABASE_URL：{exc}")

    app.dependency_overrides[require_user] = _user_ctx
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(require_user, None)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def temp_agent() -> AsyncIterator[int]:
    """造一个归 OWNER_ID 的临时 agent（含 principal），用完删干净。"""
    from app.shared.infra.db import session_scope

    tag = f"item158-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO principal (kind, display_name) "
                        "VALUES ('agent', :tag) RETURNING id"
                    ),
                    {"tag": tag},
                )
            ).scalar_one()
        )
        agent_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                        "owner_user_id, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
                        "RETURNING id"
                    ),
                    {
                        "pid": principal_id,
                        "name": tag,
                        "ns": f"agent.{tag}",
                        "owner": OWNER_ID,
                    },
                )
            ).scalar_one()
        )
    try:
        yield agent_id
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM note WHERE agent_id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
            )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_requires_login() -> None:
    """未登录 401：`/my/*` 是用户作用域，agent apikey 不能进来。"""
    from app.main import app

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/v1/my/activity")

    assert response.status_code == 401
    assert response.json()["data"]["code"] == "auth.missing_token"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_foreign_agent_is_404(
    activity_client: AsyncClient, temp_agent: int
) -> None:
    """`agent_id` 不在名下 → 404（与「不存在」同一个响应，不泄露存在性）。"""
    response = await activity_client.get(
        "/api/v1/my/activity", params={"agent_id": str(agent_uuid(999000))}
    )

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "agent.not_owned"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_returns_note_with_agent_attribution(
    activity_client: AsyncClient, temp_agent: int
) -> None:
    """真实链路：note 落库 → 活动流带 `agent_id` / `agent_name` + 分页信封。"""
    from app.agent.infrastructure.models import Note as NoteRow
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        session.add(
            NoteRow(
                agent_id=temp_agent,
                subject="600000",
                claim="封单很强",
                evidence="盘口",
                confidence=0.7,
                as_of=NOW,
            )
        )

    response = await activity_client.get(
        "/api/v1/my/activity", params={"agent_id": temp_agent}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["agent_id"] == str(temp_agent)
    assert data["pagination"]["total"] == 1
    assert data["truncated"] is False
    item = data["items"][0]
    assert item["kind"] == "note"
    assert item["agent_id"] == str(temp_agent)
    assert item["title"] == "记笔记 · 600000"
    assert item["detail"]["claim"] == "封单很强"
