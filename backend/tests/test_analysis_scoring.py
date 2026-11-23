"""龙头识别打分卡单测（纯函数，不连库）。

覆盖：各档阈值边界、伪龙头打折、主板/ST 过滤、一字板标注、ratio→百分数换算、
缺失值不当 0、身份判定优先级。
"""
from __future__ import annotations

from datetime import time

import pytest

from app.analysis.domain.scoring import (
    ENGINE_VERSION,
    ROLES,
    is_main_board,
    is_st,
    is_uniboard,
    judge_role,
    score_break,
    score_cap,
    score_flow,
    score_height,
    score_row,
    score_rows,
    score_seal,
    score_sector,
    score_time,
    score_turnover,
)


def _row(**overrides):
    base = {
        "code": "600001",
        "name": "测试股",
        "board_count": 3,
        "first_seal": time(9, 31),
        "seal_amount": 2e8,
        "seal_ratio": 0.06,  # 6%
        "float_cap": 50e8,  # 50 亿
        "break_count": 0,
        "turnover_pct": 0.10,  # 10%
        "sector": "AI",
        "main_pct": 0.10,  # 10%
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 板块强度


@pytest.mark.parametrize(
    ("n", "expected"),
    [(11, 22), (10, 18), (8, 18), (7, 14), (5, 14), (4, 9), (3, 9), (2, 4), (1, 2), (0, 2)],
)
def test_score_sector_thresholds(n, expected):
    assert score_sector(n)[0] == expected


# ---------------------------------------------------------------- 封单强度


@pytest.mark.parametrize(
    ("pct", "amount", "expected"),
    [
        (8.0, 0, 20),
        (7.99, 0, 16),
        (5.0, 0, 16),
        (3.0, 0, 12),
        (1.5, 0, 8),
        (1.49, 0, 4),
        (0.0, 0, 4),
        (5.0, 1e8, 18),  # 封单额过亿 +2
        (8.0, 2e8, 20),  # 已满分不再加
        (None, 2e8, 0),  # 缺封单比不给分
    ],
)
def test_score_seal_thresholds(pct, amount, expected):
    assert score_seal(pct, amount)[0] == expected


# ---------------------------------------------------------------- 封板时间


@pytest.mark.parametrize(
    ("first_seal", "expected"),
    [
        (time(9, 30), 15),
        (time(9, 31), 13),
        (time(9, 45), 13),
        (time(9, 46), 11),
        (time(10, 0), 11),
        (time(10, 1), 8),
        (time(10, 30), 8),
        (time(10, 31), 6),
        (time(11, 30), 6),
        (time(11, 31), 4),
        (time(14, 0), 4),
        (time(14, 1), 2),
        (None, 3),
    ],
)
def test_score_time_thresholds(first_seal, expected):
    assert score_time(first_seal)[0] == expected


# ---------------------------------------------------------------- 高度/封板/换手/市值


@pytest.mark.parametrize(
    ("board", "max_board", "expected"),
    [(3, 3, 15), (2, 3, 12), (2, 4, 9), (1, 3, 5), (1, 1, 15)],
)
def test_score_height(board, max_board, expected):
    assert score_height(board, max_board)[0] == expected


@pytest.mark.parametrize(("breaks", "expected"), [(0, 12), (1, 8), (2, 4), (3, 1), (7, 1)])
def test_score_break_thresholds(breaks, expected):
    assert score_break(breaks)[0] == expected


@pytest.mark.parametrize(
    ("turnover", "expected"),
    [
        (3, 8),
        (15, 8),
        (15.01, 6),
        (25, 6),
        (25.01, 3),
        (1, 5),
        (2.99, 5),
        (0.99, 4),
        (0, 4),
        (None, 0),  # 缺失不计分
    ],
)
def test_score_turnover_thresholds(turnover, expected):
    assert score_turnover(turnover)[0] == expected


@pytest.mark.parametrize(
    ("cap_yi", "expected"),
    [
        (20, 8),
        (80, 8),
        (19.99, 6),
        (80.01, 6),
        (150, 6),
        (150.01, 5),
        (300, 5),
        (300.01, 2),
        (10, 6),
        (9.99, 3),
        (None, 0),
    ],
)
def test_score_cap_thresholds(cap_yi, expected):
    cap = None if cap_yi is None else cap_yi * 1e8
    assert score_cap(cap)[0] == expected


# ---------------------------------------------------------------- 资金流


@pytest.mark.parametrize(
    ("pct", "expected"),
    [(25, 3), (20, 3), (10, 6), (5, 4.2), (0.01, 2.1), (0, 0), (-5, 0), (-10, 0), (None, 0)],
)
def test_score_flow_thresholds(pct, expected):
    score, reason = score_flow(pct)
    assert score == pytest.approx(expected)
    if pct is None:
        assert reason is None


# ---------------------------------------------------------------- 身份判定


@pytest.mark.parametrize(
    ("board", "max_board", "sector_n", "seal_pct", "breaks", "expected"),
    [
        (3, 3, 5, 3.0, 0, "真龙"),
        (3, 3, 4, 3.0, 0, "空间板"),
        (3, 3, 5, 2.9, 0, "空间板"),
        (2, 3, 5, 5.0, 0, "卡位"),
        (2, 3, 4, 5.0, 0, "跟风"),
        (1, 3, 5, 5.0, 0, "补涨"),
        (1, 3, 4, 5.0, 0, "观察"),
        (4, 4, 5, 5.0, 2, "伪龙头"),
        (4, 4, 5, 1.0, 0, "伪龙头"),
        (3, 3, 5, 1.5, 0, "空间板"),  # 1.5 不算不稳；但 seal<3 不满足真龙
        (2, 2, 1, 0.5, 0, "空间板"),  # 不足 3 板不判伪龙头
    ],
)
def test_judge_role(board, max_board, sector_n, seal_pct, breaks, expected):
    assert judge_role(board, max_board, sector_n, seal_pct, breaks) == expected
    assert expected in ROLES


# ---------------------------------------------------------------- 过滤与标注


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("600001", True),
        ("000001", True),
        ("300001", False),
        ("688001", False),
        ("830001", False),
        ("430001", False),
        ("920001", False),
        ("999999", False),
        (None, False),
    ],
)
def test_main_board_filter(code, expected):
    assert is_main_board(code) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [("ST测试", True), ("*st测试", True), ("测试ST", True), ("测试", False), (None, False)],
)
def test_st_filter(name, expected):
    assert is_st(name) is expected


