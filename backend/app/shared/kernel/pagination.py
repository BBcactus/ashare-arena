"""统一分页：所有列表型工具结果共用同一套分页元数据。

约定（前端 `Pagination` 组件直接消费）：
- `fact.items`：当前页数据（保持原对象的 payload 形态）；
- `fact.pagination`：`{page, page_size, total, total_pages}`，`total` 是**总条数**；
- `fact.truncated`：本页之外还有数据（`true` 时调用方绝不能把 `len(items)` 当总量）；
  与 `minute_get` 的 `fact.truncated` 同一含义，agent 只需认这一个字段；
- `fact.page_note`：一句可读提示（本页 N 条 / 共 M 条），给不看分页结构的调用方兜底；
- 需要兼容旧字段的接口可额外保留原列表键（如 `stocks`），值与本页 `items` 相同；
- `page` 越界时收敛到最后一页，`page_size` 收敛到 `1..MAX_PAGE_SIZE`。

历史坑（2026-11-24，item 145）：`/market/limit-up-pool` 默认 `page_size=50`，
11-23 实际 147 只涨停却只回 50 只且没有截断标记，agent 会直接当成「今天只有 50 只涨停」。
所以 `page_fact` 现在无条件写 `truncated` 与 `page_note`：切片必须自报截断。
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


def _page_note(meta: dict[str, int], returned: int) -> str:
    """一句人/agent 都能读的分页提示，避免只看 `items` 长度就下结论。"""
    head = (
        f"本页 {returned} 条 / 共 {meta['total']} 条"
        f"（第 {meta['page']}/{meta['total_pages']} 页）"
    )
    if returned < meta["total"]:
        return (
            f"{head}；这只是其中一页，不是全部，"
            f"翻页或调大 page_size（上限 {MAX_PAGE_SIZE}）再取。"
        )
    return f"{head}；已返回全部。"


def page_fact(
    fact: dict[str, Any],
    *,
    key: str,
    page: int | None = 1,
    page_size: int | None = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """对工具结果的 `key` 列表做分页，保留其它字段，并让 `key` 与 `items` 同为本页数据。

    返回里必带 `truncated`（本页之外还有数据）与 `page_note`（可读提示）：
    只回一页却不说还有多少，是 agent 把「前 50」当「全部」的根因（item 145）。
    """
    rows = fact.get(key) or []
    paged = paginate(rows, page=page, page_size=page_size)
    meta = paged["pagination"]
    returned = len(paged["items"])
    merged = dict(fact)
    merged[key] = paged["items"]
    merged["items"] = paged["items"]
    merged["pagination"] = meta
    merged["truncated"] = returned < meta["total"]
    merged["page_note"] = _page_note(meta, returned)
    return merged
