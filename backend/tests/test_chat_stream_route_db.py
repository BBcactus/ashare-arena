"""`GET /api/v1/chat/stream` 回归：SSE 路由必须真的推出消息，不能 500 / TypeError。

bug：路由把 keyword-only 的 `SqlAgentRepository.list_chat_messages(*, agent_id, ...)`
按位置传成 `list_chat_messages(agent_id, ...)`，`TypeError` 在生成器里抛出 →
聊天流式通道整条不可用。mypy 默认不检查无类型注解的内部函数体（`async def generator()`），
所以只有真的走一遍 SSE 才看得见，这里就用 TestClient 打真实 app。

跨事件循环：全量套件里 `app.shared.infra.db` 的全局 engine 已被 session 级 loop 建过，
而 TestClient 在自己的线程 loop 里跑 app。测试把 engine 换成 `NullPool`（连接即用即关，
不跨 loop 复用连接）并只在用例期间替换，结束后恢复。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.core.config import settings
from app.shared.infra import db as db_module
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.uuid_values import json_dumps

PREFIX = "chat-stream-"


@dataclass
class Seeded:
    agent_id: uuid.UUID
    owner_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    agent_principal_id: uuid.UUID
    jwt: str
    content: str


async def _seed() -> Seeded:
    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": owner_principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, engine, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'claude', 'active') "
                    "RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        content = f"{PREFIX}hello from user"
        await SqlAgentRepository(session).create_chat_message(
            agent_id=agent_id, role="user", content=content
        )
        await session.commit()

    jwt, _expires = encode_token(
        subject=owner_principal_id,
        claims={"uid": str(owner_user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return Seeded(
        agent_id=agent_id,
        owner_principal_id=owner_principal_id,
        owner_user_id=owner_user_id,
        agent_principal_id=agent_principal_id,
        jwt=jwt,
        content=content,
    )


async def _drop(seeded: Seeded) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM chat_message WHERE agent_id = :aid"), {"aid": seeded.agent_id}
        )
        await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": seeded.agent_id})
        await session.execute(
            text("DELETE FROM user_account WHERE id = :uid"), {"uid": seeded.owner_user_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id IN (:apid, :opid)"),
            {"apid": seeded.agent_principal_id, "opid": seeded.owner_principal_id},
        )
        await session.commit()


@pytest.fixture
def stream_client(monkeypatch) -> Iterator[tuple[TestClient, Seeded]]:
    # NullPool：连接随用随关，seed（asyncio.run 的临时 loop）与 TestClient 的线程 loop
    # 不会拿到绑在别的 loop 上的连接。
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        json_serializer=json_dumps,
    )
    monkeypatch.setattr(db_module, "_engine", engine)
    monkeypatch.setattr(
        db_module,
        "_session_factory",
        async_sessionmaker(engine, expire_on_commit=False, autoflush=False),
    )

    seeded = asyncio.run(_seed())
    from app.main import app

    client = TestClient(app)
    try:
        yield client, seeded
    finally:
        client.close()
        asyncio.run(_drop(seeded))
        asyncio.run(engine.dispose())


def _headers(seeded: Seeded) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {seeded.jwt}",
        "X-Arena-Agent": str(seeded.agent_id),
    }


def test_chat_stream_pushes_seeded_message(stream_client: tuple[TestClient, Seeded]) -> None:
    client, seeded = stream_client

    with client.stream(
        "GET",
        "/api/v1/chat/stream",
        headers=_headers(seeded),
        params={"limit": 10},
    ) as response:
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        # 修复前：生成器里 `list_chat_messages(agent_id, ...)` 抛 TypeError，
        # 读到第一行就炸；修复后应收到一条 messages 事件。
        lines = response.iter_lines()
        assert next(lines) == "event: messages"
        data = next(lines)
        assert data.startswith("data: ")
        assert seeded.content in data