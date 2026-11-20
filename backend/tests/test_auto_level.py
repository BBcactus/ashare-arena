"""auto_level 关卡（切片：授权档位真正生效）。"""

from __future__ import annotations

import pytest

from app.shared.kernel.errors import Forbidden
from app.trading.domain.auto_level import (
    CODE_NEEDS_CONFIRM,
    CODE_READONLY,
    AutoLevel,
    check_auto_level,
    parse_level,
)


def test_l2_passes_both_sides() -> None:
    check_auto_level("L2", side="buy", confirmed=False)
    check_auto_level("L2", side="sell", confirmed=False)


def test_l0_is_readonly_for_both_sides() -> None:
    with pytest.raises(Forbidden) as exc:
        check_auto_level("L0", side="buy", confirmed=True)
    assert exc.value.code == CODE_READONLY
    with pytest.raises(Forbidden):
        check_auto_level("L0", side="sell", confirmed=True)


def test_l1_needs_confirmation_to_buy_but_always_allows_sell() -> None:
    with pytest.raises(Forbidden) as exc:
        check_auto_level("L1", side="buy", confirmed=False)
    assert exc.value.code == CODE_NEEDS_CONFIRM
    check_auto_level("L1", side="buy", confirmed=True)
    check_auto_level("L1", side="sell", confirmed=False)


def test_unknown_level_falls_back_to_readonly() -> None:
    assert parse_level("L9").value == AutoLevel.L0.value
    assert parse_level(None).value == AutoLevel.L0.value
    with pytest.raises(Forbidden):
        check_auto_level("nonsense", side="buy", confirmed=True)
