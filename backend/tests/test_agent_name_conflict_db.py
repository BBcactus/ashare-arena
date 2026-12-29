"""重复 agent 名的 409 口径（真实 Postgres）。

P2：名字只在活着的 agent 之间唯一（部分唯一索引 `uq_agent_name_active`）。修复前创建
撞约束会把 `IntegrityError` 冒到 ASGI → 500。这里走真实 app（含 `DomainError → HTTP`
异常处理器与真实 repository）验证三件事：

1. **串行同名** → 409 `agent.name_taken`，一条 agent / principal 都不多留（预检拦截）；
2. **并发 2 / 4 路同名** → 恰 1 个 200、其余全是同一个 409（预检窗口由唯一索引兜底），
   且 loser 的 principal 随事务回滚，不留孤儿；
3. **改名撞名** → PATCH 同样 409（`uq_agent_name_active` 与创建共用一套口径）；
4. 名字**全库唯一、不限 owner**；**软删让出名字**，同名可以重建。

DB 不可用时整个文件 skip（与 `tests/test_agent_delete_db.py` 同口径）。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update

from app.identity.api.deps import require_user
from app.identity.application.users import UserContext
from app.identity.domain.agent_name import DuplicateAgentNameError
from app.identity.domain.models import UserAccount as DomainUser
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import Principal as PrincipalRow
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.events.infrastructure.models import WakePolicy as WakePolicyRow
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc
from tests.identity_fixtures import user_uuid

LOOP_SCOPE = "session"
OWNER_A = user_uuid(999161)
OWNER_B = user_uuid(999162)
ROLE = "稳健打板手"


def _ctx(owner_id) -> UserContext:
    return UserContext(
        user=DomainUser(
            id=owner_id,
            principal_id=owner_id,
            username=f"name409-{owner_id.int % 100000}",
            display_name="name-409",
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=owner_id,
    )


async def _fake_require_user(request: Request) -> UserContext:
    """测试身份：`X-Test-Owner: b` 切到第二个 owner，默认 A。"""
    return _ctx(OWNER_B if request.headers.get("x-test-owner") == "b" else OWNER_A)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def name_client() -> AsyncIterator[AsyncClient]:
    """真 app + 可切换 owner 的 `require_user`；不跑 lifespan（创建/改名不依赖容器）。"""
    from app.main import app

    try:
        async with session_scope() as session:
            await session.scalar(select(func.count()).select_from(AgentRow))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"重名真库用例需要 backend/.env 的 DATABASE_URL：{exc}")

    app.dependency_overrides[require_user] = _fake_require_user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(require_user, None)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def disposable_names() -> AsyncIterator[list[str]]:
    """本用例用过的名字：teardown 连同 principal / 唤醒策略一起清掉。"""
    names: list[str] = []
    yield names
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(AgentRow.id, AgentRow.principal_id).where(AgentRow.name.in_(names))
            )
        ).all()
        if rows:
            ids = [row.id for row in rows]
            principal_ids = list({row.principal_id for row in rows})
            await session.execute(
                delete(WakePolicyRow).where(WakePolicyRow.agent_id.in_(ids))
            )
            await session.execute(delete(AgentRow).where(AgentRow.id.in_(ids)))
            await session.execute(
                delete(PrincipalRow).where(PrincipalRow.id.in_(principal_ids))
            )


async def _create(client: AsyncClient, name: str, *, owner: str = "a"):
    return await client.post(
        "/api/v1/my/agents",
        json={"name": name, "role": ROLE},
        headers={"x-test-owner": owner},
    )


async def _live_count(name: str) -> int:
    async with session_scope() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(AgentRow)
                .where(AgentRow.name == name, AgentRow.deleted_at.is_(None))
            )
            or 0
        )


async def _principal_count(name: str) -> int:
    async with session_scope() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(PrincipalRow)
                .where(PrincipalRow.display_name == name)
            )
            or 0
        )


def _assert_name_taken(response, name: str) -> None:
    assert response.status_code == 409, response.text
    payload = response.json()
    assert payload["data"]["code"] == "agent.name_taken"
    assert payload["data"]["detail"] == {"name": name}
    assert "已被占用" in payload["data"]["message"]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_serial_duplicate_name_is_409_without_extra_rows(name_client, disposable_names):
    name = f"dup-serial-{uuid.uuid4().hex[:10]}"
    disposable_names.append(name)

    first = await _create(name_client, name)
    assert first.status_code == 200, first.text
    winner_id = first.json()["data"]["agent_id"]

    second = await _create(name_client, name)
    _assert_name_taken(second, name)

    assert await _live_count(name) == 1
    # 预检在 create_principal 之前：失败那次一条 principal 都不留。
    assert await _principal_count(name) == 1
    async with session_scope() as session:
        row = await session.scalar(select(AgentRow).where(AgentRow.name == name))
        assert str(row.id) == winner_id


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
@pytest.mark.parametrize("racers", [2, 4])
async def test_concurrent_duplicate_name_exactly_one_wins(
    name_client, disposable_names, racers: int
):
    name = f"dup-race{racers}-{uuid.uuid4().hex[:10]}"
    disposable_names.append(name)

    responses = await asyncio.gather(*[_create(name_client, name) for _ in range(racers)])

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200] + [409] * (racers - 1), [r.text for r in responses]
    for response in responses:
        if response.status_code == 409:
            _assert_name_taken(response, name)

    assert await _live_count(name) == 1
    # 并发兜底：loser 的 principal 随事务回滚，不留孤儿（只有赢家的那条）。
    assert await _principal_count(name) == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_same_name_across_owners_is_409(name_client, disposable_names):
    """名字全库唯一（不限 owner）：A 占着的名字，B 也建不了。"""
    name = f"dup-owner-{uuid.uuid4().hex[:10]}"
    disposable_names.append(name)

    first = await _create(name_client, name, owner="a")
    assert first.status_code == 200, first.text
    assert first.json()["data"]["owner_user_id"] == str(OWNER_A)

    second = await _create(name_client, name, owner="b")
    _assert_name_taken(second, name)
    assert await _live_count(name) == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_soft_deleted_name_can_be_reused(name_client, disposable_names):
    """软删让出名字：同名可以重建（索引只约束 `deleted_at IS NULL`）。"""
    name = f"dup-reuse-{uuid.uuid4().hex[:10]}"
    disposable_names.append(name)

    first = await _create(name_client, name)
    assert first.status_code == 200, first.text
    old_id = first.json()["data"]["agent_id"]

    async with session_scope() as session:
        await session.execute(
            update(AgentRow)
            .where(AgentRow.name == name)
            .values(deleted_at=now_utc(), status="disabled")
        )

    again = await _create(name_client, name)
    assert again.status_code == 200, again.text
    assert again.json()["data"]["agent_id"] != old_id
    assert await _live_count(name) == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_rename_to_taken_name_is_409(name_client, disposable_names):
    """改名撞别人活着的名字：与创建同一个 409，不是 500。"""
    taken = f"dup-taken-{uuid.uuid4().hex[:10]}"
    mover = f"dup-mover-{uuid.uuid4().hex[:10]}"
    disposable_names.extend([taken, mover])

    assert (await _create(name_client, taken)).status_code == 200
    moved = await _create(name_client, mover)
    assert moved.status_code == 200, moved.text
    mover_id = moved.json()["data"]["agent_id"]

    response = await name_client.patch(
        f"/api/v1/my/agents/{mover_id}",
        json={"name": taken},
    )
    _assert_name_taken(response, taken)
    # 改名失败不落库：原名字还是活的、目标名字仍只有一条。
    assert await _live_count(taken) == 1
    assert await _live_count(mover) == 1

    # 改成自己的现名不是冲突（幂等），避免前端「只改打法」连带传 name 时误报。
    same = await name_client.patch(
        f"/api/v1/my/agents/{mover_id}",
        json={"name": mover},
    )
    assert same.status_code == 200, same.text


async def _insert_agent(repo: SqlIdentityRepository, name: str):
    principal = await repo.create_principal(kind="agent", display_name=name)
    return await repo.create_agent(
        principal_id=principal.id,
        name=name,
        role=ROLE,
        max_position_pct=0.2,
        max_gross_pct=1.0,
        max_daily_loss_pct=0.03,
        max_trades_per_day=5,
        auto_level="L2",
        memory_namespace=f"agent.{name}",
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_repository_duplicate_insert_and_rename_raise_domain_signal(disposable_names):
    """直连 repository：真实 PG 约束 → `DuplicateAgentNameError`（不是裸 IntegrityError）。

    并发 HTTP 用例里 loser 可能被预检先拦下，未必走到约束分支；这里绕过预检直插，
    确定性覆盖 `_is_agent_name_conflict` 的异常链解包（sqlstate 在 SQLAlchemy 包装层、
    constraint_name 在 asyncpg 原始异常上）。
    """
    name = f"dup-repo-{uuid.uuid4().hex[:10]}"
    other = f"dup-repo2-{uuid.uuid4().hex[:10]}"
    disposable_names.extend([name, other])

    async with session_scope() as session:
        await _insert_agent(SqlIdentityRepository(session), name)
        other_agent = await _insert_agent(SqlIdentityRepository(session), other)

    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        # principal 已经 flush 进事务；撞约束后 repository 必须把它一起回滚。
        with pytest.raises(DuplicateAgentNameError):
            await _insert_agent(repo, name)

    assert await _live_count(name) == 1
    assert await _principal_count(name) == 1

    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        with pytest.raises(DuplicateAgentNameError):
            await repo.update_agent_profile(other_agent.id, name=name)

    assert await _live_count(name) == 1
    assert await _live_count(other) == 1