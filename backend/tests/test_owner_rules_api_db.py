"""owner 规则写入端点（真库 + 真 app）：确认、改、撤销与来源/归属隔离。

钉住：
1. owner 可为自己名下的 agent 新增 `no_buy_if_limit_up_within`（source=owner），
   第一次保存即生效；同一 agent 同类型唯一；
2. `account_ids` 必须是该 agent 当前有效绑定的账户，未绑定账户 422 `rule.bad_account_scope`；
3. owner 只能改/撤 source=owner 的规则；agent 自设规则返回 403 `rule.source_readonly`；
4. 不是自己的 agent 一律 404（不泄露存在性）；写入落审计 `rule_add` / `rule_update` / `rule_remove`。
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

pytestmark = pytest.mark.asyncio(loop_scope="session")


class Fixture(NamedTuple):
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    account_id: uuid.UUID
    other_user_id: uuid.UUID
    other_principal_id: uuid.UUID
    user_headers: dict[str, str]
    other_headers: dict[str, str]


async def _token(principal_id: uuid.UUID, user_id: uuid.UUID, name: str) -> dict[str, str]:
    token, _exp = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": name},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create() -> Fixture:
    tag = f"ownerrule-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('user', :t) RETURNING id"),
                {"t": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account (principal_id, username, password_hash, display_name, status) "
                    "VALUES (:p, :u, 'x', :t, 'active') RETURNING id"
                ),
                {"p": owner_principal_id, "u": tag, "t": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('agent', :t) RETURNING id"),
                {"t": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:p, :n, '稳健打板手', :ns, :o, 'active') RETURNING id"
                ),
                {"p": agent_principal_id, "n": tag, "ns": f"agent.{tag}", "o": owner_user_id},
            )
        ).scalar_one()
        await session.execute(text("INSERT INTO wake_policy (agent_id) VALUES (:a)"), {"a": agent_id})
        account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account (principal_id, name, cash, withdrawable_cash) "
                    "VALUES (:p, :n, 100000, 100000) RETURNING id"
                ),
                {"p": owner_principal_id, "n": f"模拟-{tag}"},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO agent_account_binding (agent_id, account_id, owner_user_id, is_default) "
                "VALUES (:a, :acct, :o, true)"
            ),
            {"a": agent_id, "acct": account_id, "o": owner_user_id},
        )
        # 另一个无关用户（用于 404 归属隔离）
        other_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('user', :t) RETURNING id"),
                {"t": f"{tag}-other"},
            )
        ).scalar_one()
        other_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account (principal_id, username, password_hash, display_name, status) "
                    "VALUES (:p, :u, 'x', :t, 'active') RETURNING id"
                ),
                {"p": other_principal_id, "u": f"{tag}-other", "t": f"{tag}-other"},
            )
        ).scalar_one()
        await session.commit()
    fixture = Fixture(
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        account_id=account_id,
        other_user_id=other_user_id,
        other_principal_id=other_principal_id,
        user_headers={},
        other_headers={},
    )
    headers = await _token(owner_principal_id, owner_user_id, tag)
    other_headers = await _token(other_principal_id, other_user_id, f"{tag}-other")
    return fixture._replace(user_headers=headers, other_headers=other_headers)


async def _drop(f: Fixture) -> None:
    async with session_scope() as session:
        rule_ids = (
            await session.execute(
                text("SELECT id::text FROM trade_rule WHERE agent_id = :a"), {"a": f.agent_id}
            )
        ).scalars().all()
        if rule_ids:
            await session.execute(
                text("DELETE FROM audit_log WHERE subject_type = 'trade_rule' AND subject_id = ANY(:ids)"),
                {"ids": list(rule_ids)},
            )
        for sql, params in [
            ("DELETE FROM trade_rule WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM agent_account_binding WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM capital_account WHERE id = :c", {"c": f.account_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM agent WHERE id = :a", {"a": f.agent_id}),
            (
                "DELETE FROM user_account WHERE id IN (:u1, :u2)",
                {"u1": f.owner_user_id, "u2": f.other_user_id},
            ),
            (
                "DELETE FROM principal WHERE id IN (:p1, :p2, :p3)",
                {
                    "p1": f.agent_principal_id,
                    "p2": f.owner_principal_id,
                    "p3": f.other_principal_id,
                },
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    created = await _create()
    try:
        yield created
    finally:
        await _drop(created)


async def test_owner_rule_add_update_disable_and_remove(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    body = {
        "rule_type": "no_buy_if_limit_up_within",
        "params": {"days": 60, "min_times": 1, "account_ids": [str(fixture.account_id)]},
        "note": "近60个已结束交易日收盘涨停过不买",
    }
    created = await api_client.post(base, json=body, headers=fixture.user_headers)
    assert created.status_code == 200, created.text
    rule = created.json()["data"]
    assert rule["rule_type"] == "no_buy_if_limit_up_within"
    assert rule["source"] == "owner"
    assert rule["enabled"] is True
    assert rule["params"] == {"days": 60, "min_times": 1, "account_ids": [str(fixture.account_id)]}
    assert rule["note"] == body["note"]

    # 角色目录里现在应该带上了新规则类型
    listing = await api_client.get(base, headers=fixture.user_headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()["data"]
    assert data["count"] == 1
    assert {item["rule_type"] for item in data["supported_types"]} >= {
        "no_buy_if_limit_up_within"
    }

    # 重复新增同类型 → 409 rule.duplicate
    dup = await api_client.post(base, json=body, headers=fixture.user_headers)
    assert dup.status_code == 409
    assert "rule.duplicate" in dup.text

    # 停用 → 仍保留但 enabled=false
    patched = await api_client.patch(
        f"{base}/{rule['id']}", json={"enabled": False}, headers=fixture.user_headers
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["enabled"] is False

    # 撤销 → 列表为空
    removed = await api_client.delete(f"{base}/{rule['id']}", headers=fixture.user_headers)
    assert removed.status_code == 200, removed.text
    after = await api_client.get(base, headers=fixture.user_headers)
    assert after.json()["data"]["count"] == 0

    # 审计三类动作都有
    async with session_scope() as session:
        actions = (
            await session.execute(
                text(
                    "SELECT action FROM audit_log WHERE subject_type = 'trade_rule' "
                    "AND subject_id = :sid ORDER BY id"
                ),
                {"sid": str(rule["id"])},
            )
        ).scalars().all()
    assert actions == ["rule_add", "rule_update", "rule_remove"]


async def test_owner_rule_rejects_unbound_account(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    response = await api_client.post(
        base,
        json={
            "rule_type": "no_buy_if_limit_up_within",
            "params": {"account_ids": [str(uuid.uuid4())]},
        },
        headers=fixture.user_headers,
    )
    assert response.status_code == 422
    assert "rule.bad_account_scope" in response.text


async def test_owner_cannot_touch_agent_owned_rule(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    async with session_scope() as session:
        rule_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO trade_rule (agent_id, rule_type, params, enabled, source, note) "
                        "VALUES (:a, 'stop_loss', '{\"pct\": 8}'::jsonb, true, 'agent', '复盘自设') RETURNING id"
                    ),
                    {"a": fixture.agent_id},
                )
            ).scalar_one()
        )
        await session.commit()
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    patched = await api_client.patch(
        f"{base}/{rule_id}", json={"enabled": False}, headers=fixture.user_headers
    )
    assert patched.status_code == 403
    assert "rule.source_readonly" in patched.text
    removed = await api_client.delete(f"{base}/{rule_id}", headers=fixture.user_headers)
    assert removed.status_code == 403
    assert "rule.source_readonly" in removed.text


async def test_other_user_gets_404_and_cannot_write(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    response = await api_client.post(
        base,
        json={"rule_type": "no_buy_if_limit_up_within", "params": {}},
        headers=fixture.other_headers,
    )
    assert response.status_code == 404
