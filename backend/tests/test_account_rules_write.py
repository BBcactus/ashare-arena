"""item 275 S3：账户规则的**写路径**（建户 / 分配 / 角色模板 / 管理端 PATCH）。

读路径（下单门禁）在 S2 的用例里；这里只测「新建账户时规则从哪来」：
显式 > 角色模板 > settings 默认，板块缺省一律 `{main}`（fail-closed）。
管理端 PATCH 用假 container + 假审计直测端点函数，不碰真库。
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import Board
from app.trading.api import admin_account_routes, binding_routes
from app.trading.application.capital import AllocateCapital, OpenPersonalAccount
from app.trading.domain.account_rules import (
    ALL_BOARDS,
    DEFAULT_BOARDS,
    AccountRules,
    build_account_rules,
    update_account_rules,
)
from app.trading.domain.mandate import MandateLimits
from tests.test_capital_pool import FakeRepo, _account

# ---------------------------------------------------------------- 规则工厂


def test_explicit_rules_win_over_template() -> None:
    rules = build_account_rules(
        explicit={
            "max_position_pct": 0.35,
            "allowed_boards": ["main", "gem"],
            "allowed_playbooks": ["trend"],
            "forbidden": ["ST"],
        },
        template={
            "mandate": {"max_position_pct": 0.10, "max_trades_per_day": 8},
            "allowed_playbooks": ["swing"],
            "forbidden": ["次新"],
        },
    )

    assert rules.mandate.max_position_pct == Decimal("0.35")
    assert rules.mandate.max_trades_per_day == 8  # 模板补了没显式给的
    assert rules.allowed_boards == frozenset({Board.MAIN, Board.GEM})
    assert rules.allowed_playbooks == ("trend",)
    assert rules.forbidden == ("ST",)


def test_template_fills_mandate_but_never_boards() -> None:
    """角色模板提供四档 / 打法 / 禁买；板块授权只能显式给，没给就是 `{main}`。"""
    rules = build_account_rules(
        template={
            "mandate": {"max_position_pct": 0.40, "max_gross_pct": 0.80},
            "allowed_playbooks": ["swing"],
            "forbidden": ["ST"],
        }
    )

    assert rules.mandate.max_position_pct == Decimal("0.40")
    assert rules.mandate.max_gross_pct == Decimal("0.80")
    assert rules.mandate.max_daily_loss_pct == Decimal("0.03")  # settings 默认
    assert rules.allowed_boards == DEFAULT_BOARDS
    assert rules.allowed_playbooks == ("swing",)
    assert rules.forbidden == ("ST",)


def test_empty_everything_falls_back_to_settings_and_main_board() -> None:
    rules = build_account_rules()
    assert rules.mandate == MandateLimits()
    assert rules.allowed_boards == frozenset({Board.MAIN})
    assert rules.allowed_playbooks == ()
    assert rules.forbidden == ()


def test_all_boards_keyword_is_expanded() -> None:
    assert build_account_rules(explicit={"allowed_boards": "all"}).allowed_boards == ALL_BOARDS


def test_bad_mandate_becomes_domain_error() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        build_account_rules(explicit={"max_position_pct": 1.5})
    assert excinfo.value.code == "account.bad_mandate"


def test_single_string_playbook_is_rejected() -> None:
    with pytest.raises(InvalidArgument):
        build_account_rules(explicit={"allowed_playbooks": "trend"})


def test_update_only_touches_given_fields() -> None:
    current = AccountRules(
        mandate=MandateLimits(max_position_pct=Decimal("0.40"), max_trades_per_day=9),
        allowed_boards=frozenset({Board.MAIN, Board.GEM}),
        allowed_playbooks=("trend",),
        forbidden=("ST",),
    )

    updated = update_account_rules(current, mandate={"max_trades_per_day": 12})

    assert updated.mandate.max_trades_per_day == 12
    assert updated.mandate.max_position_pct == Decimal("0.40")
    assert updated.allowed_boards == frozenset({Board.MAIN, Board.GEM})
    assert updated.allowed_playbooks == ("trend",)
    assert updated.forbidden == ("ST",)


def test_update_empty_list_explicitly_clears() -> None:
    current = AccountRules(allowed_playbooks=("trend",), forbidden=("ST",))
    updated = update_account_rules(
        current, allowed_playbooks=[], forbidden=[], allowed_boards=[]
    )
    assert updated.allowed_playbooks == ()
    assert updated.forbidden == ()
    assert updated.allowed_boards == frozenset()


# ---------------------------------------------------------------- 建户 / 分配


async def test_open_personal_account_writes_explicit_rules() -> None:
    repo = FakeRepo()
    account, _ = await OpenPersonalAccount(repo).execute(
        principal_id=1,
        name="规则户",
        amount=Decimal(10000),
        rules_spec={
            "mandate": {"max_position_pct": 0.30},
            "allowed_boards": ["main", "gem"],
            "allowed_playbooks": ["trend"],
            "forbidden": ["ST"],
        },
    )

    assert account.rules.mandate.max_position_pct == Decimal("0.30")
    assert account.rules.allowed_boards == frozenset({Board.MAIN, Board.GEM})
    assert account.rules.allowed_playbooks == ("trend",)
    assert account.rules.forbidden == ("ST",)
    assert repo.accounts[account.id].rules == account.rules


async def test_open_personal_account_backfills_from_role_template() -> None:
    repo = FakeRepo()
    account, _ = await OpenPersonalAccount(repo).execute(
        principal_id=1,
        name="模板户",
        amount=Decimal(10000),
        role_template={
            "mandate": {"max_position_pct": 0.40, "max_trades_per_day": 8},
            "allowed_playbooks": ["swing"],
            "forbidden": ["ST"],
        },
    )

    assert account.rules.mandate.max_position_pct == Decimal("0.40")
    assert account.rules.mandate.max_trades_per_day == 8
    assert account.rules.allowed_boards == DEFAULT_BOARDS  # 模板不提供板块
    assert account.rules.allowed_playbooks == ("swing",)


async def test_open_personal_account_without_rules_is_main_board_only() -> None:
    repo = FakeRepo()
    account, _ = await OpenPersonalAccount(repo).execute(
        principal_id=1, name="默认户", amount=Decimal(10000)
    )
    assert account.rules == AccountRules.default()
    assert account.rules.allowed_boards == frozenset({Board.MAIN})


async def test_allocate_can_write_rules() -> None:
    repo = FakeRepo()
    account = _account(repo)

    _, updated = await AllocateCapital(repo).execute(
        principal_id=1,
        account_id=account.id,
        amount=Decimal(1000),
        rules=AccountRules(allowed_boards=ALL_BOARDS),
    )

    assert updated.rules.allowed_boards == ALL_BOARDS


async def test_allocate_without_rules_keeps_existing_rules() -> None:
    """分配不能把管理员放开过的板块重置回建户快照。"""
    repo = FakeRepo()
    account = _account(repo)
    account.rules = AccountRules(allowed_boards=ALL_BOARDS)

    _, updated = await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(1000)
    )

    assert updated.rules.allowed_boards == ALL_BOARDS


def test_account_read_faces_include_rules() -> None:
    """MCP `account_query` 走这两个 payload，规则字段必须只加不改。"""
    from app.trading.api.binding_routes import _account_payload as admin_payload
    from app.trading.application.portfolio import _account_echo, _account_payload

    account = _account(FakeRepo())
    account.rules = AccountRules(allowed_boards=ALL_BOARDS, forbidden=("ST",))
    expected = account.rules.to_payload()

    assert _account_echo(account)["rules"] == expected
    assert admin_payload(account)["rules"] == expected
    assert _account_payload(account, Decimal(0))["rules"] == expected
    # 旧字段不被 rules 挤掉
    assert _account_echo(account)["account_id"] == account.id


# ---------------------------------------------------------------- 管理端 PATCH


class _Container:
    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo

    def repo_scope(self):
        repo = self.repo

        class _Scope:
            async def __aenter__(self):
                return repo

            async def __aexit__(self, *exc_info):
                return False

        return _Scope()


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


def _patch_container(monkeypatch: pytest.MonkeyPatch, repo: FakeRepo) -> list:
    recorded: list = []

    async def fake_audit(session, record):
        recorded.append(record)

    container = _Container(repo)
    repo.session = None  # 审计已被替身接管，session 只用于签名占位
    monkeypatch.setattr(admin_account_routes, "_container", lambda request: container)
    monkeypatch.setattr(admin_account_routes, "audit_record", fake_audit)
    return recorded


async def test_admin_patch_rules_updates_only_given_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = FakeRepo()
    account = _account(repo)
    account.rules = AccountRules(
        mandate=MandateLimits(max_position_pct=Decimal("0.40")),
        allowed_boards=frozenset({Board.MAIN, Board.GEM}),
        allowed_playbooks=("trend",),
        forbidden=("ST",),
    )
    recorded = _patch_container(monkeypatch, repo)
    request = SimpleNamespace()

    body = admin_account_routes.AdminAccountRulesBody(
        max_trades_per_day=12, allowed_boards="all"
    )
    result = await admin_account_routes.admin_update_account_rules(
        request, account.id, body, _admin()
    )

    saved = repo.accounts[account.id]
    assert saved.rules.mandate.max_position_pct == Decimal("0.40")  # 没传，不动
    assert saved.rules.mandate.max_trades_per_day == 12
    assert saved.rules.allowed_boards == ALL_BOARDS
    assert saved.rules.allowed_playbooks == ("trend",)
    assert saved.rules.forbidden == ("ST",)
    assert set(result["data"]["rules"]["allowed_boards"]) == {
        board.value for board in ALL_BOARDS
    }
    assert len(recorded) == 1
    assert recorded[0].action == "admin.account.rules"
    assert recorded[0].detail["after"]["mandate"]["max_trades_per_day"] == "12"
    assert recorded[0].detail["before"]["mandate"]["max_position_pct"] == "0.40"


async def test_admin_patch_rules_rejects_empty_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = FakeRepo()
    account = _account(repo)
    _patch_container(monkeypatch, repo)

    with pytest.raises(InvalidArgument) as excinfo:
        await admin_account_routes.admin_update_account_rules(
            SimpleNamespace(),
            account.id,
            admin_account_routes.AdminAccountRulesBody(),
            _admin(),
        )
    assert excinfo.value.code == "account.no_rules_change"


async def test_owner_patches_personal_account_mandate_and_playbook_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = FakeRepo()
    account = _account(repo)
    account.rules = AccountRules(
        mandate=MandateLimits(max_position_pct=Decimal("0.20")),
        allowed_playbooks=("old",),
    )
    repo.session = SimpleNamespace()
    monkeypatch.setattr(binding_routes, "_container", lambda request: _Container(repo))

    async def owned(_repo, _session, _user, account_id, *, for_update):
        assert for_update
        assert account_id == account.id
        return account

    async def fake_audit(_session, _record):
        return None

    monkeypatch.setattr(binding_routes, "_owned_account", owned)
    monkeypatch.setattr(binding_routes, "audit_record", fake_audit)
    repo.session = SimpleNamespace()
    response = await binding_routes.update_my_account_rules(
        SimpleNamespace(user=SimpleNamespace(id=7)), SimpleNamespace(), account.id,
        binding_routes.MyAccountRulesBody(max_position_pct=Decimal("0.35"), allowed_playbooks=["seal", "relay"]),
    )

    assert response["data"]["rules"]["mandate"]["max_position_pct"] == "0.35"
    assert response["data"]["rules"]["allowed_playbooks"] == ["seal", "relay"]
    assert repo.accounts[account.id].rules.mandate.max_position_pct == Decimal("0.35")


@pytest.mark.parametrize("boards", [["main", "gem", "star", "bse"], []])
async def test_owner_patches_buy_board_permissions(monkeypatch, boards) -> None:
    repo = FakeRepo()
    account = _account(repo)
    repo.session = SimpleNamespace()
    before = account.rules
    monkeypatch.setattr(binding_routes, "_container", lambda request: _Container(repo))
    recorded = []

    async def owned(_repo, _session, _user, account_id, *, for_update):
        assert for_update
        assert account_id == account.id
        return account

    async def audit(_session, record):
        recorded.append(record)

    monkeypatch.setattr(binding_routes, "_owned_account", owned)
    monkeypatch.setattr(binding_routes, "audit_record", audit)
    response = await binding_routes.update_my_account_rules(
        SimpleNamespace(user=SimpleNamespace(id=7)), SimpleNamespace(), account.id,
        binding_routes.MyAccountRulesBody(allowed_boards=boards),
    )

    assert response["data"]["rules"]["allowed_boards"] == boards
    assert account.rules.board_values() == boards
    assert account.rules.mandate == before.mandate
    assert account.rules.allowed_playbooks == before.allowed_playbooks
    assert recorded[0].detail["after"]["allowed_boards"] == boards
