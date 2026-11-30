"""item 380：用户自助归档 / 删除账户（真库 + 真 app）。

为什么必须真库：这条链路的口径落在「账户行 / 本金池 / capital_transfer / oms_ledger /
绑定行」五者的**一致性**上——归档退钱但流水没落、删除留下悬空绑定、比赛账户被抽走本金，
假 repository 都测不出来。`conftest.api_client` 无库时自动 skip。

覆盖（任务 §4 的五条 + 归属隔离）：
1. 归档 → 可用现金全额回本金池、账户余额 0、绑定全撤、不能再入金/下单；
2. 有持仓或未成交委托 → 409 `account.has_open_exposure`，账户与池子都不动；
3. 删除空归档账户成功；有流水 → 409 `account.has_records`；
4. 比赛账户 → 409 `account.contest_locked`（归档与删除两条路径）；
5. 别人的账户 → 404（不暴露存在性）。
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


class Fixture(NamedTuple):
    principal_id: uuid.UUID
    user_id: uuid.UUID
    other_principal_id: uuid.UUID
    other_user_id: uuid.UUID
    headers: dict[str, str]
    other_headers: dict[str, str]


async def _make_user(session) -> tuple[int, int]:
    tag = f"item380-{uuid.uuid4().hex[:10]}"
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


async def _make_agent(
    session, owner_user_id: uuid.UUID, account_id: uuid.UUID
) -> int:
    tag = f"item380a-{uuid.uuid4().hex[:10]}"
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
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
    )
    await session.execute(
        text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
    )
    await session.execute(
        text(
            "INSERT INTO agent_account_binding (agent_id, account_id, owner_user_id) "
            "VALUES (:aid, :acc, :owner)"
        ),
        {"aid": agent_id, "acc": account_id, "owner": owner_user_id},
    )
    return agent_id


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
        other_user_id=other_user_id,
        headers=_headers(principal_id, user_id, "owner"),
        other_headers=_headers(other_principal_id, other_user_id, "other"),
    )
    async with session_scope() as session:
        for pid in (principal_id, other_principal_id):
            for sql in (
                (
                    "DELETE FROM oms_trade WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                (
                    "DELETE FROM oms_order WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                (
                    "DELETE FROM oms_ledger WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                (
                    "DELETE FROM oms_position WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                (
                    "DELETE FROM agent_account_binding WHERE account_id IN "
                    "(SELECT id FROM capital_account WHERE principal_id = :pid)"
                ),
                "DELETE FROM capital_transfer WHERE principal_id = :pid",
                "DELETE FROM user_capital WHERE principal_id = :pid",
                "DELETE FROM capital_account WHERE principal_id = :pid",
            ):
                await session.execute(text(sql), {"pid": pid})
            await session.execute(
                text(
                    "DELETE FROM wake_policy WHERE agent_id IN "
                    "(SELECT a.id FROM agent a JOIN principal p ON p.id = a.principal_id "
                    "WHERE p.kind = 'agent' AND a.owner_user_id IN (:a, :b))"
                ),
                {"a": user_id, "b": other_user_id},
            )
            await session.execute(
                text(
                    "DELETE FROM agent WHERE owner_user_id IN (:a, :b)"
                ),
                {"a": user_id, "b": other_user_id},
            )
            await session.execute(
                text(
                    "DELETE FROM principal WHERE kind = 'agent' AND display_name LIKE 'item380a-%'"
                )
            )
        await session.execute(
            text("DELETE FROM user_account WHERE id IN (:a, :b)"),
            {"a": user_id, "b": other_user_id},
        )
        await session.execute(
            text("DELETE FROM principal WHERE id IN (:a, :b)"),
            {"a": principal_id, "b": other_principal_id},
        )
        await session.commit()


async def _open_account(
    client: AsyncClient, headers: dict[str, str], *, amount: float = 100000
) -> dict:
    response = await client.post(
        "/api/v1/my/accounts",
        json={"name": f"归档测试-{uuid.uuid4().hex[:6]}", "amount": amount},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _pool(client: AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.get("/api/v1/my/capital", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _detail(client: AsyncClient, headers: dict[str, str], account_id: str) -> dict:
    response = await client.get(f"/api/v1/my/accounts/{account_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _insert_account(
    session,
    principal_id: uuid.UUID,
    *,
    cash: float = 0,
    archived: bool = False,
    contest_id: int | None = None,
    source: str = "personal",
) -> str:
    account_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO capital_account "
                    "(principal_id, name, initial_capital, cash, frozen_cash, "
                    " withdrawable_cash, source, contest_id, archived_at) "
                    "VALUES (:pid, :name, :cash, :cash, 0, :cash, :source, "
                    "        CAST(:cid AS integer), "
                    "        CASE WHEN CAST(:archived AS boolean) THEN now() ELSE NULL END) "
                    "RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": f"空账户-{uuid.uuid4().hex[:6]}",
                    "cash": cash,
                    "source": source,
                    "cid": contest_id,
                    "archived": archived,
                },
            )
        ).scalar_one()
    )
    return account_id


async def test_archive_returns_capital_unbinds_and_blocks_more_capital(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    account = await _open_account(api_client, fixture.headers)
    account_id = account["account_id"]
    pool_before = await _pool(api_client, fixture.headers)
    assert float(pool_before["available_capital"]) == pytest.approx(900000)

    async with session_scope() as session:
        agent_id = await _make_agent(session, fixture.user_id, uuid.UUID(account_id))
        await session.commit()

    response = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["account_id"] == account_id
    assert data["archived"] is True
    assert data["archived_at"] is not None
    assert data["cash"] == 0 or float(data["cash"]) == pytest.approx(0)
    assert float(data["capital_returned"]) == pytest.approx(100000)

    pool = await _pool(api_client, fixture.headers)
    assert float(pool["available_capital"]) == pytest.approx(1000000)
    assert float(pool["total_capital"]) == pytest.approx(1000000)

    async with session_scope() as session:
        active_bindings = (
            await session.execute(
                text(
                    "SELECT count(*) FROM agent_account_binding "
                    "WHERE account_id = :acc AND revoked_at IS NULL"
                ),
                {"acc": uuid.UUID(account_id)},
            )
        ).scalar_one()
        transfers = (
            await session.execute(
                text(
                    "SELECT kind, amount FROM capital_transfer "
                    "WHERE account_id = :acc ORDER BY id DESC LIMIT 1"
                ),
                {"acc": uuid.UUID(account_id)},
            )
        ).one()
        audit = (
            await session.execute(
                text(
                    "SELECT actor_type, action, subject_id FROM audit_log "
                    "WHERE action = 'account.archive' AND subject_id = :sid "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"sid": str(account_id)},
            )
        ).one_or_none()
        ledger_out = (
            await session.execute(
                text(
                    "SELECT count(*) FROM oms_ledger "
                    "WHERE account_id = :acc AND type = 'capital_out'"
                ),
                {"acc": uuid.UUID(account_id)},
            )
        ).scalar_one()
    assert active_bindings == 0, "归档必须撤掉 agent 绑定（退出下单解析）"
    assert transfers[0] == "refund"
    assert float(transfers[1]) == pytest.approx(100000)
    assert ledger_out == 1, "回流必须落一条 capital_out 流水"
    assert audit is not None and audit[0] == "owner" and audit[1] == "account.archive"

    # 归档后不能再入金/下单：allocate 直接 409
    again = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/allocate",
        json={"amount": 1000},
        headers=fixture.headers,
    )
    assert again.status_code == 409, again.text
    assert again.json()["data"]["code"] == "account.archived"

    # 重复归档幂等：不再退钱
    repeat = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert repeat.status_code == 200, repeat.text
    assert float(repeat.json()["data"]["capital_returned"]) == pytest.approx(0)
    assert float((await _pool(api_client, fixture.headers))["available_capital"]) == (
        pytest.approx(1000000)
    )
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM agent_account_binding WHERE agent_id = :aid"),
            {"aid": agent_id},
        )
        await session.execute(
            text("DELETE FROM wake_policy WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id})
        await session.commit()


async def test_archive_rejects_open_exposure(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    account = await _open_account(api_client, fixture.headers)
    account_id = account["account_id"]
    pool_before = await _pool(api_client, fixture.headers)

    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, cost_price, last_price) "
                "VALUES (:acc, '600000', 100, 0, 0, 10.5, 10.5)"
            ),
            {"acc": uuid.UUID(account_id)},
        )
        await session.commit()

    response = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    error = response.json()["data"]
    assert error["code"] == "account.has_open_exposure"
    assert error["detail"] == {"positions": 1, "open_orders": 0}

    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM oms_position WHERE account_id = :acc"),
            {"acc": uuid.UUID(account_id)},
        )
        await session.execute(
            text(
                "INSERT INTO oms_order "
                "(account_id, code, side, price, qty, status) "
                "VALUES (:acc, '600000', 'buy', 10.5, 100, 'submitted')"
            ),
            {"acc": uuid.UUID(account_id)},
        )
        await session.commit()

    response = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    assert response.json()["data"]["code"] == "account.has_open_exposure"
    assert response.json()["data"]["detail"] == {"positions": 0, "open_orders": 1}

    # 被拒的归档不能落任何副作用
    detail = await _detail(api_client, fixture.headers, account_id)
    assert detail["archived"] is False
    pool_after = await _pool(api_client, fixture.headers)
    assert float(pool_after["available_capital"]) == pytest.approx(
        float(pool_before["available_capital"])
    )


async def test_delete_requires_archive_then_rejects_records(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    account = await _open_account(api_client, fixture.headers)
    account_id = account["account_id"]

    response = await api_client.delete(
        f"/api/v1/my/accounts/{account_id}", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    assert response.json()["data"]["code"] == "account.not_archived"

    archived = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert archived.status_code == 200, archived.text

    response = await api_client.delete(
        f"/api/v1/my/accounts/{account_id}", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    error = response.json()["data"]
    assert error["code"] == "account.has_records"
    assert error["detail"]["total"] >= 1

    async with session_scope() as session:
        still_there = (
            await session.execute(
                text("SELECT archived_at FROM capital_account WHERE id = :acc"),
                {"acc": uuid.UUID(account_id)},
            )
        ).scalar_one_or_none()
    assert still_there is not None, "有流水的账户必须保留（审计与对账依据）"


async def test_delete_empty_archived_account(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    async with session_scope() as session:
        account_id = await _insert_account(
            session, fixture.principal_id, cash=0, archived=True
        )
        await session.commit()

    response = await api_client.delete(
        f"/api/v1/my/accounts/{account_id}", headers=fixture.headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"account_id": str(account_id), "deleted": True}

    async with session_scope() as session:
        remaining = (
            await session.execute(
                text("SELECT count(*) FROM capital_account WHERE id = :acc"),
                {"acc": account_id},
            )
        ).scalar_one()
        audit = (
            await session.execute(
                text(
                    "SELECT action, actor_type FROM audit_log "
                    "WHERE action = 'account.delete' AND subject_id = :sid "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"sid": str(account_id)},
            )
        ).one_or_none()
    assert remaining == 0
    assert audit is not None and audit[0] == "account.delete"


async def test_contest_account_rejected_on_both_paths(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    async with session_scope() as session:
        account_id = await _insert_account(
            session,
            fixture.principal_id,
            cash=50000,
            contest_id=987654321,
            source="contest",
        )
        await session.commit()

    response = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    error = response.json()["data"]
    assert error["code"] == "account.contest_locked"
    assert error["detail"]["contest_id"] == "987654321"

    response = await api_client.delete(
        f"/api/v1/my/accounts/{account_id}", headers=fixture.headers
    )
    assert response.status_code == 409, response.text
    assert response.json()["data"]["code"] == "account.contest_locked"

    async with session_scope() as session:
        untouched = (
            await session.execute(
                text(
                    "SELECT cash, archived_at FROM capital_account WHERE id = :acc"
                ),
                {"acc": account_id},
            )
        ).one()
    assert float(untouched[0]) == pytest.approx(50000)
    assert untouched[1] is None


async def test_other_users_account_is_404(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    account = await _open_account(api_client, fixture.headers)
    account_id = account["account_id"]

    response = await api_client.post(
        f"/api/v1/my/accounts/{account_id}/archive", headers=fixture.other_headers
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "account.not_found"

    response = await api_client.delete(
        f"/api/v1/my/accounts/{account_id}", headers=fixture.other_headers
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "account.not_found"
