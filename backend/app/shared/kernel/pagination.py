"""统一分页：所有列表型工具结果共用同一套分页信封。

信封口径（**唯一**，前端 `Pagination` 组件与 agent 的 MCP 工具都按这一份读）：

- `fact.items`：当前页数据，唯一规范列表键；
- `fact.pagination`：`{page, page_size, total, total_pages}`，`total` 是**总条数**；
- `fact.count`：总条数，恒等于 `pagination.total`（本页条数看 `len(items)`，不要用 `count`）；
- 兼容别名（`stocks` / `rows` / `sectors` / `boards` / `news`）：值与 `items` 相同（同一页），
  供旧前端 / 旧调用继续读；新代码只写 `items`；
- `page` 越界时收敛到最后一页，`page_size` 收敛到 `1..MAX_PAGE_SIZE`。

历史坑（2026-12，item 142）：`/market/dragon-tiger` 的用例返回 `rows`，路由却按 `items`
取列表，`page_fact` 把缺失的键当成空列表 → 响应 `items=[]`、`pagination.total=0`，
而同一条响应的 `rows` 有 68 条。agent 读的是 `items` / `total`，据此以为当天没人上榜。
所以 `page_fact` 现在**对缺失的键直接报错**：空页只能来自真正的空列表，不能来自键名写错。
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
    count_key: str | None = "count",
) -> dict[str, Any]:
    """列表已经由上游分页：只补 `pagination` 元数据，绝不二次切片。

    `total` 缺失时退回本页条数（下界），不伪造全量。`count_key` 存在（或需要补）时
    一并收敛成 `pagination.total`，避免同一响应里 `count` 是本页条数、`total` 是总条数。
    """
    rows = fact.get(key) or []
    safe_page, safe_size = clamp(page, page_size)
    meta = page_meta(safe_page, safe_size, max(0, total if total is not None else len(rows)))
    merged = dict(fact)
    merged["pagination"] = meta
    if count_key:
        merged[count_key] = meta["total"]
    return merged


def page_fact(
    fact: dict[str, Any],
    *,
    key: str,
    page: int | None = 1,
    page_size: int | None = DEFAULT_PAGE_SIZE,
    aliases: tuple[str, ...] = ("items",),
    count_key: str | None = "count",
) -> dict[str, Any]:
    """对工具结果的 `key` 列表做分页，返回唯一信封（`items` + `pagination` + `count`）。

    - `key` **必须存在且是列表**：写错键名直接 `ValueError`，不再静默返回空页；
      真正的空结果传 `[]`，拿不到数据请让用例返回 `gap`，不要用空列表冒充。
    - `key` 与 `aliases` 都指向本页数据（别名只为旧前端兼容，新代码只读 `items`）；
    - `count` 收敛成总条数，与 `pagination.total` 同值。
    """
    if key not in fact:
        raise ValueError(
            f"page_fact: fact 里没有列表键 {key!r}（实际有：{sorted(fact)}）；"
            "键名对不上会让 items 恒空、pagination.total 恒 0，请对齐用例返回的字段名"
        )
    rows = fact[key]
    if rows is None:
        raise ValueError(
            f"page_fact: fact[{key!r}] 是 None；空列表请传 []，缺数据请在用例层返回 gap"
        )
    paged = paginate(rows, page=page, page_size=page_size)
    merged = dict(fact)
    merged[key] = paged["items"]
    for alias in aliases:
        if alias != key:
            merged[alias] = paged["items"]
    merged["pagination"] = paged["pagination"]
    if count_key:
        merged[count_key] = paged["pagination"]["total"]
    return merged
