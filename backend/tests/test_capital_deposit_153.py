"""item 153：owner 自助「模拟入账」本金池（真库 + 真 app）。

为什么必须真库：这条链路的口径全在「账户余额 / 流水行 / 审计行 / 幂等键唯一索引」
四者的**一致性**上——池加了钱但流水没落、每日额度算错窗口、幂等键在并发下重复插入，
假 repository 全都测不出来。`conftest.api_client` 无库时自动 skip。

覆盖：
1. 正常加钱 → 池与流水一致、审计落一行；
2. 超单次 / 超每日上限 → 422 且余额、流水都不变；
3. 幂等键重复（头 + body request_id 两种）→ 只加一次、返回同一笔；
4. apikey 身份 → 403；别人的 principal → 403；
5. 加钱**不自动**进账户（仍须显式 allocate）；
6. item 281 起开关默认关 → 403 `capital.deposit_disabled`，池与流水不变。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


@pytest.fixture(autouse=True)
def _deposit_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """item 281 起模拟入账默认停用；本文件验证入账语义，逐例打开开关。"""
    monkeypatch.setattr(settings, "capital_deposit_enabled", True)


class Fixture(NamedTuple):
    principal_id: uuid.UUID
    user_id: uuid.UUID
    other_principal_id: uuid.UUID
    headers: dict[str, str]
    other_headers: dict[str, str]


async def _make_user(session) -> tuple[int, int]:
    tag = f"item153-{uuid.uuid4().hex[:10]}"
    principal_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
    )
    user_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
    )
    return principal_id, user_id


def _headers(principal_id: uuid.UUID, user_id: uuid.UUID, tag: str) -> dict[str, str]:
    token, _ = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    async with session_scope() as session:
        principal_id, user_id = await _make_user(session)
        other_principal_id, other_user_id = await _make_user(session)
        await session.commit()
    yield Fixture(
        principal_id=principal_id,
        user_id=user_id,
        other_principal_id=other_principal_id,
        headers=_headers(principal_id, user_id, "owner"),
        other_headers=_headers(other_principal_id, other_user_id, "other"),
    )
    async with session_scope() as session:
        for pid in (principal_id, other_principal_id):
            for sql in (
                (
                    "DELETE FROM oms_ledger WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                "DELETE FROM capital_transfer WHERE principal_id = :pid",
                "DELETE FROM user_capital WHERE principal_id = :pid",
                "DELETE FROM capital_account WHERE principal_id = :pid",
            ):
                await session.execute(text(sql), {"pid": pid})
        await session.execute(
            text("DELETE FROM user_account WHERE id IN (:a, :b)"),
            {"a": user_id, "b": other_user_id},
        )
        await session.execute(
            text("DELETE FROM principal WHERE id IN (:a, :b)"),
            {"a": principal_id, "b": other_principal_id},
        )
        await session.commit()


async def _pool(client: AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.get("/api/v1/my/capital", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _transfers(client: AsyncClient, headers: dict[str, str]) -> list[dict]:
    response = await client.get("/api/v1/my/capital/transfers", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


async def test_deposit_disabled_by_default_403(
    api_client: AsyncClient, fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """item 281：开关默认关，停用后 403 且池与流水都不变。"""
    monkeypatch.setattr(settings, "capital_deposit_enabled", False)
    response = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 1000},
        headers=fixture.headers,
    )
    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "capital.deposit_disabled"
    pool = await _pool(api_client, fixture.headers)
    assert pool["total_capital"] == pytest.approx(1_000_000)
    assert await _transfers(api_client, fixture.headers) == []


async def test_deposit_increases_pool_and_ledger(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    before = await _pool(api_client, fixture.headers)
    response = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 300000, "note": "开个新账户"},
        headers=fixture.headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["duplicate"] is False
    assert data["kind"] == "deposit"
    assert data["total_capital"] == pytest.approx(before["total_capital"] + 300000)
    assert data["available_capital"] == pytest.approx(
        before["available_capital"] + 300000
    )
    assert data["pool_balance_after"] == pytest.approx(data["available_capital"])
    assert data["limits"]["daily_used"] == pytest.approx(300000)

    pool = await _pool(api_client, fixture.headers)
    assert pool["total_capital"] == pytest.approx(data["total_capital"])
    assert pool["available_capital"] == pytest.approx(data["available_capital"])

    items = await _transfers(api_client, fixture.headers)
    deposit = next(item for item in items if item["transfer_id"] == data["transfer_id"])
    assert deposit["kind"] == "deposit"
    assert deposit["amount"] == pytest.approx(300000)
    assert deposit["note"] == "开个新账户"
    assert deposit["account_id"] is None
    assert deposit["pool_balance_after"] == pytest.approx(data["pool_balance_after"])

    async with session_scope() as session:
        audit = (
            await session.execute(
                text(
                    "SELECT actor_type, action, subject_id, detail FROM audit_log "
                    "WHERE action = 'my.capital.deposit' AND subject_id = :sid "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"sid": str(fixture.principal_id)},
            )
        ).one_or_none()
    assert audit is not None, "自助入账必须落审计"
    assert audit[0] == "owner"
    assert audit[1] == "my.capital.deposit"
    assert float(audit[3]["amount"]) == pytest.approx(300000)
    assert float(audit[3]["total_after"]) - float(
        audit[3]["total_before"]
    ) == pytest.approx(300000)


async def test_deposit_over_single_limit_422(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    before = await _pool(api_client, fixture.headers)
    response = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": settings.capital_deposit_max_per_request + 1},
        headers=fixture.headers,
    )
    assert response.status_code == 422, response.text
    error = response.json()["data"]
    assert error["code"] == "capital.deposit_over_request_limit"
    after = await _pool(api_client, fixture.headers)
    assert after["total_capital"] == pytest.approx(before["total_capital"])
    assert after["available_capital"] == pytest.approx(before["available_capital"])
    assert await _transfers(api_client, fixture.headers) == []


async def test_deposit_over_daily_limit_422(
    api_client: AsyncClient, fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 把每日额度压到 10w，避免为了测上限真加 500w
    monkeypatch.setattr(settings, "capital_deposit_daily_limit", 100000.0)
    first = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 60000},
        headers=fixture.headers,
    )
    assert first.status_code == 200, first.text
    before = await _pool(api_client, fixture.headers)
    response = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 60000},
        headers=fixture.headers,
    )
    assert response.status_code == 422, response.text
    error = response.json()["data"]
    assert error["code"] == "capital.deposit_over_daily_limit"
    after = await _pool(api_client, fixture.headers)
    assert after["total_capital"] == pytest.approx(before["total_capital"])
    assert after["available_capital"] == pytest.approx(before["available_capital"])
    assert len(await _transfers(api_client, fixture.headers)) == 1


async def test_idempotency_key_replays_once(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    before = await _pool(api_client, fixture.headers)
    headers = {**fixture.headers, "Idempotency-Key": "retry-153"}
    first = await api_client.post(
        "/api/v1/my/capital/deposit", json={"amount": 120000}, headers=headers
    )
    second = await api_client.post(
        "/api/v1/my/capital/deposit", json={"amount": 120000}, headers=headers
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_data, second_data = first.json()["data"], second.json()["data"]
    assert first_data["duplicate"] is False
    assert second_data["duplicate"] is True
    assert second_data["transfer_id"] == first_data["transfer_id"]

    pool = await _pool(api_client, fixture.headers)
    assert pool["total_capital"] == pytest.approx(before["total_capital"] + 120000)
    assert len(await _transfers(api_client, fixture.headers)) == 1

    # body request_id 等价（头优先，这里头不传）
    body_first = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 50000, "request_id": "body-153"},
        headers=fixture.headers,
    )
    body_second = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 50000, "request_id": "body-153"},
        headers=fixture.headers,
    )
    assert body_first.status_code == 200, body_first.text
    assert body_second.json()["data"]["duplicate"] is True
    assert body_second.json()["data"]["transfer_id"] == (
        body_first.json()["data"]["transfer_id"]
    )
    assert len(await _transfers(api_client, fixture.headers)) == 2


async def test_apikey_cannot_deposit(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item153-agent-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        agent_principal_id = (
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
                        "pid": agent_principal_id,
                        "name": tag,
                        "ns": f"agent.{tag}",
                        "owner": fixture.user_id,
                    },
                )
            ).scalar_one()
        )
        await session.commit()
        apikey, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name="item153"
        )
    try:
        response = await api_client.post(
            "/api/v1/my/capital/deposit",
            json={"amount": 1000},
            headers={"Authorization": f"Bearer {apikey}"},
        )
        assert response.status_code == 403, response.text
        # item 236 D1：apikey 有效但没用户通道权限 = auth.forbidden，不是 token_invalid
        assert response.json()["data"]["code"] == "auth.forbidden"
        pool = await _pool(api_client, fixture.headers)
        assert pool["total_capital"] == pytest.approx(1_000_000)
        assert await _transfers(api_client, fixture.headers) == []
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"),
                {"pid": agent_principal_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"),
                {"pid": agent_principal_id},
            )
            await session.commit()


async def test_other_principal_forbidden(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    response = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 1000, "principal_id": str(fixture.other_principal_id)},
        headers=fixture.headers,
    )
    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "capital.not_owner"
    assert await _transfers(api_client, fixture.headers) == []
    other_pool = await _pool(api_client, fixture.other_headers)
    assert other_pool["total_capital"] == pytest.approx(1_000_000)
    assert await _transfers(api_client, fixture.other_headers) == []

    unauthorized = await api_client.post(
        "/api/v1/my/capital/deposit", json={"amount": 1000}
    )
    assert unauthorized.status_code == 401, unauthorized.text


async def test_deposit_does_not_auto_allocate(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 500000},
        headers=fixture.headers,
    )
    account = await api_client.post(
        "/api/v1/my/accounts",
        json={"name": "自助入账验证", "amount": 200000},
        headers=fixture.headers,
    )
    assert account.status_code == 200, account.text
    account_id = account.json()["data"]["account_id"]
    account_cash = account.json()["data"]["cash"]

    deposited = await api_client.post(
        "/api/v1/my/capital/deposit",
        json={"amount": 100000},
        headers=fixture.headers,
    )
    assert deposited.status_code == 200, deposited.text
    pool = await _pool(api_client, fixture.headers)
    # 池：100w 默认 + 50w + 10w 入账 − 20w 分配
    assert pool["available_capital"] == pytest.approx(1400000)

    # 账户现金一分没动；要拿到钱必须显式 allocate
    accounts = await api_client.get("/api/v1/my/accounts", headers=fixture.headers)
    current = next(
        item
        for item in accounts.json()["data"]["items"]
        if item["account_id"] == account_id
    )
    assert current["cash"] == pytest.approx(account_cash)

    allocated = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/allocate",
        json={"amount": 100000},
        headers=fixture.headers,
    )
    assert allocated.status_code == 200, allocated.text
    assert allocated.json()["data"]["cash"] == pytest.approx(account_cash + 100000)
