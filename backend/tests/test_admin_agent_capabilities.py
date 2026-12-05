"""后台 agent 级能力覆盖（item 274 片5）。

片4 之后 owner 配置面（`strategy.config`）按角色开——想只给一个 agent 开，用它下面这条
单 agent 覆盖路径（item 436 之后工具已全可见，这条覆盖只剩 `can_trade` 等执行判据）。这里测口径：

1. 整份替换：传数组 = 该 agent 的完整能力集；传 `null` = 删除覆盖、回到跟随角色；
2. 值相同不写库（幂等，`changed=False`）；
3. 未知能力 / 非数组 = 400 `agent.capabilities_invalid`，不静默丢弃；
4. 与角色能力同一份合并口径（`effective_capabilities`），下单闸门仍用它判 `can_trade`；
5. 工具清单投影 `tool_item` 保留 `capability` 键但值为空串（可见性分层已下线 · S1）。
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from app.agent.api import admin_agent_routes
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


# ---------------- 工具清单投影（S1） ----------------


def test_tool_item_keeps_capability_key_but_blank():
    """`capability` 键保留（前端旧版本按它渲染），值随可见性分层下线变空串。"""
    from app.agent.domain.tool_capabilities import first_line, tool_item

    class _Named:
        name = "order_place"
        description = "\n  下单（入队）\n第二行"

    item = tool_item(_Named())
    assert item == {
        "name": "order_place",
        "description": "下单（入队）",
        "capability": "",
    }
    assert first_line(None) == ""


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
