"""`run_prompt` 写入的**真库**契约（item 221 收尾·第二片）。

为什么必须真库：上一片 `test_prompt_report_contract.py` 把 `SqlPromptStore` 整个换成了
假 store，于是「200 且落库」那条用例**一次数据库都没碰**。真机上每轮
`POST /api/v1/agent/prompts` 都是 500：

```
sqlalchemy.exc.ProgrammingError: constraint "uq_run_prompt_turn" for table "run_prompt" does not exist
[SQL: INSERT INTO run_prompt (...) ... ON CONFLICT ON CONSTRAINT uq_run_prompt_turn DO NOTHING RETURNING run_prompt.id]
```

根因：迁移 `20261234_prompt01_run_prompt.py` 用 `op.create_index(..., unique=True)` 建的是
**唯一索引**，而 `ON CONFLICT ON CONSTRAINT` 只认 `pg_constraint` 里的真约束——库里
`pg_constraint` 只有 `pk_run_prompt`。假 store 让 CI 永远绿，所以这次**不 monkeypatch
存储层**：真 `session_scope()` + 真 `SqlPromptStore` + 真 `ReportPrompt` + 真 HTTP 路由。

库连不上整个文件 skip（CI 有 postgres 服务，必须真跑；本机要 `backend/.env` 的
`DATABASE_URL` 能连上，worktree 用主 checkout 的）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.application.prompt_report import ReportPrompt
from app.agent.infrastructure.prompt_repository import SqlPromptStore
from app.identity.api.deps import require_agent
from app.main import app
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
PROMPTS_URL = "/api/v1/agent/prompts"
#: 探针 agent：不建外键，使用该测试专属的稳定 UUID。
PROBE_AGENT_ID = agent_uuid(993191)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    """连不上库就 skip：本用例的全部价值都在真 Postgres 上。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"run_prompt 真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")
    yield


def _session_id() -> str:
    return f"wake:probe-{uuid.uuid4()}"


async def _cleanup(session_id: str) -> None:
    """把自己插的行删掉：`run_prompt` 是统计口径表，探针数据不许留。"""
    async with session_scope() as session:
        await session.execute(
            text("delete from run_prompt where session_id = :sid"), {"sid": session_id}
        )


async def _rows(session_id: str) -> list[tuple[int, str]]:
    async with session_scope() as session:
        result = await session.execute(
            text("select id, variant from run_prompt where session_id = :sid order by id"),
            {"sid": session_id},
        )
        return [(int(row[0]), str(row[1])) for row in result.all()]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_insert_if_absent_is_idempotent_on_real_db(db: None) -> None:
    """同一 `(agent_id, session_id, variant, attempt)` 连插两次：先 created，后不抛异常。

    回归 `constraint "uq_run_prompt_turn" ... does not exist`：唯一索引形态下
    `ON CONFLICT ON CONSTRAINT` 直接 ProgrammingError，第二次插入就会炸。
    """
    session_id = _session_id()
    kwargs = {
        "agent_id": PROBE_AGENT_ID,
        "session_id": session_id,
        "variant": "full",
        "attempt": 0,
        "content": "## 一、你是谁\n\n探针 prompt。\n",
    }
    try:
        async with session_scope() as session:
            first = await ReportPrompt(SqlPromptStore(session)).execute(**kwargs)
        async with session_scope() as session:
            second = await ReportPrompt(SqlPromptStore(session)).execute(**kwargs)

        assert first["created"] is True
        assert second["created"] is False
        assert second["id"] == first["id"]
        assert await _rows(session_id) == [(int(first["id"]), "full")]
    finally:
        await _cleanup(session_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_report_prompt_route_returns_200_twice_on_real_db(db: None) -> None:
    """真路由 + 真仓储：两次上报都 200（第二次 `created=false`），库里只有一行。

    这一条是真机 500 的端到端回归——只覆盖鉴权依赖（`require_agent`），存储层是真的。
    """
    session_id = _session_id()
    body = {
        "run_id": 1075,
        "session_id": session_id,
        "batch_id": "turn-probe",
        "variant": "full",
        "attempt": 0,
        "content": "## 一、你是谁\n\n探针 prompt。\n",
        "sections": [],
        "reported_at": "2026-11-25T09:40:00+08:00",
    }
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=PROBE_AGENT_ID)
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.post(PROMPTS_URL, json=body)
            second = await client.post(PROMPTS_URL, json=body)

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["data"]["fact"]["created"] is True
        assert second.json()["data"]["fact"]["created"] is False
        rows = await _rows(session_id)
        assert len(rows) == 1
        assert rows[0][0] == int(first.json()["data"]["fact"]["id"])
    finally:
        app.dependency_overrides.pop(require_agent, None)
        await _cleanup(session_id)
