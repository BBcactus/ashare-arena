"""item 635：策略试验预算真库 + 真 app 接口/权限/幂等/守卫自动停用。

覆盖：
1. REST 创建/查询/列表/更新/暂停/恢复/退役/评价（真库 SQL 仓储与事实端口）；
2. 权限：agent 仅自己归属账户与名下预算（越权 404 / 403），audit_log 留痕；
3. 幂等：同账户 idempotency_key 重放返回原预算、不重复落库；
4. 执行边界守卫（SqlTrialBudgetGuard）：单笔上限拒单、成交重算自动停用（exhausted）
   幂等（重复 settle 不重复停用/不追加事件）；卖出不受停用限制；期限到期自动 expired。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CN = timezone(timedelta(hours=8))


class AgentBox(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey: str
    tag: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.apikey}"}


class Env(NamedTuple):
    a: AgentBox
    b: AgentBox
    a_account: uuid.UUID
    b_account: uuid.UUID
    playbook_key: str


async def _create_agent() -> AgentBox:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item635-{uuid.uuid4().hex[:10]}"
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
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=f"item635-{tag}", ttl_days=1
        )
        await session.commit()
    return AgentBox(
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        apikey=plain,
        tag=tag,
    )


async def _seed_account(agent: AgentBox) -> uuid.UUID:
    from app.trading.infrastructure.models import AgentAccountBinding, CapitalAccount

    account_id = uuid.uuid4()
    async with session_scope() as session:
        session.add(
            CapitalAccount(
                id=account_id,
                principal_id=agent.owner_principal_id,
                name=f"item635-{agent.tag}",
                source="personal",
                cash=Decimal("100000.00"),
                frozen_cash=Decimal("0.00"),
                withdrawable_cash=Decimal("100000.00"),
                owner_agent_id=agent.agent_id,
            )
        )
        await session.flush()
        session.add(
            AgentAccountBinding(
                agent_id=agent.agent_id,
                account_id=account_id,
                owner_user_id=agent.owner_user_id,
                is_default=True,
                source="test",
                created_by="test",
            )
        )
        await session.commit()
    return account_id


async def _drop_agent(agent: AgentBox) -> None:
    async with session_scope() as session:
        for sql, params in [
            (
                ("DELETE FROM audit_log WHERE subject_type = 'trial_budget' AND "
                "subject_id IN (SELECT id::text FROM trial_budget WHERE agent_id = :aid)"),
                {"aid": agent.agent_id},
            ),
            (
                ("DELETE FROM trial_budget_event WHERE budget_id IN "
                "(SELECT id FROM trial_budget WHERE agent_id = :aid)"),
                {"aid": agent.agent_id},
            ),
            ("DELETE FROM trial_budget WHERE agent_id = :aid", {"aid": agent.agent_id}),
            ("DELETE FROM apikey WHERE principal_id = :pid", {"pid": agent.agent_principal_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :aid", {"aid": agent.agent_id}),
            ("DELETE FROM agent WHERE id = :aid", {"aid": agent.agent_id}),
            ("DELETE FROM user_account WHERE id = :uid", {"uid": agent.owner_user_id}),
            (
                "DELETE FROM principal WHERE id IN (:apid, :opid)",
                {"apid": agent.agent_principal_id, "opid": agent.owner_principal_id},
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


async def _drop_account(account_id: uuid.UUID) -> None:
    async with session_scope() as session:
        for sql, params in [
            ("DELETE FROM oms_trade WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM oms_position WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM oms_order WHERE account_id = :aid", {"aid": account_id}),
            (("DELETE FROM trial_budget_event WHERE budget_id IN "
             "(SELECT id FROM trial_budget WHERE account_id = :aid)"), {"aid": account_id}),
            ("DELETE FROM trial_budget WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM agent_account_binding WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM capital_account WHERE id = :aid", {"aid": account_id}),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


async def _drop_playbook(key: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM audit_log WHERE subject_type = 'playbook' AND subject_id = :key"),
            {"key": key},
        )
        await session.execute(
            text("DELETE FROM playbook_version WHERE playbook_key = :key"), {"key": key}
        )
        await session.execute(text("DELETE FROM playbook WHERE key = :key"), {"key": key})
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env(api_client: AsyncClient) -> AsyncIterator[Env]:
    a = await _create_agent()
    b = await _create_agent()
    a_account = await _seed_account(a)
    b_account = await _seed_account(b)
    key = f"tb_{a.tag.replace('-', '_')}"
    try:
        yield Env(a=a, b=b, a_account=a_account, b_account=b_account, playbook_key=key)
    finally:
        await _drop_account(a_account)
        await _drop_account(b_account)
        await _drop_playbook(key)
        await _drop_agent(a)
        await _drop_agent(b)


async def _create_playbook(api_client: AsyncClient, env: Env) -> None:
    resp = await api_client.post(
        "/api/v1/strategy/playbooks",
        headers=env.a.headers,
        json={
            "key": env.playbook_key,
            "name": "首板小仓试错",
            "template": {"mode": "daban", "sizing_pct": 20, "stop_loss_pct": -5},
        },
    )
    assert resp.status_code == 200, resp.text


async def test_trial_budget_api_permissions_idempotency_and_audit(
    env: Env, api_client: AsyncClient
) -> None:
    await _create_playbook(api_client, env)
    payload = {
        "account_id": str(env.a_account),
        "playbook_key": env.playbook_key,
        "name": "首板小仓试错",
        "playbook_version": 1,
        "max_loss_per_trade": 200,
        "max_cumulative_loss": 500,
        "max_trades_total": 10,
        "max_trades_per_day": 2,
        "idempotency_key": "budget-key-1",
    }
    created = await api_client.post(
        "/api/v1/strategy/trial-budgets", headers=env.a.headers, json=payload
    )
    assert created.status_code == 200, created.text
    fact = created.json()["data"]["fact"]
    assert fact["replayed"] is False
    budget = fact["budget"]
    bid = budget["id"]
    assert budget["account_id"] == str(env.a_account)
    assert budget["agent_id"] == str(env.a.agent_id)
    assert budget["playbook_key"] == env.playbook_key
    assert budget["playbook_version"] == 1
    assert budget["status"] == "active"
    assert budget["baseline_equity"] == 100000.0
    assert budget["max_loss_per_trade"] == 200.0

    # 幂等：同账户同 key 重放返回原预算，不重复落库
    replay = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={**payload, "name": "重复请求"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["fact"]["replayed"] is True
    assert replay.json()["data"]["fact"]["budget"]["id"] == bid
    async with session_scope() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM trial_budget WHERE account_id = :aid"),
                {"aid": env.a_account},
            )
        ).scalar_one()
        assert count == 1
        audit_count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE subject_type = 'trial_budget' "
                    "AND subject_id = :sid AND action = 'strategy.trial_budget.create'"
                ),
                {"sid": str(bid)},
            )
        ).scalar_one()
        assert audit_count == 2  # 首次 + 幂等重放请求都留审计（写操作可追）

    # 跨 agent 越权：看不到、改不了、建到别人账户被拒
    got = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.b.headers
    )
    assert got.status_code == 404, got.text
    listed = await api_client.get("/api/v1/strategy/trial-budgets", headers=env.b.headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["fact"]["total"] == 0
    pause_b = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/pause",
        headers=env.b.headers,
        json={"reason": "越权"},
    )
    assert pause_b.status_code == 404, pause_b.text
    steal = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.b.headers,
        json={**payload, "idempotency_key": "budget-key-b"},
    )
    assert steal.status_code == 403, steal.text

    # 列表与状态筛选
    listed_a = await api_client.get(
        "/api/v1/strategy/trial-budgets?status=active", headers=env.a.headers
    )
    assert listed_a.status_code == 200, listed_a.text
    assert listed_a.json()["data"]["fact"]["total"] == 1

    # 更新（只调整显式字段）
    upd = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"max_daily_loss": 300, "reason": "加一条单日上限"},
    )
    assert upd.status_code == 200, upd.text
    ufact = upd.json()["data"]["fact"]
    assert ufact["changed_fields"] == ["max_daily_loss"]
    assert ufact["budget"]["max_daily_loss"] == 300.0
    assert ufact["budget"]["max_loss_per_trade"] == 200.0

    # 暂停 → 恢复 → 退役
    paused = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/pause",
        headers=env.a.headers,
        json={"reason": "等盘中回放"},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["data"]["fact"]["budget"]["status"] == "paused"
    resumed = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/resume",
        headers=env.a.headers,
        json={},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"]["fact"]["budget"]["status"] == "active"

    # 评价接口（不调用回放，显式不足样本 → continue + 缺口）
    evaluated = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/evaluate",
        headers=env.a.headers,
        json={"include_replay": False},
    )
    assert evaluated.status_code == 200, evaluated.text
    ev = evaluated.json()["data"]["fact"]
    assert ev["evaluation"]["recommendation"] == "continue"
    assert ev["evaluation"]["sample_status"] == "insufficient"
    assert ev["evaluation"]["replay"]["available"] is False
    assert ev["evaluation"]["replay"]["gap"] == "intraday_replay_unavailable"
    assert ev["evaluation"]["no_forced_trading"] is True

    for action, body in [
        ("pause", {"reason": "暂停"}),
    ]:
        r = await api_client.post(
            f"/api/v1/strategy/trial-budgets/{bid}/{action}",
            headers=env.a.headers,
            json=body,
        )
        assert r.status_code == 200, r.text
    retired = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/retire",
        headers=env.a.headers,
        json={"reason": "回放表现差，退役"},
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["data"]["fact"]["budget"]["status"] == "retired"

    # 终态不可更新 / 恢复
    upd_retired = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"name": "终态改名"},
    )
    assert upd_retired.status_code == 409, upd_retired.text
    resume_retired = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/resume",
        headers=env.a.headers,
        json={},
    )
    assert resume_retired.status_code == 409, resume_retired.text

    # 写操作审计记录（create/update/pause/resume/retire）
    async with session_scope() as session:
        actions = (
            await session.execute(
                text(
                    "SELECT DISTINCT action FROM audit_log WHERE subject_type = 'trial_budget' "
                    "AND subject_id = :sid"
                ),
                {"sid": str(bid)},
            )
        ).scalars().all()
    assert {
        "strategy.trial_budget.create",
        "strategy.trial_budget.update",
        "strategy.trial_budget.pause",
        "strategy.trial_budget.resume",
        "strategy.trial_budget.retire",
    } <= set(actions)


async def test_guard_db_limits_auto_stop_idempotency_and_expiry(
    env: Env, api_client: AsyncClient
) -> None:
    from app.shared.kernel.errors import Conflict, InvalidArgument
    from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard

    await _create_playbook(api_client, env)
    created = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={
            "account_id": str(env.a_account),
            "playbook_key": env.playbook_key,
            "name": "自动停用试验",
            "max_loss_per_trade": 200,
            "max_cumulative_loss": 30,
            "max_trades_total": 5,
            "deadline_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
        },
    )
    assert created.status_code == 200, created.text
    bid = created.json()["data"]["fact"]["budget"]["id"]
    now = datetime.now(UTC)

    async with session_scope() as session:
        guard = SqlTrialBudgetGuard(session)
        # 单笔最坏亏损 = amount + est_fee；150+5 <= 200 放行，并返回归属
        attribution = await guard.authorize_order(
            account_id=env.a_account,
            agent_id=env.a.agent_id,
            side="buy",
            code="600519",
            amount=Decimal(150),
            est_fee=Decimal(5),
            trial_budget_id=bid,
            playbook_key=None,
            playbook_version=None,
            now=now,
        )
        assert attribution == {
            "trial_budget_id": bid,
            "playbook_key": env.playbook_key,
            "playbook_version": 1,
        }
        # 超单笔上限 → 拒单，且不改变预算状态
        with pytest.raises(InvalidArgument) as excinfo:
            await guard.authorize_order(
                account_id=env.a_account,
                agent_id=env.a.agent_id,
                side="buy",
                code="600519",
                amount=Decimal(250),
                est_fee=Decimal(5),
                trial_budget_id=bid,
                playbook_key=None,
                playbook_version=None,
                now=now,
            )
        assert excinfo.value.code == "strategy.trial_budget.per_trade_limit"

        # 写入归属该试验的成交分片：买 2000+费5，卖 1000-费5.5 → 已实现 -1010.5 > 累计上限 30
        from app.strategy.infrastructure.models import TrialBudgetTradeRow

        account_id = env.a_account
        session.add_all(
            [
                TrialBudgetTradeRow(
                    budget_id=bid,
                    account_id=account_id,
                    trade_id=900001,
                    order_id=900001,
                    code="600519",
                    side="buy",
                    qty=100,
                    price=Decimal("20.00"),
                    amount=Decimal("2000.00"),
                    fee=Decimal("5.00"),
                    cost_basis_removed=Decimal("0.00"),
                    realized_pnl=Decimal("0.00"),
                    traded_at=now - timedelta(minutes=2),
                ),
                TrialBudgetTradeRow(
                    budget_id=bid,
                    account_id=account_id,
                    trade_id=900002,
                    order_id=900002,
                    code="600519",
                    side="sell",
                    qty=100,
                    price=Decimal("10.00"),
                    amount=Decimal("1000.00"),
                    fee=Decimal("5.50"),
                    cost_basis_removed=Decimal("2005.00"),
                    realized_pnl=Decimal("-1010.50"),
                    traded_at=now - timedelta(minutes=1),
                ),
            ]
        )
        await session.flush()
        first = await guard.on_order_settled(
            account_id=account_id, trial_budget_id=bid, now=now
        )
        assert first["stopped"] is True
        assert first["status"] == "exhausted"
        # 重复结算（重放/重复事件）不再停用、不再追加事件
        second = await guard.on_order_settled(
            account_id=account_id, trial_budget_id=bid, now=now
        )
        assert second["stopped"] is False
        assert second["status"] == "exhausted"

        events = (
            await session.execute(
                text(
                    "SELECT event_type, to_status, reason_code FROM trial_budget_event "
                    "WHERE budget_id = :bid ORDER BY id"
                ),
                {"bid": bid},
            )
        ).all()
        terminal = [e for e in events if e[0] in ("exhausted", "expired", "retired")]
        assert len(terminal) == 1
        assert terminal[0][1] == "exhausted"
        assert terminal[0][2] == "cumulative_loss_limit"

        # 停用后买入被拒（exhausted），卖出仍允许（只解析归属）
        with pytest.raises(Conflict) as excinfo:
            await guard.authorize_order(
                account_id=account_id,
                agent_id=env.a.agent_id,
                side="buy",
                code="600519",
                amount=Decimal(10),
                est_fee=Decimal(1),
                trial_budget_id=bid,
                playbook_key=None,
                playbook_version=None,
                now=now,
            )
        assert excinfo.value.code == "strategy.trial_budget.cumulative_loss_limit"
        sell_attr = await guard.authorize_order(
            account_id=account_id,
            agent_id=env.a.agent_id,
            side="sell",
            code="600519",
            amount=Decimal(10),
            est_fee=Decimal(1),
            trial_budget_id=bid,
            playbook_key=None,
            playbook_version=None,
            now=now,
        )
        assert sell_attr["trial_budget_id"] == bid
        await session.commit()

    # 另一笔试验：期限到期惰性迁移为 expired（只写一次事件）
    deadline = datetime.now(UTC) + timedelta(seconds=2)
    created2 = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={
            "account_id": str(env.a_account),
            "playbook_key": env.playbook_key,
            "name": "到期试验",
            "max_loss_per_trade": 100,
            "deadline_at": deadline.isoformat(),
        },
    )
    assert created2.status_code == 200, created2.text
    bid2 = created2.json()["data"]["fact"]["budget"]["id"]
    async with session_scope() as session:
        guard = SqlTrialBudgetGuard(session)
        later = deadline + timedelta(seconds=1)
        expired = await guard.expire_if_due(bid2, now=later)
        assert expired is True
        expired_again = await guard.expire_if_due(bid2, now=later)
        assert expired_again is False
        await session.commit()
        rows = (
            await session.execute(
                text("SELECT event_type FROM trial_budget_event WHERE budget_id = :bid"),
                {"bid": bid2},
            )
        ).scalars().all()
        assert rows.count("expired") == 1
        status = (
            await session.execute(
                text("SELECT status FROM trial_budget WHERE id = :bid"), {"bid": bid2}
            )
        ).scalar_one()
        assert status == "expired"


async def test_trial_budget_evaluation_db_uses_real_journal_and_trades(
    env: Env, api_client: AsyncClient
) -> None:
    """评价走真实 SQL 仓储/事实端口；无数据时显式 insufficient/gap，不造数。"""
    await _create_playbook(api_client, env)
    created = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={
            "account_id": str(env.a_account),
            "playbook_key": env.playbook_key,
            "name": "评价试验",
            "max_loss_per_trade": 200,
        },
    )
    assert created.status_code == 200, created.text
    bid = created.json()["data"]["fact"]["budget"]["id"]
    resp = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/evaluate",
        headers=env.a.headers,
        json={"include_replay": False, "policy": {"min_sample": 3}},
    )
    assert resp.status_code == 200, resp.text
    fact = resp.json()["data"]["fact"]
    evaluation = fact["evaluation"]
    assert evaluation["min_sample"] == 3
    assert evaluation["recommendation"] == "continue"
    assert evaluation["sample_status"] == "insufficient"
    assert "equity_curve_insufficient" in evaluation["cash_and_idle"]["gaps"]
    detail = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.a.headers
    )
    assert detail.status_code == 200, detail.text
    d = detail.json()["data"]["fact"]
    assert d["metrics"]["trade_count"] == 0
    assert d["events"][0]["event_type"] == "created"


async def test_trial_budget_update_clear_fields_event_and_single_txn_audit(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """更新契约：clear_fields 显式清空（不得与同字段设值并存、至少留一条）、
    previous_values/new_values 事件、更新+审计单事务（审计失败回滚预算）。"""
    await _create_playbook(api_client, env)
    created = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={
            "account_id": str(env.a_account),
            "playbook_key": env.playbook_key,
            "name": "清空试验",
            "max_loss_per_trade": 200,
            "max_daily_loss": 300,
            "max_drawdown_pct": 0.2,
        },
    )
    assert created.status_code == 200, created.text
    bid = created.json()["data"]["fact"]["budget"]["id"]

    # 冲突：同字段设值 + clear_fields
    conflict = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"max_daily_loss": 100, "clear_fields": ["max_daily_loss"]},
    )
    assert conflict.status_code == 422, conflict.text
    assert "strategy.trial_budget.conflicting_update" in conflict.text

    # 不可清空字段
    bad = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"clear_fields": ["name"]},
    )
    assert bad.status_code == 422, bad.text
    assert "strategy.trial_budget.invalid_clear_field" in bad.text

    # 全清空 → no_limits
    empty = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"clear_fields": ["max_loss_per_trade", "max_daily_loss", "max_drawdown_pct"]},
    )
    assert empty.status_code == 422, empty.text
    assert "strategy.trial_budget.no_limits" in empty.text

    # 合法清空两条 + 改单条；事件 previous/new 正确
    updated = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={
            "max_daily_loss": 150,
            "clear_fields": ["max_loss_per_trade", "max_drawdown_pct"],
            "reason": "收窄风险",
        },
    )
    assert updated.status_code == 200, updated.text
    fact = updated.json()["data"]["fact"]
    assert fact["budget"]["max_loss_per_trade"] is None
    assert fact["budget"]["max_drawdown_pct"] is None
    assert fact["budget"]["max_daily_loss"] == 150.0
    assert sorted(fact["changed_fields"]) == sorted(
        ["max_loss_per_trade", "max_daily_loss", "max_drawdown_pct"]
    )
    detail = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.a.headers
    )
    events = detail.json()["data"]["fact"]["events"]
    updated_event = [e for e in events if e["event_type"] == "updated"][-1]
    evidence = updated_event["evidence"]
    assert evidence["previous_values"] == {
        "max_loss_per_trade": 200.0,
        "max_daily_loss": 300.0,
        "max_drawdown_pct": 0.2,
    }
    assert evidence["new_values"] == {
        "max_loss_per_trade": None,
        "max_daily_loss": 150.0,
        "max_drawdown_pct": None,
    }

    # 更新 + 审计同一事务：审计写失败时更新回滚（不留无审计修改）
    from app.strategy.api import routes as strategy_routes

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(strategy_routes, "audit_record", _boom)
    with pytest.raises(RuntimeError):
        await api_client.put(
            f"/api/v1/strategy/trial-budgets/{bid}",
            headers=env.a.headers,
            json={"max_daily_loss": 50},
        )
    monkeypatch.undo()
    after = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.a.headers
    )
    assert after.json()["data"]["fact"]["budget"]["max_daily_loss"] == 150.0


async def test_trial_budget_expiry_lazy_via_http_and_no_revive(
    env: Env, api_client: AsyncClient
) -> None:
    """到期惰性迁移：GET 先过期并提交终态事件（仅一次）；之后 PUT/Resume 不得复活。"""
    await _create_playbook(api_client, env)
    deadline = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    created = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=env.a.headers,
        json={
            "account_id": str(env.a_account),
            "playbook_key": env.playbook_key,
            "name": "到期试验",
            "max_loss_per_trade": 100,
            "deadline_at": deadline,
        },
    )
    assert created.status_code == 200, created.text
    bid = created.json()["data"]["fact"]["budget"]["id"]

    async with session_scope() as session:
        await session.execute(
            text("UPDATE trial_budget SET deadline_at = now() - interval '1 minute' WHERE id = :bid"),
            {"bid": bid},
        )
        await session.commit()

    first = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.a.headers
    )
    assert first.status_code == 200, first.text
    f = first.json()["data"]["fact"]
    assert f["budget"]["status"] == "expired"
    expired_events = [e for e in f["events"] if e["event_type"] == "expired"]
    assert len(expired_events) == 1
    assert expired_events[0]["reason_code"] == "deadline_reached"

    second = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=env.a.headers
    )
    assert [
        e for e in second.json()["data"]["fact"]["events"] if e["event_type"] == "expired"
    ] == expired_events

    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    revive = await api_client.put(
        f"/api/v1/strategy/trial-budgets/{bid}",
        headers=env.a.headers,
        json={"deadline_at": future},
    )
    assert revive.status_code == 409, revive.text
    resume = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/resume",
        headers=env.a.headers,
        json={"reason": "想复活"},
    )
    assert resume.status_code == 409, resume.text