def test_uniboard_marking():
    assert is_uniboard(time(9, 25, 45), 0) is True
    assert is_uniboard(time(9, 25, 46), 0) is False
    assert is_uniboard(time(9, 20), 1) is False
    assert is_uniboard(None, 0) is False


# ---------------------------------------------------------------- 行级组装


def test_score_row_full_calculation():
    row = score_row(_row(), max_board=3, sector_n={"AI": 5})
    # sector14 + seal18 + time13 + height15 + break12 + turnover8 + cap8 + flow6
    assert row["score"] == pytest.approx(94.0)
    assert row["role"] == "真龙"
    assert row["seal_pct"] == pytest.approx(0.06)  # 内部按百分数打分 6.0，落库 ratio 0.06
    assert row["turnover"] == pytest.approx(0.10)
    assert row["sector_zt"] == 5
    assert row["engine_version"] == ENGINE_VERSION
    assert set(row["dims"]) == {
        "sector",
        "seal",
        "time",
        "height",
        "break",
        "turnover",
        "cap",
        "flow",
        "lhb",
    }
    assert row["dims"]["seal"] == pytest.approx(18.0)
    assert row["dims"]["flow"] == pytest.approx(6.0)
    assert len(row["reasons"]) >= 8
    assert row["uniboard"] is False


def test_score_row_pseudo_dragon_discount():
    row = score_row(
        _row(board_count=4, break_count=2),
        max_board=4,
        sector_n={"AI": 5},
    )
    assert row["role"] == "伪龙头"
    # 原始 14+18+13+15+4+8+8+6 = 86 → ×0.8 = 68.8
    assert row["score"] == pytest.approx(68.8)
    assert any("伪龙头" in reason for reason in row["reasons"])


def test_score_row_missing_values_not_zero():
    row = score_row(
        _row(seal_ratio=None, seal_amount=None, float_cap=None, turnover_pct=None, main_pct=None),
        max_board=3,
        sector_n={"AI": 5},
    )
    assert row["dims"]["seal"] == 0
    assert row["dims"]["cap"] == 0
    assert row["dims"]["turnover"] == 0
    assert row["dims"]["flow"] == 0
    assert row["seal_pct"] is None
    assert row["turnover"] is None
    assert any("缺失" in reason for reason in row["reasons"])


def test_score_row_uniboard_annotated():
    row = score_row(_row(first_seal=time(9, 25, 0), break_count=0), max_board=3, sector_n={"AI": 5})
    assert row["uniboard"] is True
    assert any("一字板" in reason for reason in row["reasons"])


def test_score_rows_filters_and_sorts():
    rows = [
        _row(code="600001", name="主板A"),
        _row(code="000002", name="主板B", seal_ratio=0.01),  # 封单弱，分低
        _row(code="300001", name="创业板"),  # 过滤
        _row(code="600003", name="ST测试"),  # 过滤
    ]
    scored = score_rows(rows, max_board=3, sector_n={"AI": 5})
    assert [item["code"] for item in scored] == ["600001", "000002"]
    assert scored[0]["score"] > scored[1]["score"]


def test_score_rows_derives_sector_counts_when_not_given():
    rows = [
        _row(code="600001", sector="AI"),
        _row(code="000002", sector="AI"),
        _row(code="600003", sector="机器人"),
    ]
    scored = score_rows(rows, max_board=3)
    by_code = {item["code"]: item for item in scored}
    assert by_code["600001"]["sector_zt"] == 2
    assert by_code["600003"]["sector_zt"] == 1
    assert by_code["600001"]["dims"]["sector"] == 4
