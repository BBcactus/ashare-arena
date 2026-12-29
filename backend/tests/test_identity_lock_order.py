"""身份域写路径的锁序回归：`UnbindEngine` / `SqlUserPurge` 必须「agent 行先、apikey 行后」。

为什么要有这一组：`DeleteAgent` 先 `SELECT ... FOR UPDATE` 锁 agent 行、再吊销 apikey；
`UnbindEngine` 与 `SqlUserPurge.purge` 曾经是反序（先吊销/删 apikey、后写/删 agent）。
两笔并发时就是 ABBA：PostgreSQL 报 `deadlock detected`，被中止的是删除侧的
`UPDATE apikey SET status='revoked'`（DeleteAgent 500、事务整体回滚）。

用例用真库 + 屏障暂停在「apikey 已动、agent 还没动」的位置，把交错固定下来；
锁序一旦改回反序，两笔必然互相等锁 → 至少一笔抛 `DBAPIError`（deadlock detected），
用例变红。锁序约定见 `docs/data-model.md` §约定。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.identity.application.admin_users import DeleteUser
from app.identity.application.agents import (
    DeleteAgent,
    DeleteAgentResult,
    IssueApiKey,
    UnbindEngine,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.user_purge import SqlUserPurge
from app.shared.agent_purge.sql_store import SqlAgentPurge
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import NotFound

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
PREFIX = "lockorder-"


@pytest_asyncio.fixture(autouse=True, loop_scope=LOOP_SCOPE)
async def _require_db() -> AsyncIterator[None]:
    """没有测试库时整组 skip（与 conftest 的「DB 不可用自动 skip」同口径）。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception:  # noqa: BLE001 - 连不上就 skip，错误本身由别的真库用例暴露
        pytest.skip("测试库不可用")
    yield


def _tag(name: str) -> str:
    return f"{PREFIX}{name}-{uuid.uuid4().hex[:10]}"


async def _seed_agent(
    *, owner_user_id: UUID | None = None, with_history: bool = True
) -> tuple[UUID, UUID]:
    """造一个独立 agent（可挂到某个用户名下），返回 `(agent_id, principal_id)`。"""
    name = _tag("agent")
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": name},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent "
                    "(principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
                    "RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": name,
                    "ns": f"agent.{name}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        if with_history:
            await session.execute(
                text(
                    "INSERT INTO chat_message (agent_id, role, content) "
                    "VALUES (:aid, 'agent', 'lock-order')"
                ),
                {"aid": agent_id},
            )
        await session.commit()
    async with session_scope() as session:
        await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent_id)
    return agent_id, principal_id


async def _seed_user_with_agent() -> tuple[UUID, UUID, UUID, str]:
    """造一个用户 + 该用户名下一个带历史的 agent，返回 `(user_id, user pid, agent_id, username)`。"""
    username = _tag("user")
    async with session_scope() as session:
        user_principal = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :name) RETURNING id"
                ),
                {"name": username},
            )
        ).scalar_one()
        user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :username, 'active') RETURNING id"
                ),
                {"pid": user_principal, "username": username},
            )
        ).scalar_one()
        await session.commit()
    agent_id, _agent_principal = await _seed_agent(owner_user_id=user_id)
    return user_id, user_principal, agent_id, username


async def _drop_agent(agent_id: UUID, principal_id: UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"), {"pid": principal_id}
        )
        await session.execute(
            text("DELETE FROM pairing_code WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("DELETE FROM chat_message WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id})
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
        )
        await session.commit()


