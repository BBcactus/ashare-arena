"""统一分页：所有列表型工具结果共用同一套分页元数据。

约定（前端 `Pagination` 组件直接消费）：
- `fact.items`：当前页数据（保持原对象的 payload 形态）；
- `fact.pagination`：`{page, page_size, total, total_pages}`；
- 需要兼容旧字段的接口可额外保留原列表键（如 `stocks`），值与本页 `items` 相同；
- `page` 越界时收敛到最后一页，`page_size` 收敛到 `1..max_page_size`。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50


def clamp(page: int | None, page_size: int | None) -> tuple[int, int]:
    safe_page = max(1, int(page or 1))
    safe_size = int(page_size or DEFAULT_PAGE_SIZE)
    return safe_page, min(max(safe_size, 1), MAX_PAGE_SIZE)


def page_meta(page: int, page_size: int, total: int) -> dict[str, int]:
    """分页元数据（唯一口径）：`page` 越界收敛到最后一页，`total_pages` 至少 1。

    已经自己写了 `OFFSET` 的仓储也要用它算 `total_pages`，别在别处另写一份 ceil。
    """
    total_pages = max(1, -(-total // page_size))  # ceil，至少 1 页
    return {
        "page": min(page, total_pages),
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


def paginate(
    items: Sequence[Any],
    *,
    page: int | None = 1,
    page_size: int | None = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """把完整列表切成当前页，返回 `{items, pagination}`（越界页收敛到最后一页）。"""
    safe_page, safe_size = clamp(page, page_size)
    total = len(items)
    meta = page_meta(safe_page, safe_size, total)
    safe_page = meta["page"]
    start = (safe_page - 1) * safe_size
    return {"items": list(items[start : start + safe_size]), "pagination": meta}


def attach_pagination(
    fact: dict[str, Any],
    *,
    key: str,
    page: int | None,
    page_size: int | None,
    total: int | None = None,
) -> dict[str, Any]:
    """列表已经由上游分页：只补 `pagination` 元数据，绝不二次切片。

    `total` 缺失时退回本页条数（下界），不伪造全量。
    """
    rows = fact.get(key) or []
    safe_page, safe_size = clamp(page, page_size)
    meta = page_meta(safe_page, safe_size, max(0, total if total is not None else len(rows)))
    merged = dict(fact)
    merged["pagination"] = meta
    return merged


def page_fact(
    fact: dict[str, Any],
    *,
    key: str,
    page: int | None = 1,
    page_size: int | None = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """对工具结果的 `key` 列表做分页，保留其它字段，并让 `key` 与 `items` 同为本页数据。"""
    rows = fact.get(key) or []
    paged = paginate(rows, page=page, page_size=page_size)
    merged = dict(fact)
    merged[key] = paged["items"]
    merged["items"] = paged["items"]
    merged["pagination"] = paged["pagination"]
    return merged
