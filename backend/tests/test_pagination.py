"""统一分页助手（纯函数，无 IO）。"""

from __future__ import annotations

from app.marketdata.infrastructure.eastmoney import _ranking_window
from app.shared.kernel.pagination import attach_pagination, paginate


def test_paginate_clamps_page_before_slicing():
    items = list(range(5))
    paged = paginate(items, page=99, page_size=2)
    assert paged["items"] == [4]
    assert paged["pagination"] == {"page": 3, "page_size": 2, "total": 5, "total_pages": 3}


def test_paginate_empty_list_has_one_page():
    paged = paginate([], page=4, page_size=20)
    assert paged["items"] == []
    assert paged["pagination"]["total_pages"] == 1
    assert paged["pagination"]["page"] == 1


def test_attach_pagination_never_reslices():
    fact = {"items": [{"code": "600000"}], "total": 5400}
    merged = attach_pagination(fact, key="items", page=2, page_size=20, total=5400)
    assert len(merged["items"]) == 1  # 本页就是 1 条，不被再切
    assert merged["pagination"] == {
        "page": 2,
        "page_size": 20,
        "total": 5400,
        "total_pages": 270,
    }


def test_attach_pagination_without_total_uses_current_rows():
    merged = attach_pagination({"items": [1, 2, 3]}, key="items", page=1, page_size=20)
    assert merged["pagination"]["total"] == 3
    assert merged["pagination"]["total_pages"] == 1


def test_ranking_window_math():
    assert _ranking_window(1, 20) == (1, 0, 20)
    assert _ranking_window(5, 20) == (1, 80, 20)
    assert _ranking_window(6, 20) == (2, 0, 20)
    assert _ranking_window(6, 30) == (2, 50, 30)  # 跨两块
    assert _ranking_window(1, 100) == (1, 0, 100)
