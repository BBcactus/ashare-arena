"""账户级交易规则值对象单测（item 275 S1，`docs/design/account-level-config.md` §2.2）。

只测纯领域：板块归一 / 四档默认 / payload。持久化走真库，属于 S2 的契约用例。
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import Board, Side
from app.trading.domain.account_rules import (
    ALL_BOARDS,
    CODE_PLAYBOOK,
    DEFAULT_BOARDS,
    AccountRules,
    check_account_rules,
    normalize_allowed_boards,
)
from app.trading.domain.mandate import MandateLimits
from app.trading.domain.models import Account


def test_none_falls_back_to_main_board() -> None:
    """`None` 是 fail-closed：只放行主板，不放行全板块。"""
    assert normalize_allowed_boards(None) == frozenset({Board.MAIN})


def test_all_expands_to_every_board() -> None:
    assert normalize_allowed_boards("all") == ALL_BOARDS == frozenset(Board)
    assert normalize_allowed_boards("  ALL  ") == ALL_BOARDS  # 容错大小写与空白


def test_list_is_mapped_to_board_enum() -> None:
    boards = normalize_allowed_boards(["main", "gem"])
    assert boards == frozenset({Board.MAIN, Board.GEM})
    # 去重：同一板块写两遍等价
    assert normalize_allowed_boards(["gem", "gem"]) == frozenset({Board.GEM})


def test_empty_list_is_explicit_none() -> None:
    """空数组是「一个板块都不许买」，是显式配置，不补成 {main}。"""
    assert normalize_allowed_boards([]) == frozenset()


def test_bare_board_name_is_rejected() -> None:
    """裸板块名不是允许的形态（只认 "all" 或数组），避免 `"main"` 被误解成全集。"""
    with pytest.raises(InvalidArgument) as excinfo:
        normalize_allowed_boards("main")
    assert excinfo.value.code == "account.bad_boards"


def test_unknown_board_is_rejected() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        normalize_allowed_boards(["main", "nasdaq"])
    assert excinfo.value.code == "account.bad_board"


def test_non_string_element_is_rejected() -> None:
    with pytest.raises(InvalidArgument):
        normalize_allowed_boards(["main", 1])


def test_unsupported_type_is_rejected() -> None:
    with pytest.raises(InvalidArgument):
        normalize_allowed_boards({"main": True})


def test_default_rules_are_settings_defaults() -> None:
    rules = AccountRules.default()
    assert rules.mandate == MandateLimits(
        max_position_pct=Decimal("0.20"),
        max_gross_pct=Decimal("1.00"),
        max_daily_loss_pct=Decimal("0.03"),
        max_trades_per_day=5,
    )
    assert rules.allowed_boards == DEFAULT_BOARDS == frozenset({Board.MAIN})
    assert rules.allowed_playbooks == ()
    assert rules.forbidden == ()


def test_constructor_normalizes_raw_values() -> None:
    """构造口子也收紧：仓储/参数层传原始形态进来，值对象里一次归一。"""
    rules = AccountRules(allowed_boards=["gem", " star "], allowed_playbooks=[" trend ", ""])
    assert rules.allowed_boards == frozenset({Board.GEM, Board.STAR})
    assert rules.allowed_playbooks == ("trend",)
    assert rules.allows_board(Board.GEM)
    assert not rules.allows_board(Board.MAIN)


def test_payload_shape() -> None:
    rules = AccountRules(
        allowed_boards=["star", "main"],
        allowed_playbooks=("trend",),
        forbidden=("ST", "次新"),
    )
    payload = rules.to_payload()
    assert payload == {
        "mandate": {
            "max_position_pct": "0.20",
            "max_gross_pct": "1.00",
            "max_daily_loss_pct": "0.03",
            "max_trades_per_day": "5",
        },
        # 按 Board 声明顺序（main/gem/star/bse），不按入参顺序
        "allowed_boards": ["main", "star"],
        "allowed_playbooks": ["trend"],
        "forbidden": ["ST", "次新"],
    }


def test_mandate_validation_is_reused() -> None:
    """四档校验不重写：非法比例在 `MandateLimits` 处就炸。"""
    with pytest.raises(ValueError):
        AccountRules(mandate=MandateLimits(max_position_pct=Decimal("1.5")))


def test_account_payload_carries_rules() -> None:
    account = Account(id=1, principal_id=1)
    assert account.rules == AccountRules.default()
    assert account.to_payload()["rules"] == AccountRules.default().to_payload()


def test_empty_playbook_whitelist_allows_self_built_and_unbound_orders() -> None:
    """空 allowed_playbooks = 不限：agent 自建打法不用等白名单放开，未绑定打法也能下单。"""
    rules = AccountRules(allowed_boards=ALL_BOARDS, allowed_playbooks=())
    assert check_account_rules(rules, side=Side.BUY, code="600000", playbook=None) is None
    assert (
        check_account_rules(
            rules, side=Side.BUY, code="600000", playbook="brand_new_self_built"
        )
        is None
    )


def test_explicit_playbook_whitelist_still_enforces() -> None:
    """显式配置的白名单仍是硬边界：白名单外的自建打法/未绑定单一律拒。"""
    rules = AccountRules(allowed_boards=ALL_BOARDS, allowed_playbooks=("daban",))
    blocked = check_account_rules(
        rules, side=Side.BUY, code="600000", playbook="brand_new_self_built"
    )
    assert blocked is not None and blocked.code == CODE_PLAYBOOK
    unbound = check_account_rules(rules, side=Side.BUY, code="600000", playbook=None)
    assert unbound is not None and unbound.code == CODE_PLAYBOOK
    assert check_account_rules(rules, side=Side.BUY, code="600000", playbook="daban") is None