async def _drop_user(user_id: UUID, user_principal: UUID) -> None:
    async with session_scope() as session:
        agent_principals = (
            (
                await session.execute(
                    text("SELECT principal_id FROM agent WHERE owner_user_id = :uid"),
                    {"uid": user_id},
                )
            )
            .scalars()
            .all()
        )
        for principal_id in agent_principals:
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"),
                {"pid": principal_id},
            )
            await session.execute(
                text(
                    "DELETE FROM chat_message WHERE agent_id IN "
                    "(SELECT id FROM agent WHERE owner_user_id = :uid)"
                ),
                {"uid": user_id},
            )
        await session.execute(
            text("DELETE FROM agent WHERE owner_user_id = :uid"), {"uid": user_id}
        )
        for principal_id in agent_principals:
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
            )
        await session.execute(
            text("DELETE FROM user_account WHERE id = :uid"), {"uid": user_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": user_principal}
        )
        await session.commit()


class _PausingSetEngineRepo(SqlIdentityRepository):
    """暂停在 `set_agent_engine` 执行前：此刻「apikey 已吊销、agent 行还没被这张单子锁」。"""

    def __init__(
        self,
        session: Any,
        *,
        at_apikey_done: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._at = at_apikey_done
        self._release = release

    async def set_agent_engine(  # type: ignore[override]
        self, agent_id: UUID, engine: Any, bound_at: Any
    ) -> Any:
        self._at.set()
        await self._release.wait()
        return await super().set_agent_engine(agent_id, engine, bound_at)


class _PausingSession:
    """`AsyncSession` 的薄包装：在指定的 DELETE 语句执行后暂停，其余原样转发。

    这样 `SqlUserPurge.purge` 的真实实现（含开头锁 agent 行那一步）原样执行，
    只把「apikey 已删、agent 还没删」的窗口固定下来。
    """

    def __init__(
        self,
        session: Any,
        *,
        marker: str,
        at_apikey_done: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self._session = session
        self._marker = marker
        self._at = at_apikey_done
        self._release = release

    async def execute(self, statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        result = await self._session.execute(statement, params, *args, **kwargs)
        if self._marker in str(statement):
            self._at.set()
            await self._release.wait()
        return result


async def _active_key_count(principal_id: UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM apikey "
                        "WHERE principal_id = :pid AND status = 'active'"
                    ),
                    {"pid": principal_id},
                )
            ).scalar_one()
        )


def _assert_no_deadlock(result: Any) -> None:
    assert not isinstance(result, DBAPIError), f"并发写出现 DB 错误（死锁？）：{result!r}"


@module_loop
async def test_unbind_and_delete_same_agent_do_not_deadlock() -> None:
    """解绑跑「apikey → agent」、删除跑「agent → apikey」就会 ABBA；两边都必须 agent 先。"""
    agent_id, principal_id = await _seed_agent(with_history=True)
    at_apikey_done = asyncio.Event()
    release = asyncio.Event()
    try:
        async def _unbind():
            async with session_scope() as session:
                repo = _PausingSetEngineRepo(
                    session, at_apikey_done=at_apikey_done, release=release
                )
                return await UnbindEngine(repo).execute(agent_id=agent_id)

        async def _delete():
            await at_apikey_done.wait()
            async with session_scope() as session:
                return await DeleteAgent(
                    SqlIdentityRepository(session), SqlAgentPurge(session)
                ).execute(agent_id=agent_id)

        unbind_task = asyncio.create_task(_unbind())
        delete_task = asyncio.create_task(_delete())
        await asyncio.wait_for(at_apikey_done.wait(), timeout=10)
        # 让删除走到它的吊销语句；旧锁序会在这里与解绑互相等锁。
        await asyncio.sleep(0.5)
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(unbind_task, delete_task, return_exceptions=True), timeout=20
        )
    finally:
        release.set()
        await _drop_agent(agent_id, principal_id)

    for result in results:
        _assert_no_deadlock(result)
    assert isinstance(results[0], tuple), f"解绑失败：{results[0]!r}"
    assert isinstance(results[1], DeleteAgentResult), f"删除失败：{results[1]!r}"
    assert await _active_key_count(principal_id) == 0


@module_loop
async def test_user_purge_and_delete_agent_do_not_deadlock() -> None:
    """清库先 `DELETE apikey`、后 `DELETE agent`；删除 agent 反着来 → ABBA。

    清库开头必须先按 id 升序 `SELECT ... FOR UPDATE` 锁该用户的 agent 行。
    """
    user_id, user_principal, agent_id, username = await _seed_user_with_agent()
    at_apikey_done = asyncio.Event()
    release = asyncio.Event()
    try:
        async def _purge():
            async with session_scope() as session:
                purge = SqlUserPurge(
                    _PausingSession(
                        session,
                        marker="delete from apikey where principal_id",
                        at_apikey_done=at_apikey_done,
                        release=release,
                    )
                )
                return await DeleteUser(SqlIdentityRepository(session), purge).execute(
                    user_id, confirm_username=username
                )

        async def _delete():
            await at_apikey_done.wait()
            async with session_scope() as session:
                return await DeleteAgent(
                    SqlIdentityRepository(session), SqlAgentPurge(session)
                ).execute(agent_id=agent_id)

        purge_task = asyncio.create_task(_purge())
        delete_task = asyncio.create_task(_delete())
        await asyncio.wait_for(at_apikey_done.wait(), timeout=10)
        await asyncio.sleep(0.5)
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(purge_task, delete_task, return_exceptions=True), timeout=20
        )
    finally:
        release.set()
        await _drop_user(user_id, user_principal)

    for result in results:
        _assert_no_deadlock(result)
    # 清库先提交、agent 行已不存在：删除侧读到终态，必须干净地 404，不能是 500。
    assert not isinstance(results[0], Exception), f"清库失败：{results[0]!r}"
    assert isinstance(results[1], NotFound), f"删除应 404：{results[1]!r}"

    async with session_scope() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT (SELECT count(*) FROM agent WHERE id = :aid), "
                        "(SELECT count(*) FROM user_account WHERE id = :uid), "
                        "(SELECT count(*) FROM principal WHERE id = :pid)"
                    ),
                    {"aid": agent_id, "uid": user_id, "pid": user_principal},
                )
            )
            .one()
        )
    assert tuple(rows) == (0, 0, 0)