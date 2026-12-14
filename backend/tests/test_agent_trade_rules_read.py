"""agent 自设交易规则的**只读感知面**（审计缺口 #6）。

规则本身（`trade_rule`）的写入只有 agent 的 `rule_add` / `rule_remove`；这里测 owner 与
admin 两个只读入口，口径是三处返回同一份 `rules_payload`——同一条规则在 agent 工具、
用户端、后台看到的字段必须一样，否则「为什么被拒」会对不上。

端点用假 session + 假仓储直测，不碰真库。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.shared.kernel.errors import NotFound
from app.trading.application import rules as rules_uc
from app.trading.domain.trade_rule import RuleType, TradeRule

AGENT_ID = UUID("11111111-1111-1111-1111-111111111111")


def _rule(
    *,
    rule_type: RuleType,
    params: dict,
    rule_id: int,
    enabled: bool = True,
    note: str = "",
) -> TradeRule:
    return TradeRule(
        agent_id=AGENT_ID,
        rule_type=rule_type,
        params=params,
        enabled=enabled,
        note=note,
        id=rule_id,
    )


RULES = [
    _rule(
        rule_type=RuleType.FORBID_BOARD_BUY,
        params={"boards": ["gem"]},
        rule_id=3,
        note="创业板追高亏过两次",
    ),
    _rule(
        rule_type=RuleType.STOP_LOSS,
        params={"pct": 8.0},
        rule_id=4,
        enabled=False,
    ),
]


def test_rules_payload_shape_carries_labels_and_catalog() -> None:
    """三处共用的 payload：条数、启用数、类型目录、每条的中文名与参数。"""
    payload = rules_uc.rules_payload(RULES)

    assert payload["count"] == 2
    assert payload["enabled_count"] == 1
    assert [item["rule_type"] for item in payload["rules"]] == [
        "forbid_board_buy",
        "stop_loss",
    ]
    assert payload["rules"][0]["label"] == "板块禁买"
    assert payload["rules"][0]["params"] == {"boards": ["gem"]}
    assert payload["rules"][0]["note"] == "创业板追高亏过两次"
    # 类型目录随读返回：界面不用再硬编码一遍「这条规则是什么意思」。
    catalog = {item["rule_type"]: item for item in payload["supported_types"]}
    assert set(catalog) == {kind.value for kind in RuleType}
    assert "ST 是戴帽状态不是板块" in catalog["forbid_board_buy"]["semantics"]


def _patch_scope(monkeypatch: pytest.MonkeyPatch, module, *, agent: object | None):
    """把某个路由模块的 session_scope 换成固定返回 agent 的假会话。"""

    class FakeSession:
        async def get(self, model, key):
            return agent

    @asynccontextmanager
    async def scope():
        yield FakeSession()

    monkeypatch.setattr(module, "session_scope", scope)


def _patch_trading_repo(monkeypatch: pytest.MonkeyPatch, module, rules: list[TradeRule]):
    @asynccontextmanager
    async def repo_scope():
        yield SimpleNamespace()

    async def fake_list_rules(repo, *, agent_id):
        assert agent_id == AGENT_ID
        return rules

    monkeypatch.setattr(module, "trading_repo_scope", repo_scope)
    monkeypatch.setattr(module.rules_uc, "list_rules", fake_list_rules)


async def test_admin_reads_agent_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent.api import admin_agent_routes

    _patch_scope(monkeypatch, admin_agent_routes, agent=SimpleNamespace(id=AGENT_ID))
    _patch_trading_repo(monkeypatch, admin_agent_routes, RULES)

    payload = await admin_agent_routes.admin_agent_rules(admin=object(), agent_id=AGENT_ID)

    data = payload["data"]
    assert data["agent_id"] == str(AGENT_ID)
    assert data["count"] == 2
    assert data["rules"][0]["label"] == "板块禁买"
    assert data["supported_types"]


async def test_admin_rules_404s_for_unknown_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent.api import admin_agent_routes

    _patch_scope(monkeypatch, admin_agent_routes, agent=None)
    with pytest.raises(NotFound) as excinfo:
        await admin_agent_routes.admin_agent_rules(admin=object(), agent_id=AGENT_ID)
    assert excinfo.value.code == "agent.not_found"


def _patch_owner(monkeypatch: pytest.MonkeyPatch, *, owned: bool):
    from app.identity.api import user_routes

    class FakeGetMyAgent:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, owner_user_id, agent_id, *, include_deleted=True):
            if not owned:
                # 与真实用例一致：不是自己的 agent 一律 404，不泄露存在性
                raise NotFound("agent 不存在", code="agent.not_owned")
            return SimpleNamespace(id=agent_id)

    monkeypatch.setattr(user_routes, "SqlIdentityRepository", lambda session: object())
    monkeypatch.setattr(user_routes, "GetMyAgent", FakeGetMyAgent)

    @asynccontextmanager
    async def scope():
        yield object()

    monkeypatch.setattr(user_routes, "session_scope", scope)


async def test_owner_reads_agent_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.identity.api import user_routes

    _patch_owner(monkeypatch, owned=True)
    _patch_trading_repo(monkeypatch, user_routes, RULES)

    user = SimpleNamespace(user=SimpleNamespace(id=uuid4()))
    payload = await user_routes.my_agent_rules(user, AGENT_ID)

    data = payload["data"]
    assert data["agent_id"] == str(AGENT_ID)
    assert data["enabled_count"] == 1
    assert data["rules"][1]["rule_type"] == "stop_loss"
    assert data["rules"][1]["enabled"] is False


async def test_owner_cannot_read_other_agents_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.identity.api import user_routes

    _patch_owner(monkeypatch, owned=False)
    user = SimpleNamespace(user=SimpleNamespace(id=uuid4()))
    with pytest.raises(NotFound) as excinfo:
        await user_routes.my_agent_rules(user, AGENT_ID)
    assert excinfo.value.code == "agent.not_owned"
