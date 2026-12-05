"""角色类型 + 非交易硬闸（item 111 / S2）+ 工具全放开（item 436 · S1）。

钉住四件事：

1. **用例层最外层拒开仓**：非交易角色即使 owner full（auto_level=L2 + access=full）
   下单，也返回 `role.trading_disabled`；平仓与撤单不受限（不留裸仓）。
2. **工具全可见**：`tools/list` 不再按角色能力过滤（也不再去读 `/agent/me`），
   非交易角色同样看到 `order_*` 与角色/打法配置工具——「看得见」不是「放得开」，
   执行仍由第 1 条的用例层闸门拦。
3. **档案默认值**：非交易角色不允许 `trading_enabled=true`（配置自相矛盾直接 400）。
4. **agent 自提权**：agent 凭证不能自己改 `capabilities/kind/trading_enabled`。

为什么这些测试不用真库：拒单发生在用例入口、档案闸门是纯函数，用假仓储能精确断言
「没有入队、没有冻结、落了 rejected 审计」；真库路径由 `test_migration_*` 与门禁里的
alembic 往返覆盖。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.agent.api import mcp_server
from app.agent.listener.prompt import WakeContext, build_prompt
from app.shared.kernel.capabilities import (
    CAP_ALL,
    CAP_STRATEGY_CONFIG,
    has_capability,
    has_explicit_capability,
)
from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.strategy.api.routes import (
    Actor,
    RoleCreateBody,
    RoleUpdateBody,
    create_role,
    update_role,
)
from app.strategy.application.roles import UpdateRole
from app.strategy.domain.models import build_role
from app.strategy.domain.role_profile import (
    default_capabilities,
    default_profile,
    resolve_capabilities,
    resolve_trading_enabled,
)
from app.trading.application.orders import (
    CODE_ROLE_TRADING_DISABLED,
    PlaceOrderCommand,
    cancel_order,
    place_order,
)
from app.trading.domain.models import OrderStatus, Position
from app.trading.domain.ports import RoleTradingGate
from tests.identity_fixtures import account_uuid, agent_uuid
from tests.test_mcp_tools_inventory import EXPECTED_TOOL_COUNT
from tests.test_trading_order_flow import FakeMarket, _bind, _quote, _settings, _setup

AGENT_ID = agent_uuid(2)

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)

RESEARCH_CAPS = ("market.read", "account.read", "strategy.read", "strategy.write")
RESEARCH_GATE = RoleTradingGate(
    role="研报挖掘",
    kind="research",
    trading_enabled=False,
    capabilities=RESEARCH_CAPS,
)
TRADING_GATE = RoleTradingGate(
    role="稳健打板手", kind="trading", trading_enabled=True, capabilities=(CAP_ALL,)
)


def _cmd(*, agent_id: UUID = AGENT_ID, side: str = "buy", **overrides) -> PlaceOrderCommand:
    cmd = PlaceOrderCommand(
        code="600000",
        side=side,
        price=Decimal("10.00"),
        qty=100,
        agent_id=agent_id,
        auto_level="L2",
        session_access="full",
        reason="test",
    )
    return replace(cmd, **overrides) if overrides else cmd


def _repo(gate: RoleTradingGate | None):
    repo, _ = _setup()
    _bind(repo, AGENT_ID)
    repo.agent_autoexec[AGENT_ID] = True
    if gate is not None:
        repo.role_gates[AGENT_ID] = gate
    return repo, FakeMarket(replace(_quote(), as_of=NOW, trade_date=TODAY))


# ---------------------------------------------------------------- 用例层硬闸


@pytest.mark.asyncio
async def test_non_trading_role_buy_rejected_even_owner_full():
    """owner full（auto_level=L2 + access=full）也不能让研究角色开仓。"""
    repo, market = _repo(RESEARCH_GATE)

    with pytest.raises(Forbidden) as exc:
        await place_order(repo, market, _settings(), _cmd(), now=NOW)

    assert exc.value.code == CODE_ROLE_TRADING_DISABLED == "role.trading_disabled"
    assert repo.orders == {}  # 拒单不入队
    assert repo.accounts[account_uuid(1)].frozen_cash == Decimal("0.00")  # 没有冻结资金
    assert repo.audits[-1].result == "rejected"
    assert repo.audits[-1].detail["error"] == CODE_ROLE_TRADING_DISABLED
    # 拒单要进事件流，agent 才能被叫醒知道自己被拒
    assert repo.events and repo.events[-1].type == "trading.order_rejected"


@pytest.mark.asyncio
async def test_non_trading_role_sell_allowed_no_naked_position():
    """平仓放行：挡住卖出 = 造裸仓，比「角色不交易」更危险。"""
    repo, market = _repo(RESEARCH_GATE)
    repo.positions[(account_uuid(1), "600000")] = Position(
        account_id=account_uuid(1), code="600000", qty_total=500, qty_available=500
    )

    await place_order(repo, market, _settings(), _cmd(side="sell", qty=200), now=NOW)

    assert repo.positions[(account_uuid(1), "600000")].frozen_qty == 200


@pytest.mark.asyncio
async def test_non_trading_role_cancel_allowed():
    """撤单不经过下单用例，角色闸门管不到也不该管。"""
    repo, market = _repo(RESEARCH_GATE)
    order = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=NOW,
    )
    await cancel_order(repo, _settings(), order.fact["id"], agent_id=AGENT_ID, now=NOW)
    assert next(iter(repo.orders.values())).status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_trading_role_behaviour_unchanged():
    repo, market = _repo(TRADING_GATE)
    result = await place_order(repo, market, _settings(), _cmd(), now=NOW)
    assert result.fact["status"] == "submitted"
    assert repo.accounts[account_uuid(1)].frozen_cash > 0


@pytest.mark.asyncio
async def test_missing_role_row_keeps_legacy_behaviour():
    """角色行缺失（老库/删角色）→ 无闸门，存量 agent 行为不变。"""
    repo, market = _repo(None)
    result = await place_order(repo, market, _settings(), _cmd(), now=NOW)
    assert result.fact["status"] == "submitted"


# ---------------------------------------------------------------- 档案默认值


def test_profile_defaults_and_conflict():
    research = default_profile("research")
    assert research["trading_enabled"] is False
    assert "trading.write" not in research["capabilities"]
    assert research["output_contract"]["deliverable"] == "research_report"

    trading = default_profile("trading")
    assert trading["trading_enabled"] is True
    assert trading["capabilities"] == ["*"]

    # 非交易角色写 trading_enabled=true 是配置自相矛盾：直接 400，不静默改
    with pytest.raises(InvalidArgument) as exc:
        resolve_trading_enabled("research", True)
    assert exc.value.code == "strategy.role.invalid_trading_enabled"


# ---------------------------------------------------------------- 工具全可见（S1）


@pytest.mark.asyncio
async def test_mcp_tools_list_is_full_and_does_not_read_role(monkeypatch):
    """工具全放开（S1）：`tools/list` 直通全量，不再去 `/agent/me` 读角色能力。

    monkeypatch 成「一调就炸」：只要 `list_tools` 还在读身份，这条就会失败。
    """

    async def _boom(*args, **kwargs):
        raise AssertionError("tools/list 不该再读 /agent/me")

    monkeypatch.setattr(mcp_server, "_request", _boom)
    tools = await mcp_server.server.list_tools()
    assert len(tools) == EXPECTED_TOOL_COUNT
    names = {tool.name for tool in tools}
    # 非交易角色以前看不到的，现在都在清单里（执行仍由用例层闸门拦）
    assert {"order_place", "order_cancel", "role_create", "contest_join"} <= names


@pytest.mark.asyncio
async def test_registered_tools_matches_tools_list():
    """admin / 用户作用域工具清单用的全集与 `tools/list` 是同一份。"""
    listed = {tool.name for tool in await mcp_server.server.list_tools()}
    registered = {tool.name for tool in mcp_server.registered_tools()}
    assert listed == registered


# ---------------------------------------------------------------- 能力口径（闸门仍用）


CONFIG_GRANTED = (CAP_ALL, CAP_STRATEGY_CONFIG)


def test_role_capabilities_keep_explicit_config_alongside_star():
    """`*` 压掉其余项，但 `*` 不覆盖的 `strategy.config` 必须保留，否则开了也白开。"""
    assert default_capabilities("trading") == [CAP_ALL]
    assert resolve_capabilities([CAP_ALL, CAP_STRATEGY_CONFIG], "trading") == [
        CAP_ALL,
        CAP_STRATEGY_CONFIG,
    ]
    assert resolve_capabilities([CAP_ALL, "market.read"], "trading") == [CAP_ALL]
    assert resolve_capabilities([CAP_STRATEGY_CONFIG], "research") == [CAP_STRATEGY_CONFIG]
    # 闸门口径不变：`*` 命中 has_capability，但不命中 has_explicit_capability
    assert has_capability((CAP_ALL,), CAP_STRATEGY_CONFIG) is True
    assert has_explicit_capability((CAP_ALL,), CAP_STRATEGY_CONFIG) is False


# ---------------------------------------------------------------- agent 自提权（D1）


OWNER_USER_ID = UUID(int=9001)

AGENT_ACTOR = Actor(
    actor_type="agent",
    actor_id=f"agent:{AGENT_ID}",
    agent_id=AGENT_ID,
    user_id=OWNER_USER_ID,
)


def _agent_role():
    role, _ = build_role(
        name="agent自建角色",
        mandate={
            "max_position_pct": 0.1,
            "max_gross_pct": 0.4,
            "max_daily_loss_pct": 0.02,
            "max_trades_per_day": 5,
        },
        source="agent",
        agent_id=AGENT_ID,
        user_id=OWNER_USER_ID,
    )
    return role


class _FakeRoleRepo:
    """只够 UpdateRole 走到闸门；写操作一旦发生就说明闸门没拦住。"""

    def __init__(self, role):
        self.role = role

    async def get(self, name):
        return self.role if name == self.role.name else None

    async def update(self, current_name, **fields):
        raise AssertionError("agent 改档案应在写库前被拒")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [("capabilities", [CAP_ALL]), ("kind", "research"), ("trading_enabled", False)],
)
async def test_agent_actor_cannot_create_role_with_profile_fields(field, value):
    """agent 用 apikey 建角色时不能自带 capabilities/kind/trading_enabled（提权路径）。"""
    body = RoleCreateBody.model_validate({"name": "自提权角色", field: value})
    with pytest.raises(Forbidden) as exc:
        await create_role(session=None, actor=AGENT_ACTOR, body=body)
    assert exc.value.code == "strategy.role.agent_profile_forbidden"
    assert exc.value.detail["fields"] == [field]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [("capabilities", [CAP_ALL]), ("kind", "research"), ("trading_enabled", False)],
)
async def test_agent_actor_cannot_update_role_profile_via_route(field, value):
    body = RoleUpdateBody.model_validate({field: value})
    with pytest.raises(Forbidden) as exc:
        await update_role(session=None, actor=AGENT_ACTOR, body=body, name="agent自建角色")
    assert exc.value.code == "strategy.role.agent_profile_forbidden"


@pytest.mark.asyncio
async def test_agent_actor_profile_guard_also_holds_in_use_case():
    """用例层再兜一道：绕过路由直接调 UpdateRole 也改不了档案。"""
    role = _agent_role()
    with pytest.raises(Forbidden) as exc:
        await UpdateRole(_FakeRoleRepo(role)).execute(
            role.name,
            kind="research",
            actor_user_id=OWNER_USER_ID,
            actor_agent_id=AGENT_ID,
        )
    assert exc.value.code == "strategy.role.agent_profile_forbidden"


@pytest.mark.asyncio
async def test_agent_actor_can_still_update_non_profile_fields():
    """只禁三项档案字段；改 style 等普通字段不拦（否则 agent 连自己的展示都改不了）。"""
    role = _agent_role()

    class _Repo(_FakeRoleRepo):
        async def update(self, current_name, **fields):
            return role

    result = await UpdateRole(_Repo(role)).execute(
        role.name,
        style="只做主线",
        actor_user_id=OWNER_USER_ID,
        actor_agent_id=AGENT_ID,
    )
    assert result.fact["role"]["name"] == role.name


# ---------------------------------------------------------------- prompt 分支


def _ctx(**overrides) -> WakeContext:
    base = WakeContext(
        agent_id=agent_uuid(7),
        agent_name="研报小助手",
        session_id="run-1",
        origin="market:limit_up",
        access="held",
        mandate={},
        now_text="2026-11-19 10:00:00",
    )
    return replace(base, **overrides)


def test_prompt_for_non_trading_role_does_not_claim_trader():
    prompt = build_prompt(
        _ctx(
            role_kind="research",
            trading_enabled=False,
            capabilities=RESEARCH_CAPS,
            output_contract=default_profile("research")["output_contract"],
        )
    )
    assert "交易 agent" not in prompt
    assert "不参与交易" in prompt
    assert "role.trading_disabled" in prompt
    assert "研究 agent" in prompt


def test_prompt_for_trading_role_unchanged():
    prompt = build_prompt(_ctx(role_kind="trading", trading_enabled=True, capabilities=(CAP_ALL,)))
    assert "交易 agent" in prompt
    assert "order_place" in prompt
