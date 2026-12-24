"""item 634：交易日志 / 事后反事实归因 / 版本化打法账本（真库 + 真 app）。

真库测什么（纯逻辑与用例替身已由 `test_trade_journal_domain.py` /
`test_trade_journal_use_cases.py` 覆盖）：

1. 真实事实来源：`actual` 从 `oms_order` / `oms_trade` / `oms_position` / `kline_daily`
   回读成交价、数量、费用、FIFO 成本、浮盈，agent 不能手填覆盖；
2. 归属/权限：agent 只能看写自己的日志与私有打法版本，跨 agent 404；
3. 版本追溯：`playbook_version` 每次更新追加快照（旧模板不被覆盖），日志可引用旧版本；
4. 复盘：`POST /journal/{id}/review` 把 verdict/错误类型/教训标签与 post_hoc 反事实
   分开存，反事实用真实日线算。

用例自带临时 principal / agent / apikey / 账户 / 订单 / 成交 / 日线，teardown 全清。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CN = timezone(timedelta(hours=8))
CODE = "699091"
DECISION_AT = datetime(2026, 12, 1, 10, 0, tzinfo=CN)
TEMPLATE = {"mode": "daban", "sizing_pct": 20, "stop_loss_pct": -5, "take_profit_pct": 15}
BARS = [
    (date(2026, 12, 1), "10.00", "10.50", "9.80", "10.20"),
    (date(2026, 12, 2), "10.40", "11.00", "10.10", "10.80"),
    (date(2026, 12, 3), "10.80", "11.20", "10.30", "10.60"),
    (date(2026, 12, 4), "10.60", "10.90", "9.50", "9.90"),
    (date(2026, 12, 7), "9.90", "10.40", "9.70", "10.30"),
]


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
    account_id: uuid.UUID
    order_id: int
    playbook_key: str


def _f(value: Any) -> float:
    return float(value)  # str / int / float / Decimal 都可（JSON 里 Decimal 可能是字符串）


async def _create_agent() -> AgentBox:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item634-{uuid.uuid4().hex[:10]}"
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
            agent_id=agent_id, name=f"item634-{tag}", ttl_days=1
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


async def _seed_trading_facts(agent: AgentBox) -> tuple[uuid.UUID, int]:
    from app.marketdata.infrastructure.models import KlineDaily
    from app.trading.infrastructure.models import (
        AgentAccountBinding,
        CapitalAccount,
        OmsOrder,
        OmsPosition,
        OmsTrade,
    )

    account_id = uuid.uuid4()
    async with session_scope() as session:
        session.add(
            CapitalAccount(
                id=account_id,
                principal_id=agent.owner_principal_id,
                name=f"item634-{agent.tag}",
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
        submitted_at = DECISION_AT + timedelta(minutes=12)
        order = OmsOrder(
            account_id=account_id,
            agent_id=agent.agent_id,
            code=CODE,
            side="buy",
            price=Decimal("10.000"),
            qty=100,
            filled_qty=100,
            filled_amount=Decimal("1006.00"),
            est_fee=Decimal("5.05"),
            status="filled",
            submitted_at=submitted_at.astimezone(UTC),
            filled_at=(submitted_at + timedelta(seconds=3)).astimezone(UTC),
        )
        session.add(order)
        await session.flush()
        session.add(
            OmsTrade(
                order_id=order.id,
                account_id=account_id,
                code=CODE,
                side="buy",
                price=Decimal("10.060"),
                qty=100,
                amount=Decimal("1006.00"),
                fee=Decimal("5.05"),
                commission=Decimal("5.00"),
                stamp_tax=Decimal("0.00"),
                transfer_fee=Decimal("0.05"),
                traded_at=(submitted_at + timedelta(seconds=3)).astimezone(UTC),
                match_type="continuous",
            )
        )
        session.add(
            OmsPosition(
                account_id=account_id,
                code=CODE,
                qty_total=100,
                qty_available=0,
                frozen_qty=0,
                cost_price=Decimal("10.1105"),
                last_price=Decimal("10.300"),
            )
        )
        for trade_date, open_, high, low, close in BARS:
            session.add(
                KlineDaily(
                    code=CODE,
                    trade_date=trade_date,
                    open=Decimal(open_),
                    high=Decimal(high),
                    low=Decimal(low),
                    close=Decimal(close),
                    volume=123456,
                )
            )
        await session.commit()
        return account_id, order.id


async def _drop_agent(agent: AgentBox) -> None:
    async with session_scope() as session:
        for sql, params in [
            (
                ("DELETE FROM audit_log WHERE subject_type = 'trade_journal' AND "
                "subject_id IN (SELECT id::text FROM trade_journal WHERE agent_id = :aid)"),
                {"aid": agent.agent_id},
            ),
            (
                ("DELETE FROM trade_journal_review WHERE journal_id IN "
                "(SELECT id FROM trade_journal WHERE agent_id = :aid)"),
                {"aid": agent.agent_id},
            ),
            ("DELETE FROM trade_journal WHERE agent_id = :aid", {"aid": agent.agent_id}),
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


async def _drop_facts(account_id: uuid.UUID, playbook_key: str | None) -> None:
    async with session_scope() as session:
        for sql, params in [
            ("DELETE FROM oms_trade WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM oms_position WHERE account_id = :aid", {"aid": account_id}),
            ("DELETE FROM oms_order WHERE account_id = :aid", {"aid": account_id}),
            (
                "DELETE FROM agent_account_binding WHERE account_id = :aid",
                {"aid": account_id},
            ),
            ("DELETE FROM kline_daily WHERE code = :code", {"code": CODE}),
            ("DELETE FROM capital_account WHERE id = :aid", {"aid": account_id}),
        ]:
            await session.execute(text(sql), params)
        if playbook_key is not None:
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE subject_type = 'playbook' AND subject_id = :key"
                ),
                {"key": playbook_key},
            )
            await session.execute(
                text("DELETE FROM playbook_version WHERE playbook_key = :key"),
                {"key": playbook_key},
            )
            await session.execute(
                text("DELETE FROM playbook WHERE key = :key"), {"key": playbook_key}
            )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env(api_client: AsyncClient) -> AsyncIterator[Env]:
    a = await _create_agent()
    b = await _create_agent()
    account_id, order_id = await _seed_trading_facts(a)
    key = f"jdb_{a.tag.replace('-', '_')}"
    try:
        yield Env(a=a, b=b, account_id=account_id, order_id=order_id, playbook_key=key)
    finally:
        await _drop_facts(account_id, key)
        await _drop_agent(a)
        await _drop_agent(b)


async def test_journal_playbook_versions_and_review_end_to_end(
    env: Env, api_client: AsyncClient
) -> None:
    headers = env.a.headers
    # ---- 版本化打法账本：每次更新追加快照，旧模板保留可追溯
    created = await api_client.post(
        "/api/v1/strategy/playbooks",
        headers=headers,
        json={"key": env.playbook_key, "name": "首板回封 A", "template": TEMPLATE},
    )
    assert created.status_code == 200, created.text
    pb = created.json()["data"]["fact"]["playbook"]
    assert pb["version"] == 1
    assert pb["source"] == "agent"
    assert pb["agent_id"] == str(env.a.agent_id)

    updated_v2 = await api_client.put(
        f"/api/v1/strategy/playbooks/{env.playbook_key}",
        headers=headers,
        json={"description": "只做回封确认", "change_reason": "首日追高太多，加入回封确认"},
    )
    assert updated_v2.status_code == 200, updated_v2.text
    assert updated_v2.json()["data"]["fact"]["playbook"]["version"] == 2

    new_template = {**TEMPLATE, "sizing_pct": 15}
    updated_v3 = await api_client.put(
        f"/api/v1/strategy/playbooks/{env.playbook_key}",
        headers=headers,
        json={"template": new_template, "change_reason": "弱市降仓位到 15%"},
    )
    assert updated_v3.status_code == 200, updated_v3.text
    assert updated_v3.json()["data"]["fact"]["playbook"]["version"] == 3

    versions = await api_client.get(
        f"/api/v1/strategy/playbooks/{env.playbook_key}/versions", headers=headers
    )
    assert versions.status_code == 200, versions.text
    vf = versions.json()["data"]["fact"]
    assert vf["current_version"] == 3
    assert vf["count"] == 3
    items = vf["items"]
    assert [item["version"] for item in items] == [3, 2, 1]
    assert items[0]["template"]["sizing_pct"] == 15
    assert items[0]["change_reason"] == "弱市降仓位到 15%"
    assert items[1]["change_reason"] == "首日追高太多，加入回封确认"
    assert items[2]["template"]["sizing_pct"] == 20
    assert items[2]["change_reason"] is None  # 初始版本没有变更原因
    assert all(item["effective_at"] for item in items)

    # 另一个 agent 看不到私有打法的版本历史（404，不泄露存在性）
    other_versions = await api_client.get(
        f"/api/v1/strategy/playbooks/{env.playbook_key}/versions",
        headers=env.b.headers,
    )
    assert other_versions.status_code == 404

    # ---- 记录交易日志（当时视角）：引用旧版本 v1（旧版可追溯），自动关联订单
    recorded = await api_client.post(
        "/api/v1/strategy/journal",
        headers=headers,
        json={
            "decision": "buy",
            "code": CODE,
            "name": "测试标的",
            "sector": "白酒",
            "playbook_key": env.playbook_key,
            "playbook_version": 1,
            "setup": "首板回封",
            "reason": "回封确认后买入",
            "hypothesis": "次日冲高",
            "invalidation": "跌破分时均线",
            "plan_position_pct": 20,
            "risk_points": "回撤 5% 止损",
            "decision_at": DECISION_AT.isoformat(),
        },
    )
    assert recorded.status_code == 200, recorded.text
    fact = recorded.json()["data"]["fact"]
    journal = fact["journal"]
    journal_id = journal["id"]
    assert str(journal["agent_id"]) == str(env.a.agent_id)
    assert journal["decision"] == "buy"
    assert journal["playbook_key"] == env.playbook_key
    assert journal["playbook_version"] == 1  # 引用旧版，不随当前版本漂移
    assert journal["setup"] == "首板回封"
    assert journal["market_snapshot"] == {"status": "unknown"}  # 没填 = 显式 unknown
    # 自动按 agent+标的+方向+60 分钟窗口关联真实订单
    assert journal["order_id"] == env.order_id
    assert journal["account_id"] == str(env.account_id)

    # actual 全部从订单/成交流水/行情事实回读（不由 agent 手填）
    actual = fact["actual"]
    assert actual["perspective"] == "actual"
    assert actual["status"] == "ok"
    assert actual["order_id"] == env.order_id
    assert actual["filled"] is True
    assert actual["trade_count"] == 1
    assert actual["filled_qty"] == 100
    assert _f(actual["avg_fill_price"]) == pytest.approx(10.06)
    assert _f(actual["filled_amount"]) == pytest.approx(1006.0)
    assert _f(actual["fees"]) == pytest.approx(5.05)
    assert actual["open_qty"] == 100
    assert _f(actual["open_avg_cost"]) == pytest.approx(10.1105, abs=1e-4)
    assert _f(actual["realized_pnl"]) == pytest.approx(0.0, abs=1e-6)
    assert _f(actual["floating_pnl"]) == pytest.approx(
        (10.30 - 10.1105) * 100, abs=0.02
    )

    # ---- 事后复盘（post_hoc）：结论/错误类型/教训标签与当时记录分开存
    reviewed = await api_client.post(
        f"/api/v1/strategy/journal/{journal_id}/review",
        headers=headers,
        json={
            "verdict": "wrong",
            "error_type": "entry_timing",
            "lessons": "冲高追进，应等回封确认",
            "tags": ["追高", "时机"],
            "horizon_days": 5,
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    rf = reviewed.json()["data"]["fact"]
    review = rf["review"]
    assert review["verdict"] == "wrong"
    assert review["error_type"] == "entry_timing"
    assert review["lessons"] == "冲高追进，应等回封确认"
    assert review["tags"] == ["追高", "时机"]
    assert review["reviewed_by"] == f"agent:{env.a.agent_id}"
    cf = review["counterfactual"]
    assert cf["perspective"] == "post_hoc"
    assert cf["decision"] == "buy"
    assert cf["status"] == "ok"
    assert cf["reference_basis"] == "actual_fill"
    assert _f(cf["reference_price"]) == pytest.approx(10.06)
    assert cf["window"]["bars"] == 5
    assert _f(cf["max_favorable_excursion_pct"]) == pytest.approx(
        (11.20 / 10.06 - 1) * 100, abs=1e-3
    )
    assert _f(cf["max_adverse_excursion_pct"]) == pytest.approx(
        (9.50 / 10.06 - 1) * 100, abs=1e-3
    )
    assert _f(cf["return_pct"]) == pytest.approx((10.30 / 10.06 - 1) * 100, abs=1e-3)
    assert _f(cf["slippage_pct"]) == pytest.approx((10.06 / 10.20 - 1) * 100, abs=1e-2)
    assert rf["journal"]["market_snapshot"] == {"status": "unknown"}  # 当时记录没被反事实覆盖

    # ---- 详情 / 列表 / 统计
    detail = await api_client.get(
        f"/api/v1/strategy/journal/{journal_id}", headers=headers
    )
    assert detail.status_code == 200, detail.text
    df = detail.json()["data"]["fact"]
    assert df["journal"]["id"] == journal_id
    assert df["review"]["verdict"] == "wrong"
    assert df["actual"]["order_id"] == env.order_id

    listed = await api_client.get(
        "/api/v1/strategy/journal",
        headers=headers,
        params={"code": CODE, "playbook_key": env.playbook_key},
    )
    assert listed.status_code == 200, listed.text
    lf = listed.json()["data"]["fact"]
    assert lf["total"] == 1
    assert lf["items"][0]["id"] == journal_id
    assert lf["items"][0]["review_summary"]["verdict"] == "wrong"
    assert lf["items"][0]["review_summary"]["counterfactual_status"] == "ok"

    stats = await api_client.get(
        "/api/v1/strategy/journal/stats",
        headers=headers,
        params={"by": "playbook_version", "min_sample": 5},
    )
    assert stats.status_code == 200, stats.text
    st = stats.json()["data"]["fact"]["stats"]
    assert st["total"] == 1
    assert st["groups"], st
    group = st["groups"][0]
    assert group["key"] == f"{env.playbook_key}@1"
    assert group["count"] == 1
    # 复盘后按事后视角收益（post_hoc return）计一条有效结果，但样本不足不当结论
    assert group["decided"] == 1
    assert group["wins"] == 1
    assert group["flats"] == 0
    assert _f(group["expectancy_pct"]) == pytest.approx(
        (10.30 / 10.06 - 1) * 100, abs=1e-2
    )
    assert group["sample_status"] == "insufficient"
    assert "样本不足" in group["note"]
    assert st["summary"]

    # 跨 agent 隔离：列表看不到、详情/复盘 404（不泄露存在性）
    other_list = await api_client.get(
        "/api/v1/strategy/journal", headers=env.b.headers, params={"code": CODE}
    )
    assert other_list.status_code == 200
    assert other_list.json()["data"]["fact"]["total"] == 0
    other_detail = await api_client.get(
        f"/api/v1/strategy/journal/{journal_id}", headers=env.b.headers
    )
    assert other_detail.status_code == 404
    other_review = await api_client.post(
        f"/api/v1/strategy/journal/{journal_id}/review",
        headers=env.b.headers,
        json={"verdict": "right"},
    )
    assert other_review.status_code == 404
    # 跨 agent 指定别人的 agent_id 写日志 → 403
    other_write = await api_client.post(
        "/api/v1/strategy/journal",
        headers=env.b.headers,
        json={
            "agent_id": str(env.a.agent_id),
            "decision": "watch",
            "reason": "冒充写",
        },
    )
    assert other_write.status_code == 403


async def test_journal_validation_and_unknown_fallbacks(
    env: Env, api_client: AsyncClient
) -> None:
    headers = env.a.headers
    # buy 缺 code → 422
    missing_code = await api_client.post(
        "/api/v1/strategy/journal", headers=headers, json={"decision": "buy", "reason": "x"}
    )
    assert missing_code.status_code == 422
    # 不存在的打法版本 → 422，不静默落到当前版本
    bad_version = await api_client.post(
        "/api/v1/strategy/journal",
        headers=headers,
        json={
            "decision": "watch",
            "reason": "看戏",
            "playbook_key": "daban",
            "playbook_version": 99,
        },
    )
    assert bad_version.status_code == 422
    # 无关联成交的观望记录：允许，actual 显式 unknown，不编成交/盈亏
    watched = await api_client.post(
        "/api/v1/strategy/journal",
        headers=headers,
        json={
            "decision": "watch",
            "code": CODE,
            "reason": "高位没敢追",
            "setup": "高位观望",
            "decision_at": DECISION_AT.isoformat(),
        },
    )
    assert watched.status_code == 200, watched.text
    wf = watched.json()["data"]["fact"]
    assert wf["journal"]["order_id"] is None
    assert wf["actual"]["status"] == "unknown"
    assert wf["actual"]["filled"] is None
    assert wf["actual"]["avg_fill_price"] is None
    assert any("order_not_linked" in item for item in wf["actual"]["unknown"])
    # 事后复盘：观望无成交 → 以决策日之后首个交易日开盘价为参考价算机会结果
    w_review = await api_client.post(
        f"/api/v1/strategy/journal/{wf['journal']['id']}/review",
        headers=headers,
        json={"verdict": "wrong", "error_type": "missed_opportunity", "horizon_days": 3},
    )
    assert w_review.status_code == 200, w_review.text
    wcf = w_review.json()["data"]["fact"]["review"]["counterfactual"]
    assert wcf["perspective"] == "post_hoc"
    assert wcf["reference_basis"] == "next_open"
    assert str(wcf["reference_date"]) == "2026-12-02"
    # 窗口从参考日 12-02 起 3 根（12-02/03/04），末收 9.90
    assert _f(wcf["opportunity_return_pct"]) == pytest.approx(
        (9.90 / 10.40 - 1) * 100, abs=1e-2
    )
    assert wcf["window"]["bars"] == 3
    assert wcf["would_have_gained"] is False
