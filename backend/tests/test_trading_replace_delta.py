"""改单冻结差额纯函数单测（执行链 S3，design §7.7 风险第 1 行）。"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import (
    buy_frozen_remaining,
    buy_replace_frozen_delta,
    replace_delta,
    sell_replace_frozen_qty_delta,
)


def test_buy_frozen_remaining_endpoints_and_partial() -> None:
    # 100 股 @10.00 预估费 5.01：target(0)=1000+5.01；全部成交=0
    assert buy_frozen_remaining(
        price=Decimal("10.00"), qty=100, est_fee=Decimal("5.01"), filled_qty=0
    ) == Decimal("1005.01")
    assert buy_frozen_remaining(
        price=Decimal("10.00"), qty=100, est_fee=Decimal("5.01"), filled_qty=100
    ) == Decimal("0.00")
    # 部分成交按剩余比例分摊预估费（望远镜法）
    assert buy_frozen_remaining(
        price=Decimal("10.00"), qty=100, est_fee=Decimal("5.00"), filled_qty=40
    ) == Decimal("603.00")
    # 越界 filled 被夹紧
    assert buy_frozen_remaining(
        price=Decimal("10.00"), qty=100, est_fee=Decimal("5.00"), filled_qty=999
    ) == Decimal("0.00")


def test_buy_replace_frozen_delta_up_and_down() -> None:
    # 旧 10.00×1000 费 5.10；新 10.20×800 费 5.08（8160×0.00025=2.04→最低 5；过户 0.0816→0.08）
    old_fee = Decimal("5.10")
    new_fee = Decimal("5.08")
    delta = buy_replace_frozen_delta(
        old_price=Decimal("10.00"),
        old_qty=1000,
        old_filled_qty=0,
        old_est_fee=old_fee,
        new_price=Decimal("10.20"),
        new_qty=800,
        new_est_fee=new_fee,
    )
    assert delta == Decimal("-1840.02")
    assert Decimal("10000.00") + old_fee + delta == Decimal("8160.00") + new_fee

    # 加量加价：差额为正
    up = buy_replace_frozen_delta(
        old_price=Decimal("10.00"),
        old_qty=100,
        old_filled_qty=0,
        old_est_fee=Decimal("5.01"),
        new_price=Decimal("10.20"),
        new_qty=200,
        new_est_fee=Decimal("5.16"),
    )
    assert up == Decimal("1040.15")
    assert Decimal("1005.01") + up == Decimal("2045.16")


def test_buy_replace_frozen_delta_partial_fill_uses_same_filled_qty() -> None:
    # 旧单已成交 400/1000；新旧都用 filled=400 计算剩余冻结
    old_fee = Decimal("5.10")
    new_fee = Decimal("5.08")
    delta = buy_replace_frozen_delta(
        old_price=Decimal("10.00"),
        old_qty=1000,
        old_filled_qty=400,
        old_est_fee=old_fee,
        new_price=Decimal("10.20"),
        new_qty=800,
        new_est_fee=new_fee,
    )
    old_rem = buy_frozen_remaining(
        price=Decimal("10.00"), qty=1000, est_fee=old_fee, filled_qty=400
    )
    new_rem = buy_frozen_remaining(
        price=Decimal("10.20"), qty=800, est_fee=new_fee, filled_qty=400
    )
    assert delta == new_rem - old_rem
    assert old_rem == Decimal("6003.06")
    assert new_rem == Decimal("4082.54")
    assert delta == Decimal("-1920.52")


def test_buy_replace_delta_rounding_matches_telescope() -> None:
    # 0.01 尾巴：旧单冻结与新单冻结都是量化后的结果，差值为 0.00 表示不留尾巴
    for price in ("10.00", "10.01", "10.07"):
        for qty in (100, 300, 700):
            old = buy_frozen_remaining(
                price=Decimal(price), qty=qty, est_fee=Decimal("5.01"), filled_qty=0
            )
            new = buy_frozen_remaining(
                price=Decimal(price), qty=qty, est_fee=Decimal("5.01"), filled_qty=0
            )
            assert old == new
            assert buy_replace_frozen_delta(
                old_price=Decimal(price),
                old_qty=qty,
                old_filled_qty=0,
                old_est_fee=Decimal("5.01"),
                new_price=Decimal(price),
                new_qty=qty,
                new_est_fee=Decimal("5.01"),
            ) == Decimal("0.00")


def test_sell_replace_delta_and_dispatch() -> None:
    assert sell_replace_frozen_qty_delta(
        old_qty=600, old_filled_qty=0, new_qty=800
    ) == 200
    assert sell_replace_frozen_qty_delta(
        old_qty=600, old_filled_qty=200, new_qty=500
    ) == -100
    # 新数量等于已成交：剩余冻结归零
    assert sell_replace_frozen_qty_delta(
        old_qty=600, old_filled_qty=200, new_qty=200
    ) == -400

    assert replace_delta(
        Side.BUY,
        old_price=Decimal("10.00"),
        old_qty=100,
        old_filled_qty=0,
        old_est_fee=Decimal("5.01"),
        new_price=Decimal("10.20"),
        new_qty=200,
        new_est_fee=Decimal("5.16"),
    ) == Decimal("1040.15")
    assert replace_delta(
        Side.SELL,
        old_price=Decimal("10.00"),
        old_qty=100,
        old_filled_qty=0,
        old_est_fee=Decimal("0.00"),
        new_price=Decimal("10.20"),
        new_qty=300,
        new_est_fee=Decimal("0.00"),
    ) == 200


@pytest.mark.parametrize("filled", [0, 1, 50, 99])
def test_buy_frozen_remaining_never_negative(filled: int) -> None:
    assert (
        buy_frozen_remaining(
            price=Decimal("10.00"), qty=100, est_fee=Decimal("5.00"), filled_qty=filled
        )
        >= 0
    )
