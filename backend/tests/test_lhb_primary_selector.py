"""共享选主选择器对非有限金额的防御性收口（C 路线第 6 轮评审 P1）。

`abs_net` 旧实现只挡 `InvalidOperation/ValueError`：`Decimal("NaN")` 能构造、
`abs(Decimal("NaN"))` 也返回 NaN 不报错，异常要等到 `select_primary_trade_id`
里元组比较 `key < best_key` 时才炸 `decimal.InvalidOperation`——候选 net_buy
来自上游行/库内值（外部输入），一条 NaN 就让整个读侧折叠抛穿。修复后非有限值
按「不可解析」同款口径归 0；Infinity 不按「无穷大优先」处理，理由与仓库既有
口径一致（scoring / rule_condition / watch 对非有限金额一律判不可用）：A 股净
额不存在真无穷，能出现 ±Inf 只可能是解析污染，按缺值（0）参与比较。

诚实边界：真实上游/库里是否存在 NaN 未核实（本机测试库为空），本文件是防御性
收口的回归锚点，不是对线上数据形态的断言。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.marketdata.domain.lhb_primary import abs_net, select_primary_trade_id


def test_abs_net_maps_non_finite_to_zero() -> None:
    # NaN / ±Infinity 与「不可解析」同口径归 0；正常值不变。
    for dirty in (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity")):
        assert abs_net(dirty) == Decimal(0), f"{dirty!r} 未被挡成 0"
        assert abs_net(str(dirty)) == Decimal(0), f"{str(dirty)!r} 字符串形态未被挡成 0"
    assert abs_net(Decimal(-500)) == Decimal(500)
    assert abs_net("1e3") == Decimal(1000)


def test_nan_candidate_does_not_explode_both_orders() -> None:
    """NaN 混正常值：两种输入序都必须给出同一结果「正常值优先」。

    摘掉 `is_finite()` 守卫时本用例红——`key < best_key` 在 NaN 参与比较时
    抛 decimal.InvalidOperation，而不是折叠出错误的一条。
    """
    with_nan_first = select_primary_trade_id([("A", Decimal("NaN")), ("B", Decimal(1))])
    with_nan_last = select_primary_trade_id([("B", Decimal(1)), ("A", Decimal("NaN"))])
    assert with_nan_first == with_nan_last == "B"


def test_all_non_finite_ties_pick_smallest_trade_id() -> None:
    """NaN 与 NaN（含 Infinity）并列时全部归 0，确定性退回 trade_id 升序。"""
    picked = select_primary_trade_id(
        [("T-B", Decimal("NaN")), ("T-A", "Infinity"), ("T-C", None)]
    )
    assert picked == "T-A"


def test_infinity_treated_as_missing_normal_row_wins() -> None:
    """Infinity 混正常值：不炸，且按「非有限=缺值(0)」判，正常值优先。

    若将来改为「|Infinity| 最大者优先」，本用例会红，需连同 scoring 侧
    非有限口径一起重议——当前口径是统一判不可用。
    """
    picked = select_primary_trade_id([("A", Decimal("Infinity")), ("B", Decimal(500))])
    assert picked == "B"
    # float 形态的 nan/inf（json 解析可产出）同样被挡。
    assert select_primary_trade_id([("A", float("nan")), ("B", 500.0)]) == "B"
    assert select_primary_trade_id([("A", float("inf")), ("B", -500.0)]) == "B"


def test_empty_candidates_still_return_empty_string() -> None:
    assert select_primary_trade_id([]) == ""


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "sNaN"])
def test_string_form_non_finite_from_upstream_cells(bad: str) -> None:
    """上游列以字符串形态给非有限值（`str(value)` 透传路径）时同样不得抛穿。"""
    assert select_primary_trade_id([("A", bad), ("B", "7")]) == "B"
