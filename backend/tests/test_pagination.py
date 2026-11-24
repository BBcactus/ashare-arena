"""统一分页助手（纯函数，无 IO）。"""

from __future__ import annotations

import pytest

from app.marketdata.infrastructure.eastmoney import _ranking_window
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    attach_pagination,
    page_fact,
    paginate,
    resolve_page_window,
)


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


def test_attach_pagination_syncs_count_to_total():
    """同一响应里 `count` 不许是本页条数、`total` 是总条数（item 142 的口径）。"""
    merged = attach_pagination(
        {"items": [{"code": "600000"}], "count": 1},
        key="items",
        page=2,
        page_size=50,
        total=147,
    )
    assert merged["count"] == merged["pagination"]["total"] == 147
    assert len(merged["items"]) == 1  # 本页条数看 len(items)，不是 count


def test_page_fact_rows_alias_fills_items_and_total():
    """dragon-tiger 回归：用例给 `rows`，信封必须把它同时填进 `items` 且 total 是总条数。

    修前路由按 `items` 取键，`page_fact` 把缺失的键当空列表 → `items=[]`、`total=0`，
    而同一条响应的 `rows` 有 68 条。
    """
    fact = {
        "trade_date": "2026-11-23",
        "count": 68,
        "rows": [{"code": f"{i:06d}"} for i in range(68)],
    }
    merged = page_fact(fact, key="rows", page=1, page_size=50)
    assert len(merged["items"]) == len(merged["rows"]) == 50
    assert merged["count"] == merged["pagination"]["total"] == 68
    assert merged["pagination"]["total_pages"] == 2
    assert merged["trade_date"] == "2026-11-23"  # 其它字段原样保留

    second = page_fact(fact, key="rows", page=2, page_size=50)
    assert len(second["items"]) == len(second["rows"]) == 18
    assert second["pagination"]["page"] == 2


def test_page_fact_single_page_envelope_is_self_consistent():
    """一页装得下时 items/rows/count/total 四个数必须相等（验收口径）。"""
    fact = {"count": 68, "rows": [{"code": f"{i:06d}"} for i in range(68)]}
    merged = page_fact(fact, key="rows", page=1, page_size=200)
    assert (
        len(merged["items"])
        == len(merged["rows"])
        == merged["count"]
        == merged["pagination"]["total"]
        == 68
    )


def test_page_fact_stocks_keeps_legacy_key_as_page_alias():
    """涨停池的旧键 `stocks` 与本页 `items` 同值，前端不用改。"""
    fact = {
        "count": 3,
        "stocks": [{"code": "600000"}, {"code": "600001"}, {"code": "600002"}],
    }
    merged = page_fact(fact, key="stocks", page=1, page_size=2)
    assert merged["items"] == merged["stocks"]
    assert len(merged["stocks"]) == 2
    assert merged["count"] == merged["pagination"]["total"] == 3


def test_page_fact_empty_list_is_really_empty():
    """真的没有数据：items/rows 空、total=0 自洽（不是信封错位）。"""
    merged = page_fact({"count": 0, "rows": []}, key="rows", page=3, page_size=50)
    assert merged["items"] == merged["rows"] == []
    assert merged["count"] == merged["pagination"]["total"] == 0
    assert merged["pagination"]["page"] == 1  # 空结果收敛到第 1 页


def test_page_fact_missing_key_raises():
    """键名写错必须炸掉，不能再静默返回「空列表 + total=0」这种自相矛盾的信封。"""
    with pytest.raises(ValueError, match="items"):
        page_fact({"count": 68, "rows": [{"code": "600000"}]}, key="items")


def test_page_fact_none_list_raises():
    """`rows=None` 是「没拿到」，不是「空列表」；缺数据应在用例层返回 gap。"""
    with pytest.raises(ValueError, match="None"):
        page_fact({"rows": None}, key="rows")


# ---------------------------------------------------- page_fact 必须自报截断（item 145）


def _pool(total: int) -> dict:
    return {
        "trade_date": "2026-11-23",
        "count": total,
        "stocks": [{"code": f"{index:06d}"} for index in range(total)],
    }


def test_page_fact_marks_truncated_when_page_is_partial():
    """只回 50 条却不说还有 97 条，agent 会把「前 50」当全天涨停家数。"""
    merged = page_fact(_pool(147), key="stocks", page=1, page_size=50)
    assert len(merged["items"]) == 50
    assert len(merged["stocks"]) == 50
    assert merged["pagination"]["total"] == 147
    assert merged["count"] == 147
    assert merged["truncated"] is True
    assert "本页 50 条 / 共 147 条" in merged["page_note"]


def test_page_fact_full_page_is_not_truncated():
    merged = page_fact(_pool(147), key="stocks", page=1, page_size=200)
    assert len(merged["items"]) == 147
    assert merged["truncated"] is False
    assert "已返回全部" in merged["page_note"]


def test_page_fact_last_page_still_marks_truncated():
    """最后一页也只有 47/147：`truncated` 的语义是「本页不是全部」，不是「还有下一页」。"""
    merged = page_fact(_pool(147), key="stocks", page=3, page_size=50)
    assert len(merged["items"]) == 47
    assert merged["pagination"]["page"] == 3
    assert merged["pagination"]["total_pages"] == 3
    assert merged["truncated"] is True


# ------------------------------------------- page/page_size 与 limit/offset 的收敛（item 106）


def test_resolve_page_window_canonical_params():
    """规范参数：页码换 offset，越界/超限按 clamp 收敛。"""
    assert resolve_page_window(page=1, page_size=50) == (1, 50, 0)
    assert resolve_page_window(page=3, page_size=20) == (3, 20, 40)
    assert resolve_page_window(page=0, page_size=999) == (1, MAX_PAGE_SIZE, 0)
    assert resolve_page_window() == (1, DEFAULT_PAGE_SIZE, 0)


def test_resolve_page_window_legacy_params():
    """历史 limit/offset 原样透传，页码由 offset 反推（保持老调用行为不变）。"""
    assert resolve_page_window(limit=20, offset=0) == (1, 20, 0)
    assert resolve_page_window(limit=20, offset=40) == (3, 20, 40)
    assert resolve_page_window(offset=7) == (1, DEFAULT_PAGE_SIZE, 7)
    assert resolve_page_window(limit=20) == (1, 20, 0)


def test_resolve_page_window_rejects_mixed_params():
    """两套同时传必须 422：让一套静默胜出，调用方会以为自己传的另一套生效了。"""
    with pytest.raises(InvalidArgument) as caught:
        resolve_page_window(page=2, limit=20)
    assert caught.value.code == "pagination.mixed_params"
    with pytest.raises(InvalidArgument):
        resolve_page_window(page_size=20, offset=40)
