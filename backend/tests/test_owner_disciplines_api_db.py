"""纪律/习惯 owner 与 agent 端点（真库 + 真 app）：确认、修改、撤销、隔离与审计。"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.api.admin_agent_routes import admin_agent_disciplines
from app.core.config import settings
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import NotFound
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
    agent_headers: dict[str, str]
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
    tag = f"owndisc-{uuid.uuid4().hex[:10]}"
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
    user_headers = await _token(owner_principal_id, owner_user_id, tag)
    agent_headers = {**user_headers, "X-Arena-Agent": str(agent_id)}
    other_headers = await _token(other_principal_id, other_user_id, f"{tag}-other")
    return Fixture(
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        other_user_id=other_user_id,
        other_principal_id=other_principal_id,
        account_id=account_id,
        user_headers=user_headers,
        agent_headers=agent_headers,
        other_headers=other_headers,
    )


async def _drop(f: Fixture) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM agent_memory_file WHERE agent_id = :a"), {"a": f.agent_id}
        )
        await session.execute(
            text("DELETE FROM audit_log WHERE detail->>'agent_id' = :a"),
            {"a": str(f.agent_id)},
        )
        await session.execute(
            text(
                "DELETE FROM audit_log WHERE subject_type = 'trade_rule' AND subject_id IN "
                "(SELECT id::text FROM trade_rule WHERE agent_id = :a)"
            ),
            {"a": f.agent_id},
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


async def test_owner_discipline_lifecycle_and_audit(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/disciplines"
    created = await api_client.post(
        base,
        json={
            "id": "d-no-chase",
            "kind": "core_reminder",
            "title": "不追高开秒板",
            "scenes": ["buy", "screen"],
            "reason": "反复高开回落",
            "counterexample": "放量换手充分时例外",
            "evidence": ["复盘 2026-11-20"],
        },
        headers=fixture.user_headers,
    )
    assert created.status_code == 200, created.text
    item = created.json()["data"]
    assert item["source"] == "owner" and item["kind"] == "core_reminder"
    assert item["status"] == "active" and item["version"] == 1

    listed = await api_client.get(base, headers=fixture.user_headers)
    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert data["count"] == 1 and data["active_count"] == 1
    assert data["items"][0]["id"] == "d-no-chase"

    feedback = await api_client.post(
        f"{base}/d-no-chase/feedback",
        json={
            "outcome": "evidence",
            "summary": "买入前检查通过",
            "run_id": "run-530",
            "evidence_refs": ["memory/2026-12-17-review.md"],
        },
        headers=fixture.user_headers,
    )
    assert feedback.status_code == 200, feedback.text
    feedback_item = feedback.json()["data"]
    assert feedback_item["effective_after"] is True
    assert "run-530" in feedback_item["evidence_refs"]
    assert "memory/2026-12-17-review.md" in feedback_item["evidence_refs"]

    patched = await api_client.patch(
        f"{base}/d-no-chase",
        json={"title": "不追高开秒板（修订）", "scenes": ["buy"]},
        headers=fixture.user_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["title"] == "不追高开秒板（修订）"
    assert patched.json()["data"]["version"] == 3

    removed = await api_client.delete(f"{base}/d-no-chase", headers=fixture.user_headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["data"]["status"] == "withdrawn"
    after = await api_client.get(base, headers=fixture.user_headers)
    assert after.json()["data"]["active_count"] == 0

    async with session_scope() as session:
        actions = (
            await session.execute(
                text(
                    "SELECT action FROM audit_log WHERE subject_type = 'agent_discipline' "
                    "AND subject_id = 'd-no-chase' ORDER BY id"
                )
            )
        ).scalars().all()
    assert actions == [
        "discipline.update",
        "discipline.feedback",
        "discipline.update",
        "discipline.withdraw",
    ]


async def test_owner_constraint_validates_rule_reference(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    rules_base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    rule = (
        await api_client.post(
            rules_base,
            json={
                "rule_type": "require_limit_up_within",
                "params": {"days": 60, "account_ids": [str(fixture.account_id)]},
            },
            headers=fixture.user_headers,
        )
    ).json()["data"]
    base = f"/api/v1/my/agents/{fixture.agent_id}/disciplines"
    bad = await api_client.post(
        base,
        json={
            "id": "d-bad-rule",
            "kind": "active_constraint",
            "title": "x",
            "scenes": ["buy"],
            "rule_id": "999999",
        },
        headers=fixture.user_headers,
    )
    assert bad.status_code == 422
    assert "discipline.bad_rule_ref" in bad.text

    ok = await api_client.post(
        base,
        json={
            "id": "d-rule",
            "kind": "active_constraint",
            "title": "近60个已结束交易日收盘涨停为买入必要条件",
            "scenes": ["buy"],
            "rule_id": str(rule["id"]),
        },
        headers=fixture.user_headers,
    )
    assert ok.status_code == 200, ok.text
    listed = await api_client.get(base, headers=fixture.user_headers)
    items = {it["id"]: it for it in listed.json()["data"]["items"]}
    assert items["d-rule"]["rule"]["id"] == rule["id"]
    assert items["d-rule"]["rule"]["rule_type"] == "require_limit_up_within"
    assert items["d-rule"]["rule_missing"] is False


async def test_agent_propose_scene_confirm_and_owner_only_guard(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    agent_base = f"/api/v1/agents/{fixture.agent_id}"
    proposed = await api_client.post(
        f"{agent_base}/memory/disciplines/proposals",
        json={
            "id": "d-habit",
            "kind": "check_habit",
            "title": "检查近60日是否收盘涨停过",
            "scenes": ["screen", "buy"],
            "reason": "复盘追高亏损",
            "counterexample": "一次亏损不构成禁令",
            "evidence": ["2026-11-20 600000"],
            "check": "limit_up_seal_within",
            "check_params": {"days": 60, "min_times": 1},
        },
        headers=fixture.agent_headers,
    )
    assert proposed.status_code == 200, proposed.text
    proposed_fact = proposed.json()["data"]["fact"]
    assert proposed_fact["source"] == "review"
    assert proposed_fact["confirmed_by"] is None

    # 复盘建议在场景口径可见但未确认；agent 提议不能带 rule_id 升级成约束
    cannot = await api_client.post(
        f"{agent_base}/memory/disciplines/proposals",
        json={
            "id": "d-force",
            "kind": "active_constraint",
            "title": "强禁令",
            "scenes": ["buy"],
            "reason": "一次亏损",
        },
        headers=fixture.agent_headers,
    )
    assert cannot.status_code == 422

    # agent 场景必取：真实 DB 无行情 → 检查 unknown 带 gap，但不阻断、不报错
    scene = await api_client.post(
        f"{agent_base}/memory/scene",
        json={"scene": "buy", "codes": ["600000"], "as_of": "2026-11-24"},
        headers=fixture.agent_headers,
    )
    assert scene.status_code == 200, scene.text
    fact = scene.json()["data"]["fact"]
    assert [it["id"] for it in fact["grouped"]["check_habits"]] == ["d-habit"]
    assert fact["checks"][0]["results"][0]["status"] == "unknown"

    # owner 能确认（source 仍为 review，但 confirmed_by 落 owner，之后 agent 不能撤/改）
    owner_base = f"/api/v1/my/agents/{fixture.agent_id}/disciplines"
    confirmed = await api_client.patch(
        f"{owner_base}/d-habit",
        json={"status": "active"},
        headers=fixture.user_headers,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["confirmed_by"]
    agent_del = await api_client.delete(
        f"{agent_base}/memory/disciplines/d-habit", headers=fixture.agent_headers
    )
    assert agent_del.status_code == 403
    assert "discipline.owner_only" in agent_del.text

    # owner 自己触发的账户选股准备以 owner user id 记 actor，但仍应归属本 Agent。
    async with session_scope() as session:
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(fixture.owner_user_id),
                action="memory.scene_prepare",
                subject_type="agent_scene",
                subject_id="screen",
                result="success",
                detail={
                    "agent_id": str(fixture.agent_id),
                    "scene": "screen",
                    "automatic": False,
                    "trigger": "manual",
                    "item_ids": ["d-habit"],
                },
            ),
        )
        await session.commit()

    # owner GET 合并最近复核结果（来自 memory.scene_prepare 审计）
    listed = await api_client.get(owner_base, headers=fixture.user_headers)
    item = {it["id"]: it for it in listed.json()["data"]["items"]}["d-habit"]
    assert item["recent_checks"], "应合并场景复核审计作为最近复核结果"
    assert item["recent_checks"][0]["scene"] == "buy"
    assert item["recent_checks"][0]["status"] == "unknown"
    # 「实际是否自动注入」按审计 item_ids 单独给出，手动查询不能冒充自动准备。
    assert item["recent_preparations"][0]["scene"] == "screen"
    assert item["recent_preparations"][0]["automatic"] is False
    assert item["recent_preparations"][0]["trigger"] == "manual"

    async with session_scope() as session:
        scene_actions = (
            await session.execute(
                text(
                    "SELECT action FROM audit_log WHERE subject_type = 'agent_scene' "
                    "AND subject_id = 'buy' AND detail->>'agent_id' = :a"
                ),
                {"a": str(fixture.agent_id)},
            )
        ).scalars().all()
    assert scene_actions == ["memory.scene_prepare"]


async def test_other_user_gets_404(api_client: AsyncClient, fixture: Fixture) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/disciplines"
    assert (await api_client.get(base, headers=fixture.other_headers)).status_code == 404
    post = await api_client.post(
        base,
        json={"kind": "core_reminder", "title": "x", "scenes": ["buy"]},
        headers=fixture.other_headers,
    )
    assert post.status_code == 404
    agent_base = f"/api/v1/agents/{fixture.agent_id}/memory/disciplines"
    assert (
        await api_client.get(agent_base, headers=fixture.other_headers)
    ).status_code == 404


def _admin() -> AdminPrincipal:
    return AdminPrincipal(
        user=AdminUser(
            id="admin-1",
            username="root",
            display_name="root",
            role="super_admin",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
        ),
        role=AdminRole(name="super_admin", description=None, permissions=("*",)),
        session_id="s-1",
        permissions=("*",),
    )


async def test_admin_disciplines_diagnosis_is_read_only(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/disciplines"
    rule = (
        await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/rules",
            json={
                "rule_type": "require_limit_up_within",
                "params": {"days": 60, "account_ids": [str(fixture.account_id)]},
            },
            headers=fixture.user_headers,
        )
    ).json()["data"]
    created = await api_client.post(
        base,
        json={
            "id": "d-admin-view",
            "kind": "active_constraint",
            "title": "近60个已结束交易日收盘涨停为买入必要条件",
            "scenes": ["buy"],
            "rule_id": str(rule["id"]),
        },
        headers=fixture.user_headers,
    )
    assert created.status_code == 200, created.text

    envelope = await admin_agent_disciplines(_admin(), fixture.agent_id)
    data = envelope["data"]
    assert data["agent_id"] == str(fixture.agent_id)
    item = {it["id"]: it for it in data["items"]}["d-admin-view"]
    assert item["kind"] == "active_constraint"
    assert item["rule"]["rule_type"] == "require_limit_up_within"
    assert item["rule_missing"] is False
    assert "content" not in item and "messages" not in item

    with pytest.raises(NotFound):
        await admin_agent_disciplines(_admin(), uuid.uuid4())
