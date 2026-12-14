"""账户绑定用例（切片 R 批次 1）：授权、默认切换、撤销与默认晋升。

D3 追加：绑户时校验**目标账户**的存量主打法（多户各按各的，不回落默认户）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.time import CN_TZ
from app.trading.application.binding import (
    BindAccount,
    BindAccountPlaybook,
    CreateAccount,
    ListAgentAccounts,
    SetDefaultAccount,
    UnbindAccount,
)
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import CODE_PLAYBOOK, AccountRules
from app.trading.domain.models import Account, AccountBinding
from tests.identity_fixtures import account_uuid, agent_uuid
from tests.test_trading_order_flow import (
    OWNER_PRINCIPAL_ID,
    FakeMarket,
    _bind,
    _settings,
    _setup,
)
from tests.test_trading_order_flow import FakeRepo as OrderFakeRepo


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: dict[int, Account] = {}
        self.bindings: dict[int, AccountBinding] = {}
        self.playbook_keys: dict[int, str] = {}
        self.commits = 0
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    async def playbook_key_by_id(self, playbook_id: int) -> str | None:
        return self.playbook_keys.get(playbook_id)

    async def get_account(self, account_id: int, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_account_for_update(self, account_id: int):
        return self.accounts.get(account_id)

    async def add_account(self, account: Account) -> Account:
        acc = Account(
            id=self._next(),
            principal_id=account.principal_id,
            initial_capital=account.initial_capital,
            cash=account.cash,
            withdrawable_cash=account.withdrawable_cash,
            source=account.source,
        )
        self.accounts[acc.id] = acc
        return acc

    async def list_bindings_by_agent(self, agent_id: int, *, active_only: bool = True):
        rows = [
            b
            for b in self.bindings.values()
            if b.agent_id == agent_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: (not b.is_default, -(b.id or 0)))

    async def list_bindings_by_account(self, account_id: int, *, active_only: bool = True):
        rows = [
            b
            for b in self.bindings.values()
            if b.account_id == account_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: b.id or 0)

    async def get_binding(self, agent_id: int, account_id: int, *, active_only: bool = True):
        for b in self.bindings.values():
            if b.agent_id == agent_id and b.account_id == account_id:
                if active_only and b.revoked_at is not None:
                    return None
                return b
        return None

    async def agent_owner_user_id(self, agent_id: int) -> int | None:
        """假仓储不连 identity 表：归属回填的真库口径见 test_binding_owner_backfill。"""
        return None

    async def add_binding(self, binding: AccountBinding) -> AccountBinding:
        created = AccountBinding(
            id=self._next(),
            agent_id=binding.agent_id,
            account_id=binding.account_id,
            owner_user_id=binding.owner_user_id,
            is_default=binding.is_default,
            source=binding.source,
            created_by=binding.created_by,
        )
        self.bindings[created.id] = created
        return created

    async def save_binding(self, binding: AccountBinding) -> None:
        self.bindings[binding.id] = binding

    async def clear_default_binding(self, agent_id: int, *, except_binding_id=None) -> None:
        for key, b in list(self.bindings.items()):
            if b.agent_id != agent_id or b.revoked_at is not None:
                continue
            if except_binding_id is not None and b.id == except_binding_id:
                continue
            if b.is_default:
                self.bindings[key] = AccountBinding(
                    id=b.id,
                    agent_id=b.agent_id,
                    account_id=b.account_id,
                    owner_user_id=b.owner_user_id,
                    is_default=False,
                    source=b.source,
                    created_by=b.created_by,
                )

    async def commit(self) -> None:
        self.commits += 1


def _account(repo: FakeRepo, account_id: int) -> None:
    repo.accounts[account_id] = Account(
        id=account_id,
        principal_id=7,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        withdrawable_cash=Decimal("100000.00"),
    )


@pytest.mark.asyncio
async def test_first_binding_becomes_default() -> None:
    repo = FakeRepo()
    _account(repo, 1)

    binding, created = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert created is True
    assert binding.is_default is True
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_bind_unknown_account_is_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await BindAccount(FakeRepo()).execute(agent_id=3, account_id=99)
    assert exc.value.code == "account.not_found"


@pytest.mark.asyncio
async def test_second_binding_does_not_steal_default() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    binding, created = await BindAccount(repo).execute(agent_id=3, account_id=2)

    assert created is True
    assert binding.is_default is False
    defaults = [b for b in repo.bindings.values() if b.is_default]
    assert [b.account_id for b in defaults] == [1]


@pytest.mark.asyncio
async def test_bind_same_pair_is_idempotent() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    _, created = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert created is False
    assert len(repo.bindings) == 1


@pytest.mark.asyncio
async def test_set_default_switches_in_one_call() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    binding = await SetDefaultAccount(repo).execute(agent_id=3, account_id=2)

    assert binding.is_default is True
    assert [b.account_id for b in repo.bindings.values() if b.is_default] == [2]


@pytest.mark.asyncio
async def test_unbind_default_promotes_remaining() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    revoked, promoted = await UnbindAccount(repo).execute(agent_id=3, account_id=1)

    assert revoked.revoked_at is not None
    assert promoted == 2
    active = [b for b in repo.bindings.values() if b.revoked_at is None]
    assert [b.account_id for b in active] == [2]
    assert active[0].is_default is True


def _contest_account(repo: FakeRepo, account_id: int) -> None:
    repo.accounts[account_id] = Account(
        id=account_id,
        principal_id=7,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        # 比赛资金只在赛内流转
        withdrawable_cash=Decimal("0.00"),
        source="contest",
        contest_id=5,
    )


@pytest.mark.asyncio
async def test_first_binding_of_contest_account_is_not_default() -> None:
    """item 376：首个绑定自动成默认只对个人账户生效，比赛账户永不占默认位。"""
    repo = FakeRepo()
    _contest_account(repo, 1)

    binding, _ = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert binding.is_default is False


@pytest.mark.asyncio
async def test_bind_rejects_explicit_default_for_contest_account() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _contest_account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    with pytest.raises(Conflict) as exc:
        await BindAccount(repo).execute(agent_id=3, account_id=2, is_default=True)

    assert exc.value.code == "account.contest_not_default"


@pytest.mark.asyncio
async def test_set_default_rejects_contest_account() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _contest_account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    with pytest.raises(Conflict) as exc:
        await SetDefaultAccount(repo).execute(agent_id=3, account_id=2)

    assert exc.value.code == "account.contest_not_default"


@pytest.mark.asyncio
async def test_unbind_default_never_promotes_contest_account() -> None:
    """撤掉个人默认户后，剩的比赛户不会被提升成默认（没有继任者就留空）。"""
    repo = FakeRepo()
    _account(repo, 1)
    _contest_account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    _, promoted = await UnbindAccount(repo).execute(agent_id=3, account_id=1)

    assert promoted is None
    contest = repo.bindings[next(k for k, b in repo.bindings.items() if b.account_id == 2)]
    assert contest.is_default is False


@pytest.mark.asyncio
async def test_unbind_unknown_binding_is_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await UnbindAccount(FakeRepo()).execute(agent_id=3, account_id=42)
    assert exc.value.code == "binding.not_found"


@pytest.mark.asyncio
async def test_list_agent_accounts_joins_account_rows() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    pairs = await ListAgentAccounts(repo).execute(3)

    assert [(b.account_id, a.id) for b, a in pairs] == [(1, 1)]


@pytest.mark.asyncio
async def test_create_account_seeds_cash_and_withdrawable() -> None:
    repo = FakeRepo()

    account = await CreateAccount(repo).execute(
        principal_id=9, initial_capital=Decimal("50000.00")
    )

    assert account.cash == Decimal("50000.00")
    assert account.withdrawable_cash == Decimal("50000.00")
    assert repo.commits == 1


# ------------------------------------------- D3：绑户校验目标账户的存量打法
#
# 口径：账户主打法优先（D2），存量打法越白名单时不会静默回退成 agent 打法，
# 只会在下单时被 `risk.mandate.playbook` 拒掉——等于绑完就废户。所以绑定这一刻
# 就拒绝，并说清是哪一户、哪套打法、怎么修。


def _account_with_playbook(
    repo: FakeRepo,
    account_id: int,
    *,
    playbook_id: int | None,
    allowed: tuple[str, ...],
) -> None:
    repo.accounts[account_id] = Account(
        id=account_id,
        principal_id=7,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        withdrawable_cash=Decimal("100000.00"),
        playbook_id=playbook_id,
        rules=AccountRules(allowed_playbooks=allowed),
    )


@pytest.mark.asyncio
async def test_bind_rejects_stored_playbook_outside_whitelist() -> None:
    """目标账户存量打法不在自己的白名单内 → 绑定被拒，错误信息含账户与打法。"""
    repo = FakeRepo()
    repo.playbook_keys = {7: "daban", 8: "jieli"}
    _account_with_playbook(repo, 1, playbook_id=8, allowed=("daban",))

    with pytest.raises(Forbidden) as exc:
        await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert exc.value.code == CODE_PLAYBOOK
    assert exc.value.detail == {
        "account_id": "1",
        "playbook_id": 8,
        "playbook": "jieli",
        "allowed_playbooks": ["daban"],
    }
    message = str(exc.value)
    assert "1" in message and "jieli" in message and "清空账户打法" in message
    assert repo.bindings == {}
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_bind_rejects_dangling_stored_playbook() -> None:
    """存量打法行已删（悬空 id）同样拒绑——否则绑完第一单就 fail-closed。"""
    repo = FakeRepo()
    repo.playbook_keys = {}
    _account_with_playbook(repo, 1, playbook_id=8, allowed=())

    with pytest.raises(Conflict) as exc:
        await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert exc.value.code == "playbook.not_found"
    assert exc.value.detail["playbook_id"] == 8
    assert repo.bindings == {}


@pytest.mark.asyncio
async def test_bind_validates_target_account_not_default_account() -> None:
    """默认户放行、目标户不放行 → 按**目标户**拒（旧实现只看默认户会误放）。"""
    repo = FakeRepo()
    repo.playbook_keys = {7: "daban", 8: "jieli"}
    _account_with_playbook(repo, 1, playbook_id=7, allowed=("daban",))
    _account_with_playbook(repo, 2, playbook_id=8, allowed=("daban",))
    await BindAccount(repo).execute(agent_id=3, account_id=1)  # 1 成为默认户

    with pytest.raises(Forbidden) as exc:
        await BindAccount(repo).execute(agent_id=3, account_id=2)

    assert exc.value.detail["account_id"] == "2"
    assert exc.value.detail["playbook"] == "jieli"


@pytest.mark.asyncio
async def test_bind_passes_when_target_account_whitelists_its_playbook() -> None:
    """默认户不放行、目标户放行 → 绑成功（证明判定对象是目标户，不是默认户）。"""
    repo = FakeRepo()
    repo.playbook_keys = {7: "daban", 8: "jieli"}
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)  # 1 成为默认户，此时还没设打法
    # 默认户后来设了 daban，且白名单只放行 jieli（若误用默认户判定会拒）
    repo.accounts[1].playbook_id = 7
    repo.accounts[1].rules = AccountRules(allowed_playbooks=("jieli",))
    # 目标户设 jieli，白名单放行 jieli
    repo.accounts[2].playbook_id = 8
    repo.accounts[2].rules = AccountRules(allowed_playbooks=("jieli",))

    binding, created = await BindAccount(repo).execute(agent_id=3, account_id=2)

    assert created is True
    assert binding.account_id == 2


@pytest.mark.asyncio
async def test_bind_skips_account_without_stored_playbook() -> None:
    """账户没设打法（跟着 agent 走）→ 存量校验无事可做，照常绑。"""
    repo = FakeRepo()
    _account_with_playbook(repo, 1, playbook_id=None, allowed=("daban",))

    _, created = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert created is True


@pytest.mark.asyncio
async def test_agent_cannot_rebind_account_it_is_not_bound_to() -> None:
    """D2 回归：agent 只能改自己已绑定的账户，别人家的账户一律 404。"""
    repo = FakeRepo()
    _account(repo, 1)
    repo.playbook_keys = {7: "daban"}

    with pytest.raises(NotFound) as exc:
        await BindAccountPlaybook(repo).execute(account_id=1, playbook_id=7, agent_id=99)

    assert exc.value.code == "account.not_found"


# ------------------------------------ D3：多户下单各按各的（账户 A / B 互不串）
#
# 同一 agent 绑两个账户：A 自设打法 jieli、B 不设（回退 agent 主打法 daban）。
# 下单闸门必须按「这一单落在哪个户」判定，不能拿另一个户（更不是默认户）的规则。


MULTI_NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
MULTI_AGENT = agent_uuid(2)
ACCOUNT_A = account_uuid(1)
ACCOUNT_B = account_uuid(2)


def _multi_account_repo() -> tuple[OrderFakeRepo, FakeMarket]:
    repo, market = _setup()
    repo.accounts[ACCOUNT_B] = Account(
        id=ACCOUNT_B,
        principal_id=OWNER_PRINCIPAL_ID,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        withdrawable_cash=Decimal("100000.00"),
    )
    _bind(repo, MULTI_AGENT, ACCOUNT_A)
    _bind(repo, MULTI_AGENT, ACCOUNT_B, default=False)
    repo.playbook_keys = {7: "daban", 8: "jieli"}
    repo.playbooks[MULTI_AGENT] = "daban"  # agent 主打法
    # A 户：自设 jieli，白名单只放行 jieli
    repo.accounts[ACCOUNT_A].playbook_id = 8
    repo.accounts[ACCOUNT_A].rules = AccountRules(allowed_playbooks=("jieli",))
    # B 户：不设打法 → 回退 agent 主打法 daban；白名单只放行 daban
    repo.accounts[ACCOUNT_B].rules = AccountRules(allowed_playbooks=("daban",))
    return repo, market


async def _buy_on(repo: OrderFakeRepo, market: FakeMarket, account_id):
    return await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=MULTI_AGENT,
            account_id=account_id,
            reason="test",
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=MULTI_NOW,
    )


@pytest.mark.asyncio
async def test_multi_account_orders_use_each_accounts_own_playbook() -> None:
    """A 户按账户打法（jieli）、B 户回退 agent 打法（daban），两单都放行。"""
    repo, market = _multi_account_repo()

    result_a = await _buy_on(repo, market, ACCOUNT_A)
    result_b = await _buy_on(repo, market, ACCOUNT_B)

    assert result_a.fact["status"] == "submitted"
    assert result_b.fact["status"] == "submitted"
    assert {order.account_id for order in repo.orders.values()} == {ACCOUNT_A, ACCOUNT_B}


@pytest.mark.asyncio
async def test_multi_account_gate_rejects_only_the_offending_account() -> None:
    """只收紧 B 户白名单 → A 户照常放行，B 户被拒，detail 里是 B 户的打法。"""
    repo, market = _multi_account_repo()
    repo.accounts[ACCOUNT_B].rules = AccountRules(allowed_playbooks=("jieli",))

    assert (await _buy_on(repo, market, ACCOUNT_A)).fact["status"] == "submitted"
    with pytest.raises(Forbidden) as exc:
        await _buy_on(repo, market, ACCOUNT_B)

    assert exc.value.code == CODE_PLAYBOOK
    assert exc.value.detail["playbook"] == "daban"
