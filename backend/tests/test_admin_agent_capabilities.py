"""后台 agent 级能力覆盖（item 274 片5）。

片4 之后 owner 配置面（`strategy.config`）只能按角色开——想给一个 agent 开，同角色
其它 agent 会一起开。这里测的是「单个 agent 覆盖」这条新写路径的口径：

1. 整份替换：传数组 = 该 agent 的完整能力集；传 `null` = 删除覆盖、回到跟随角色；
2. 值相同不写库（幂等，`changed=False`）；
3. 未知能力 / 非数组 = 400 `agent.capabilities_invalid`，不静默丢弃；
4. 与角色能力同一份合并口径（`effective_capabilities`），工具可见性与下单闸门共用；
5. 后台「工具」页三栏切分：visible / owner 配置面未开（locked）/ 其它不可见（hidden）。
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from app.agent.api import admin_agent_routes
from app.agent.api.admin_agent_routes import split_tools
from app.agent.application.admin_agent_ops import (
    AgentAdminState,
    UpdateAgentCapabilities,
)
from app.identity.domain.models import Mandate
from app.shared.kernel.capabilities import CAP_STRATEGY_CONFIG, effective_capabilities
from app.shared.kernel.errors import InvalidArgument, NotFound

MANDATE = Mandate(
    max_position_pct=Decimal("0.20"),
    max_gross_pct=Decimal("0.50"),
    max_daily_loss_pct=Decimal("0.03"),
    max_trades_per_day=5,
)
STATE = AgentAdminState(
    agent_id=7, principal_id=70, status="active", mandate=MANDATE
)


class FakeRepo:
    def __init__(
        self,
        state: AgentAdminState | None = STATE,
        *,
        stored: list[str] | None = None,
    ) -> None:
        self.state = (
            replace(state, capabilities_override=tuple(stored))
            if state is not None and stored is not None
            else state
        )
        self.writes: list[list[str] | None] = []

    async def get_state(self, agent_id: int) -> AgentAdminState | None:
        if self.state is None or self.state.agent_id != agent_id:
            return None
        return self.state

    async def set_capabilities_override(
        self, agent_id: int, value: list[str] | None
    ) -> list[str] | None:
        self.writes.append(value)
        if self.state is not None:
            self.state = replace(
                self.state,
                capabilities_override=tuple(value) if value is not None else None,
            )
        return list(value) if value is not None else None


# ---------------- 用例 ----------------


async def test_override_replaces_role_capabilities():
    repo = FakeRepo()

    change = await UpdateAgentCapabilities(repo).execute(7, ["market.read", CAP_STRATEGY_CONFIG])

    assert change.changed is True
    assert change.before is None
    assert change.after == ["market.read", CAP_STRATEGY_CONFIG]
    assert repo.writes == [["market.read", CAP_STRATEGY_CONFIG]]


async def test_null_clears_override():
    repo = FakeRepo(stored=["market.read", CAP_STRATEGY_CONFIG])

    change = await UpdateAgentCapabilities(repo).execute(7, None)

    assert change.before == ["market.read", CAP_STRATEGY_CONFIG]
    assert change.after is None
    assert change.changed is True
    assert repo.writes == [None]


async def test_same_value_is_noop():
    repo = FakeRepo(stored=["market.read"])

    change = await UpdateAgentCapabilities(repo).execute(7, ["market.read"])

    assert change.changed is False
    assert repo.writes == []


async def test_unknown_capability_is_400():
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentCapabilities(repo).execute(7, ["strategy.confg"])

    assert exc.value.code == "agent.capabilities_invalid"
    assert "strategy.confg" in exc.value.detail["capability"]
    assert not repo.writes


async def test_non_list_is_400():
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentCapabilities(repo).execute(7, "strategy.config")  # type: ignore[arg-type]

    assert exc.value.code == "agent.capabilities_invalid"
    assert not repo.writes


async def test_missing_agent_is_404():
    with pytest.raises(NotFound) as exc:
        await UpdateAgentCapabilities(FakeRepo(None)).execute(7, ["market.read"])

    assert exc.value.code == "agent.not_found"


async def test_duplicates_are_dropped_and_order_kept():
    repo = FakeRepo()

    change = await UpdateAgentCapabilities(repo).execute(
        7, ["market.read", CAP_STRATEGY_CONFIG, "market.read"]
    )

    assert change.after == ["market.read", CAP_STRATEGY_CONFIG]


# ---------------- 合并口径 ----------------


def test_effective_capabilities_follows_role_when_null():
    assert effective_capabilities(("market.read",), None) == ("market.read",)


def test_effective_capabilities_replaces_not_merges():
    # 整份替换：不收窄就会变成「角色能力 + 覆盖」，关不掉任何东西。
    assert effective_capabilities(("market.read", "trading.write"), ["market.read"]) == (
        "market.read",
    )


def test_effective_capabilities_empty_list_is_explicit_empty():
    assert effective_capabilities(("market.read",), []) == ()


# ---------------- 工具三栏 ----------------


def _tools(*names: str) -> list[dict[str, str]]:
    from app.agent.api.admin_agent_routes import _tool_item

    class _Named:
        def __init__(self, name: str) -> None:
            self.name = name
            self.description = ""

    return [_tool_item(_Named(name)) for name in names]


def test_split_tools_three_buckets():
    """D1 后目录读（role_list）归 strategy.read：没这能力是「其它不可见」，不是 locked。

    locked 只留给 owner 配置面（写操作/比赛/派活/本金池），因为它可以靠 owner 开通。
    """
    groups = split_tools(
        _tools("agent_whoami", "quote_get", "role_list", "role_create", "order_place"),
        ["market.read", "account.read"],
        False,
    )

    assert [tool["name"] for tool in groups["visible"]] == ["agent_whoami", "quote_get"]
    assert [tool["name"] for tool in groups["locked"]] == ["role_create"]
    assert [tool["name"] for tool in groups["hidden"]] == ["role_list", "order_place"]


def test_split_tools_strategy_config_moves_locked_to_visible():
    tools = _tools("agent_whoami", "role_list", "role_create", "contest_join")

    groups = split_tools(tools, ["market.read", CAP_STRATEGY_CONFIG], True)

    # strategy.config 只解锁 owner 配置面；目录读要 strategy.read（D1 前后一致的口径：
    # 写权限不隐含读权限，读靠默认面/显式 strategy.read）
    assert {tool["name"] for tool in groups["visible"]} == {
        "agent_whoami",
        "role_create",
        "contest_join",
    }
    assert groups["locked"] == []
    assert [tool["name"] for tool in groups["hidden"]] == ["role_list"]


# ---------------- 权限 ----------------


def _route(method: str, path: str) -> Any:
    for route in admin_agent_routes.router.routes:
        if route.path == path and method in route.methods:
            return route
    raise AssertionError(f"没找到 {method} {path}")


@pytest.mark.parametrize(
    ("method", "path", "permission"),
    [
        ("GET", "/api/v1/admin/agents/{agent_id}/tools", "agent:agent:read"),
        ("GET", "/api/v1/admin/agents/{agent_id}/subscriptions", "agent:agent:read"),
        ("PATCH", "/api/v1/admin/agents/{agent_id}/capabilities", "agent:agent:write"),
    ],
)
def test_route_declares_permission(method, path, permission):
    route = _route(method, path)

    permissions = {
        getattr(dep.call, "permission", None) for dep in route.dependant.dependencies
    }
    assert permissions - {None} == {permission}


def test_capabilities_endpoint_requires_explicit_field():
    # 不做 HTTP 调用：只确认 body 把「没传」与「传 null」分开。
    body = admin_agent_routes.AdminAgentCapabilitiesBody()
    assert "capabilities_override" not in body.model_fields_set

    body = admin_agent_routes.AdminAgentCapabilitiesBody(capabilities_override=None)
    assert "capabilities_override" in body.model_fields_set
