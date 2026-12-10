"""删除记忆快照的真库契约：`DELETE ... RETURNING` 真删到行、幂等、用例提交。

为什么要真库：假仓储只验证「调用到没到」，验证不了 SQL 本身（RETURNING 是否带回行、
重复删是否返回 False）。库连不上整个文件 skip（同其它 `*_db.py`；worktree 用主 checkout 的 `.env`）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.memory_files import DeleteMemoryFile
from app.agent.domain.memory_files import sha256_of
from app.agent.infrastructure.models import AgentMemoryFile as MemoryFileRow
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
#: 探针 agent：不建外键，用 993 段避开真 agent（同其它 `*_db.py` 的约定）。
PROBE_AGENT_ID = agent_uuid(993279)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"记忆删除真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from agent_memory_file where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )


async def _seed(path: str, content: str) -> None:
    async with session_scope() as session:
        session.add(
            MemoryFileRow(
                agent_id=PROBE_AGENT_ID,
                path=path,
                content=content,
                sha256=sha256_of(content),
                size=len(content.encode("utf-8")),
                version=1,
            )
        )


async def test_delete_memory_file_removes_row_and_is_idempotent(db: None) -> None:
    await _seed("memory/a.md", "A\n")
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        assert await repo.delete_memory_file(PROBE_AGENT_ID, "memory/a.md") is True
    async with session_scope() as session:
        assert await SqlAgentRepository(session).get_memory_file(
            PROBE_AGENT_ID, "memory/a.md"
        ) is None
        # 重复删：行已经没了，返回 False（不抛错）
        assert await SqlAgentRepository(session).delete_memory_file(
            PROBE_AGENT_ID, "memory/a.md"
        ) is False


async def test_delete_memory_file_use_case_executes_on_real_db(db: None) -> None:
    await _seed("memory/b.md", "B\n")
    async with session_scope() as session:
        first = await DeleteMemoryFile(SqlAgentRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, path="memory/b.md"
        )
        assert first == {"path": "memory/b.md", "deleted": True}
    async with session_scope() as session:
        second = await DeleteMemoryFile(SqlAgentRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, path="memory/b.md"
        )
        assert second == {"path": "memory/b.md", "deleted": False}
