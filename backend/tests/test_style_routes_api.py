"""风格评估 API（真库 + 真 app）：只读报告、管理端汇总与计算触发、归属隔离。

钉住：
1. owner 可读自己名下 agent 的 style-report（无快照时 incubating 骨架），他人 404；
2. 管理端可读任意 agent 报告、读 overview 汇总；
3. 管理端 POST run 触发计算后，owner 报告变为 apprentice + 低置信导师不给数值；
4. 响应不含任何交易建议字段；未认证管理端 401。
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.identity.application.admin_auth import hash_session_token
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token

pytestmark = pytest.mark.asyncio(loop_scope="session")


class Fixture(NamedTuple):
    tag: str
    agent_id: uuid.UUID
    other_agent_id: uuid.UUID
    headers: dict[str, str]
    other_headers: dict[str, str]
    admin_user_id: uuid.UUID
    admin_session_id: uuid.UUID
    admin_headers: dict[str, str]
    role_name: str
    mentor_alias: str


async def _token(principal_id: uuid.UUID, user_id: uuid.UUID, name: str) -> dict[str, str]:
    token, _exp = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": name},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create() -> Fixture:
    tag = f"style-p3-{uuid.uuid4().hex[:10]}"
    role_name = f"学徒角色-{tag}"
    mentor_alias = f"导师-{tag}"
    async with session_scope() as session:
        try:
            await session.execute(text("SELECT 1 FROM agent_style_snapshot LIMIT 1"))
        except Exception as exc:  # noqa: BLE001
            await session.rollback()
            pytest.skip(f"测试库尚未迁移风格评估表：{exc}")

        await session.execute(
            text(
                "INSERT INTO role (name, mandate, source, style, evaluation_contract, mentor_benchmark) "
                "VALUES (:n, CAST('{}' AS jsonb), 'user', '短线', CAST(:ec AS jsonb), CAST(:mb AS jsonb))"
            ),
            {
                "n": role_name,
                "ec": '{"mode": "apprentice", "min_sample": 5, "style_similarity_enabled": true}',
                "mb": f'{{"mentor_alias": "{mentor_alias}"}}',
            },
        )
        await session.execute(
            text(
                "INSERT INTO mentor_benchmark_profile "
                "(seat_code, seat_name, mentor_alias, style_tags, feature_distribution, source, "
                " confidence, coverage_start, coverage_end, version, notes, is_active) "
                "VALUES (:code, :name, :alias, '[\"打板\"]'::jsonb, CAST(:fd AS jsonb), '龙虎榜示例', "
                "        0.30, :start, :end, 1, '示例映射，待数据团队校准', true)"
            ),
            {
                "code": f"TEST-{tag}",
                "name": f"示例席位-{tag}",
                "alias": mentor_alias,
                "fd": '{"turnover": 0.2, "short_holding": 0.8}',
                "start": datetime(2026, 1, 1, tzinfo=UTC).date(),
                "end": datetime(2026, 12, 31, tzinfo=UTC).date(),
            },
        )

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
                    "VALUES (:p, :n, :r, :ns, :o, 'active') RETURNING id"
                ),
                {
                    "p": agent_principal_id,
                    "n": tag,
                    "r": role_name,
                    "ns": f"agent.{tag}",
                    "o": owner_user_id,
                },
            )
        ).scalar_one()
        other_agent_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('agent', :t) RETURNING id"),
                {"t": f"{tag}-other"},
            )
        ).scalar_one()
        other_agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:p, :n, :r, :ns, :o, 'active') RETURNING id"
                ),
                {
                    "p": other_agent_principal_id,
                    "n": f"{tag}-other",
                    "r": role_name,
                    "ns": f"agent.{tag}-other",
                    "o": other_user_id,
                },
            )
        ).scalar_one()

        # 管理端账号
        await session.execute(
            text(
                "INSERT INTO admin_role (name, permissions) "
                "VALUES ('super_admin', '[\"*\"]'::jsonb) ON CONFLICT (name) DO NOTHING"
            )
        )
        admin_user_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_user (username, password_hash, role, status) "
                    "VALUES (:u, 'x', 'super_admin', 'active') RETURNING id"
                ),
                {"u": tag},
            )
        ).scalar_one()
        admin_token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        admin_session_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_session "
                    "(admin_user_id, token_hash, expires_at, idle_expires_at) "
                    "VALUES (:uid, :hash, :exp, :idle) RETURNING id"
                ),
                {
                    "uid": admin_user_id,
                    "hash": hash_session_token(admin_token),
                    "exp": now + timedelta(hours=8),
                    "idle": now + timedelta(minutes=30),
                },
            )
        ).scalar_one()
        await session.commit()

    headers = await _token(owner_principal_id, owner_user_id, tag)
    other_headers = await _token(other_principal_id, other_user_id, f"{tag}-other")
    admin_headers = {
        "cookie": f"{settings.admin_cookie_name}={admin_token}",
        "x-admin-request": "1",
    }
    return Fixture(
        tag=tag,
        agent_id=agent_id,
        other_agent_id=other_agent_id,
        headers=headers,
        other_headers=other_headers,
        admin_user_id=admin_user_id,
        admin_session_id=admin_session_id,
        admin_headers=admin_headers,
        role_name=role_name,
        mentor_alias=mentor_alias,
    )


async def _drop(f: Fixture) -> None:
    async with session_scope() as session:
        agent_ids = [f.agent_id, f.other_agent_id]
        await session.execute(
            text("DELETE FROM agent_style_snapshot WHERE agent_id = ANY(:ids)"), {"ids": agent_ids}
        )
        for sql, params in [
            ("DELETE FROM agent_memory_file WHERE agent_id = ANY(:ids)", {"ids": agent_ids}),
            ("DELETE FROM agent_account_binding WHERE agent_id = ANY(:ids)", {"ids": agent_ids}),
            ("DELETE FROM agent WHERE id = ANY(:ids)", {"ids": agent_ids}),
            ("DELETE FROM role WHERE name = :n", {"n": f.role_name}),
            ("DELETE FROM mentor_benchmark_profile WHERE mentor_alias = :m", {"m": f.mentor_alias}),
            ("DELETE FROM admin_session WHERE id = :id", {"id": f.admin_session_id}),
            ("DELETE FROM admin_user WHERE id = :id", {"id": f.admin_user_id}),
        ]:
            await session.execute(text(sql), params)
        agent_principal_ids = (
            await session.execute(
                text("SELECT principal_id::text FROM agent WHERE id = ANY(:ids)"),
                {"ids": agent_ids},
            )
        ).scalars().all()
        user_ids = (
            await session.execute(
                text(
                    "SELECT user_account.id::text, user_account.principal_id::text FROM user_account "
                    "WHERE username IN (:u, :o)"
                ),
                {"u": f.tag, "o": f"{f.tag}-other"},
            )
        ).all()
        await session.execute(
            text("DELETE FROM user_account WHERE username IN (:u, :o)"),
            {"u": f.tag, "o": f"{f.tag}-other"},
        )
        for _uid, pid in user_ids:
            pid = uuid.UUID(pid)
            await session.execute(text("DELETE FROM principal WHERE id = :id"), {"id": pid})
        for pid in agent_principal_ids:
            await session.execute(text("DELETE FROM principal WHERE id = :id"), {"id": uuid.UUID(pid)})
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def fixture() -> AsyncIterator[Fixture]:
    fx = await _create()
    try:
        yield fx
    finally:
        await _drop(fx)


async def test_owner_and_admin_style_report_and_run(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    f = fixture

    # 1) owner 读自己的（尚无快照 → incubating 骨架）
    resp = await api_client.get(f"/api/v1/agents/{f.agent_id}/style-report", headers=f.headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["agent_id"] == str(f.agent_id)
    assert body["evaluation_status"] == "pending"
    assert body["mode"] == "apprentice"  # 来自 role.evaluation_contract
    assert body["sample_size"] == 0
    assert "suggestion" not in body and "advice" not in body

    # 他人 owner → 404，不泄露存在性
    denied = await api_client.get(
        f"/api/v1/agents/{f.agent_id}/style-report", headers=f.other_headers
    )
    assert denied.status_code == 404

    # 2) 未认证管理端 → 401/403
    unauth = await api_client.get(f"/api/v1/admin/agents/{f.agent_id}/style-report")
    assert unauth.status_code in {401, 403}

    # 3) 管理端读报告
    admin_read = await api_client.get(
        f"/api/v1/admin/agents/{f.agent_id}/style-report", headers=f.admin_headers
    )
    assert admin_read.status_code == 200, admin_read.text
    assert admin_read.json()["data"]["agent_id"] == str(f.agent_id)

    # 4) 管理端触发计算（指定 agent）
    run = await api_client.post(
        "/api/v1/admin/style-evaluation/run",
        headers=f.admin_headers,
        json={
            "trade_date": "2026-12-18",
            "agent_id": str(f.agent_id),
            "window_days": 5,
        },
    )
    assert run.status_code == 200, run.text
    run_data = run.json()["data"]
    assert run_data["computed"] == 1
    assert run_data["agents"][0]["agent_id"] == str(f.agent_id)

    # 5) owner 报告变为 evaluated + 低置信导师不给数值
    report = await api_client.get(
        f"/api/v1/agents/{f.agent_id}/style-report", headers=f.headers
    )
    assert report.status_code == 200, report.text
    data = report.json()["data"]
    assert data["evaluation_status"] == "insufficient_sample"  # 无交易 → 样本不足
    assert data["mode"] == "apprentice"
    assert data["mentor"]["alias"] == f.mentor_alias
    assert data["mentor"]["status"] in {"low_confidence", "insufficient_sample"}
    assert data["mentor"]["similarity"] is None

    # 6) 管理端 overview 包含该 agent 且给出分布
    overview = await api_client.get(
        "/api/v1/admin/style/evaluation-overview",
        headers=f.admin_headers,
        params={"trade_date": "2026-12-18"},
    )
    assert overview.status_code == 200, overview.text
    ov = overview.json()["data"]
    assert ov["total"] >= 1
    ids = {item["agent_id"] for item in ov["items"]}
    assert str(f.agent_id) in ids
    assert "mode" in ov["distributions"]
    assert "confidence" in ov["distributions"]

    # 7) 未知 query 参数被管理端拒绝
    bad = await api_client.get(
        f"/api/v1/admin/agents/{f.agent_id}/style-report?foo=bar", headers=f.admin_headers
    )
    assert bad.status_code in {400, 422}


async def test_admin_mentor_benchmark_upsert_and_list(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    f = fixture
    unauth = await api_client.get("/api/v1/admin/style/mentor-benchmarks")
    assert unauth.status_code in {401, 403}
    created = await api_client.post(
        "/api/v1/admin/style/mentor-benchmarks",
        headers=f.admin_headers,
        json={
            "seat_code": f"TEST-{f.tag}",
            "seat_name": f"示例席位-{f.tag}",
            "mentor_alias": f.mentor_alias,
            "style_tags": ["打板", "短线"],
            "feature_distribution": {"turnover": 0.25, "short_holding": 0.75},
            "source": "龙虎榜示例",
            "confidence": 0.72,
            "coverage_start": "2026-01-01",
            "coverage_end": "2026-12-31",
            "version": 1,
        },
    )
    assert created.status_code == 200, created.text
    bench = created.json()["data"]["benchmark"]
    assert bench["mentor_alias"] == f.mentor_alias
    assert bench["confidence"] == 0.72
    assert bench["feature_distribution"]["turnover"] == 0.25
    listed = await api_client.get(
        "/api/v1/admin/style/mentor-benchmarks",
        headers=f.admin_headers,
        params={"mentor_alias": f.mentor_alias},
    )
    assert listed.status_code == 200, listed.text
    items = listed.json()["data"]["items"]
    assert any(item["mentor_alias"] == f.mentor_alias for item in items)
