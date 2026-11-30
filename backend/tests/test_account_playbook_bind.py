"""D2 账户级主打法：绑定用例、下单闸门的账户优先/回退、MCP 透传。

钉住五件事：

1. 账户设了 `playbook_id`，下单按**账户**打法校验（不再看 agent 主打法）。
2. 账户没设，回退 agent 主打法（存量行为零变更）。
3. 账户打法被白名单收紧后拒单（**不回退**到 agent 打法——否则收紧形同虚设）。
4. 绑定入口的权限：agent 只能改自己已绑定的账户且打法必须在该账户白名单内；owner 不受绑定限制。
5. MCP `account_playbook_bind` 透传 PUT 到账户绑定的 REST 路由。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.api import mcp_server
from app.agent.listener.prompt import WakeContext, _owner_lines
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from app.trading.application.binding import BindAccountPlaybook
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import CODE_PLAYBOOK, AccountRules
from tests.identity_fixtures import account_uuid, agent_uuid
from tests.test_trading_order_flow import FakeMarket, FakeRepo, _bind, _settings, _setup

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
AGENT_ID = agent_uuid(2)
ACCOUNT_ID = account_uuid(1)


def _buy(agent_id=AGENT_ID) -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal("10.00"),
        qty=100,
        agent_id=agent_id,
        reason="test",
    )


def _repo_with_playbooks() -> tuple[FakeRepo, FakeMarket]:
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    repo.playbook_keys[7] = "daban"
    repo.playbook_keys[8] = "jieli"
    return repo, market


# ---------------------------------------------------------------- 下单闸门


@pytest.mark.asyncio
async def test_gate_uses_account_playbook_over_agent_playbook() -> None:
    """账户打法 jieli 在白名单，agent 打法 daban 不在——按账户走就该放行。"""
    repo, market = _repo_with_playbooks()
    repo.playbooks[AGENT_ID] = "daban"
    repo.accounts[ACCOUNT_ID].playbook_id = 8  # jieli
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("jieli",))

    result = await place_order(repo, market, _settings(), _buy(), now=NOW)

    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_gate_falls_back_to_agent_playbook_when_account_unset() -> None:
    repo, market = _repo_with_playbooks()
    repo.playbooks[AGENT_ID] = "daban"
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("daban",))

    result = await place_order(repo, market, _settings(), _buy(), now=NOW)

    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_gate_rejects_when_account_playbook_outside_tightened_whitelist() -> None:
    """白名单收紧后账户存量打法不在名单内：拒单且**不回退** agent 打法。"""
    repo, market = _repo_with_playbooks()
    repo.playbooks[AGENT_ID] = "daban"
    repo.accounts[ACCOUNT_ID].playbook_id = 8  # jieli
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("daban",))

    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW)

    assert excinfo.value.code == CODE_PLAYBOOK
    assert excinfo.value.detail == {
        "playbook": "jieli",
        "allowed_playbooks": ["daban"],
    }
    assert repo.orders == {}


@pytest.mark.asyncio
async def test_gate_fails_closed_when_account_playbook_was_deleted() -> None:
    """打法被删（悬空 id）时不能悄悄回退 agent 打法。"""
    repo, market = _repo_with_playbooks()
    repo.playbooks[AGENT_ID] = "daban"
    repo.accounts[ACCOUNT_ID].playbook_id = 999
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("daban",))

    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW)

    assert excinfo.value.code == CODE_PLAYBOOK
    assert excinfo.value.detail["playbook"] is None


# ---------------------------------------------------------------- 绑定用例


@pytest.mark.asyncio
async def test_agent_binds_own_account_playbook_and_clears() -> None:
    repo, _ = _repo_with_playbooks()
    config = BindAccountPlaybook(repo)
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("daban", "jieli"))

    account = await config.execute(
        account_id=ACCOUNT_ID, playbook_id=7, agent_id=AGENT_ID
    )
    assert account.playbook_id == 7
    assert repo.accounts[ACCOUNT_ID].playbook_id == 7

    cleared = await config.execute(
        account_id=ACCOUNT_ID, playbook_id=None, agent_id=AGENT_ID
    )
    assert cleared.playbook_id is None


@pytest.mark.asyncio
async def test_agent_cannot_bind_playbook_outside_account_whitelist() -> None:
    repo, _ = _repo_with_playbooks()
    repo.accounts[ACCOUNT_ID].rules = AccountRules(allowed_playbooks=("daban",))

    with pytest.raises(Forbidden) as excinfo:
        await BindAccountPlaybook(repo).execute(
            account_id=ACCOUNT_ID, playbook_id=8, agent_id=AGENT_ID
        )

    assert excinfo.value.code == CODE_PLAYBOOK
    assert excinfo.value.detail["playbook"] == "jieli"
    assert repo.accounts[ACCOUNT_ID].playbook_id is None


@pytest.mark.asyncio
async def test_bind_unknown_playbook_says_not_found() -> None:
    repo, _ = _repo_with_playbooks()

    with pytest.raises(InvalidArgument) as excinfo:
        await BindAccountPlaybook(repo).execute(
            account_id=ACCOUNT_ID, playbook_id=999, agent_id=AGENT_ID
        )

    assert excinfo.value.code == "playbook.not_found"


@pytest.mark.asyncio
async def test_agent_cannot_bind_account_it_is_not_bound_to() -> None:
    repo, _ = _setup()
    repo.playbook_keys[7] = "daban"

    with pytest.raises(NotFound) as excinfo:
        await BindAccountPlaybook(repo).execute(
            account_id=ACCOUNT_ID, playbook_id=7, agent_id=AGENT_ID
        )

    assert excinfo.value.code == "account.not_found"


@pytest.mark.asyncio
async def test_owner_can_bind_account_without_agent_binding() -> None:
    repo, _ = _setup()
    repo.playbook_keys[7] = "daban"

    account = await BindAccountPlaybook(repo).execute(
        account_id=ACCOUNT_ID, playbook_id=7
    )

    assert account.playbook_id == 7


# ---------------------------------------------------------------- prompt 渲染


def _accounts_section() -> str:
    ctx = WakeContext(
        agent_id="7",
        agent_name="研报机",
        session_id="wake:1",
        owner_name="张三",
        accounts={
            "active": 2,
            "limit": 5,
            "list": [
                {
                    "id": "a-1",
                    "name": "主户",
                    "is_default": True,
                    "playbook": {"name": "打板接力", "source": "account"},
                    "rules": {"allowed_boards": ["main"]},
                },
                {
                    "id": "a-2",
                    "name": "小户",
                    "playbook": None,
                    "rules": {"allowed_boards": ["main"]},
                },
            ],
        },
    )
    return _owner_lines(ctx)


def test_prompt_marks_account_playbook_and_fallback() -> None:
    section = _accounts_section()

    assert "#### 主户（account_id=a-1）（默认账户）（打法 打板接力）" in section
    assert "#### 小户（account_id=a-2）（跟随 agent 打法）" in section


# ---------------------------------------------------------------- MCP


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, method: str, path: str, **kwargs) -> dict:
        self.calls.append({"method": method, "path": path, **kwargs})
        return {
            "fact": {"account_id": str(ACCOUNT_ID), "playbook_id": 7},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-11-19T10:00:00+08:00",
        }


@pytest.mark.asyncio
async def test_mcp_account_playbook_bind_passes_through(monkeypatch) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(mcp_server, "_request", recorder)

    result = await mcp_server.account_playbook_bind(ACCOUNT_ID, playbook_id=7)

    assert recorder.calls == [
        {
            "method": "PUT",
            "path": f"/api/v1/agent/accounts/{ACCOUNT_ID}/playbook",
            "json": {"playbook_id": 7},
        }
    ]
    assert result["gap"] is None
    assert result["fact"]["playbook_id"] == 7


@pytest.mark.asyncio
async def test_mcp_account_playbook_bind_clear_sends_clear(monkeypatch) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(mcp_server, "_request", recorder)

    await mcp_server.account_playbook_bind(ACCOUNT_ID, clear=True)

    assert recorder.calls[-1]["json"] == {"clear": True}
