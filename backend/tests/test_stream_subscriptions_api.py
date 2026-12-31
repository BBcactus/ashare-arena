"""M3 订阅 REST 路由审计实测（真库）：`audit_log.subject_id` 记真实代码列表。

字符串 `codes` 不能按字符拆开（旧 bug 会成 `6,0,0,5,1,9`）；列表输入保持逗号拼接；
超过 64 字符按 64 截断。库不可用时整个文件 skip。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.identity.api.deps import require_agent, require_read_agent
from app.marketdata.infrastructure.stream_subscriptions import (
    InMemoryStreamSubscriptionRegistry,
)
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def client() -> AsyncIterator[tuple[AsyncClient, uuid.UUID]]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from audit_log limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"订阅审计真库用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    agent_id = agent_uuid(0x631A)
    identity = SimpleNamespace(
        agent=SimpleNamespace(id=agent_id), principal=SimpleNamespace(id=1)
    )
    previous_registry = getattr(app.state, "quote_stream_subscriptions", None)
    app.state.quote_stream_subscriptions = InMemoryStreamSubscriptionRegistry()
    app.dependency_overrides[require_agent] = lambda: identity
    app.dependency_overrides[require_read_agent] = lambda: identity
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http, agent_id
    finally:
        app.dependency_overrides.pop(require_agent, None)
        app.dependency_overrides.pop(require_read_agent, None)
        if previous_registry is None:
            del app.state.quote_stream_subscriptions
        else:
            app.state.quote_stream_subscriptions = previous_registry
        async with session_scope() as session:
            await session.execute(
                text(
                    "delete from audit_log where actor_id = :actor and action like 'stream.%'"
                ),
                {"actor": str(agent_id)},
            )
            await session.commit()


async def _audit_subject_ids(agent_id: uuid.UUID) -> list[str | None]:
    async with session_scope() as session:
        rows = await session.execute(
            text(
                "select subject_id from audit_log "
                "where actor_id = :actor and action = 'stream.subscribe' order by id"
            ),
            {"actor": str(agent_id)},
        )
        return [row[0] for row in rows]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_subscribe_audit_subject_id_string_and_list(
    client: tuple[AsyncClient, uuid.UUID],
) -> None:
    http, agent_id = client
    via_string = await http.post(
        "/api/v1/market/stream/subscriptions",
        json={"codes": "600000,000001"},
    )
    assert via_string.status_code == 200, via_string.text
    assert via_string.json()["data"]["gap"] is None

    via_list = await http.post(
        "/api/v1/market/stream/subscriptions",
        json={"codes": ["600002", "600003"]},
    )
    assert via_list.status_code == 200, via_list.text
    assert via_list.json()["data"]["gap"] is None

    ids = await _audit_subject_ids(agent_id)
    assert ids == ["600000,000001", "600002,600003"]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_subscribe_audit_subject_id_is_bounded_to_64_chars(
    client: tuple[AsyncClient, uuid.UUID],
) -> None:
    http, agent_id = client
    codes = [f"6000{index:02d}" for index in range(12)]
    response = await http.post(
        "/api/v1/market/stream/subscriptions",
        json={"codes": codes},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["gap"] is None

    ids = await _audit_subject_ids(agent_id)
    assert len(ids) == 1
    assert ids[0] is not None and len(ids[0]) == 64
    assert ids[0] == ",".join(codes)[:64]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_unsubscribe_returns_api_envelope(
    client: tuple[AsyncClient, uuid.UUID],
) -> None:
    """DELETE 必须返回 api_ok envelope（含 fact.removed/not_found）——MCP stream_unsubscribe 依赖它。"""
    http, _ = client
    await http.post(
        "/api/v1/market/stream/subscriptions",
        json={"codes": "600000,000001"},
    )
    with_codes = await http.delete(
        "/api/v1/market/stream/subscriptions", params={"codes": "600000"}
    )
    assert with_codes.status_code == 200, with_codes.text
    body = with_codes.json()
    assert body["data"]["gap"] is None
    assert body["data"]["fact"]["removed"] == ["600000"]
    assert body["data"]["fact"]["not_found"] == []
    assert body["data"]["fact"]["remaining"] == 1

    without_codes = await http.delete("/api/v1/market/stream/subscriptions")
    assert without_codes.status_code == 200, without_codes.text
    fact = without_codes.json()["data"]["fact"]
    assert fact["removed"] == ["000001"]
    assert fact["remaining"] == 0
    assert fact["count"] == 0
