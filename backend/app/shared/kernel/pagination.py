"""统一分页：所有列表型工具结果共用同一套分页信封。

信封口径（**唯一**，前端 `Pagination` 组件与 agent 的 MCP 工具都按这一份读）：

- `fact.items`：当前页数据，唯一规范列表键；
- `fact.pagination`：`{page, page_size, total, total_pages}`，`total` 是**总条数**；
- `fact.count`：总条数，恒等于 `pagination.total`（本页条数看 `len(items)`，不要用 `count`）；
- `fact.truncated`：本页不是全部（`true` 时调用方绝不能把 `len(items)` 当总量）；
  与 `minute_get` 的 `fact.truncated` 同一含义，agent 只需认这一个字段；
- `fact.complete`：`true` 表示这一页就是全部（与 `truncated` 互为反义，给「全量返回」的
  日期/池类列表一个显式口径；调用方不必靠 `len(items) < total` 自己推）；
- `fact.page_note`：一句可读提示（本页 N 条 / 共 M 条），给不看分页结构的调用方兜底；
- 兼容别名（`stocks` / `rows` / `sectors` / `boards` / `news`）：值与 `items` 相同（同一页），
  供旧前端 / 旧调用继续读；新代码只写 `items`；
- `page` 越界时收敛到最后一页，`page_size` 收敛到 `1..MAX_PAGE_SIZE`。

历史坑（2026-11，item 142）：`/market/dragon-tiger` 的用例返回 `rows`，路由却按 `items`
取列表，`page_fact` 把缺失的键当成空列表 → 响应 `items=[]`、`pagination.total=0`，
而同一条响应的 `rows` 有 68 条。agent 读的是 `items` / `total`，据此以为当天没人上榜。
所以 `page_fact` 现在**对缺失的键直接报错**：空页只能来自真正的空列表，不能来自键名写错。

历史坑（2026-11-24，item 145）：`/market/limit-up-pool` 默认 `page_size=50`，
11-23 实际 147 只涨停却只回 50 只且没有截断标记，agent 会直接当成「今天只有 50 只涨停」。
所以信封无条件带 `truncated` 与 `page_note`：切片必须自报截断。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.shared.kernel.errors import InvalidArgument

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50


def clamp(page: int | None, page_size: int | None) -> tuple[int, int]:
    safe_page = max(1, int(page or 1))
    safe_size = int(page_size or DEFAULT_PAGE_SIZE)
    return safe_page, min(max(safe_size, 1), MAX_PAGE_SIZE)


def resolve_page_window(
    *,
    page: int | None = None,
    page_size: int | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> tuple[int, int, int]:
    """把两套分页入参收敛成 `(page, page_size, offset)`。

    `page` / `page_size` 是规范参数（docs/standards/api-contract.md §2.2）；
    `limit` / `offset` 只给历史端点做过渡兼容。两套**同时**传直接 `InvalidArgument`：
    让其中一套静默胜出，调用方会以为自己传的另一套生效了，排查时极难看出来。

    仓储层仍是 `limit` / `offset`（`OFFSET` 语义），所以这里多返回一个 offset：
    历史调用按 offset 原样透传，规范调用由页码换算。
    """
    legacy = limit is not None or offset is not None
    if legacy and (page is not None or page_size is not None):
        raise InvalidArgument(
            "page/page_size 与 limit/offset 不能同时传",
            code="pagination.mixed_params",
            detail={"page": page, "page_size": page_size, "limit": limit, "offset": offset},
        )
    if legacy:
        safe_size = min(max(int(limit or DEFAULT_PAGE_SIZE), 1), MAX_PAGE_SIZE)
        safe_offset = max(0, int(offset or 0))
        return safe_offset // safe_size + 1, safe_size, safe_offset
    safe_page, safe_size = clamp(page, page_size)
    return safe_page, safe_size, (safe_page - 1) * safe_size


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
    aliases: tuple[str, ...] = ("items",),
) -> dict[str, Any]:
    """列表已经由上游分页：只补分页信封，绝不再二次切片。

    `total` 缺失时退回本页条数（下界），不伪造全量。`count_key` 存在（或需要补）时
    一并收敛成 `pagination.total`，避免同一响应里 `count` 是本页条数、`total` 是总条数。
    `truncated` / `page_note` 与 `page_fact` 同口径：本页不是全部必须自报。
    """
    rows = fact.get(key) or []
    safe_page, safe_size = clamp(page, page_size)
    meta = page_meta(safe_page, safe_size, max(0, total if total is not None else len(rows)))
    merged = dict(fact)
    merged["pagination"] = meta
    for alias in aliases:
        if alias != key:
            merged[alias] = rows
    if count_key:
        merged[count_key] = meta["total"]
    merged["truncated"] = len(rows) < meta["total"]
    merged["complete"] = not merged["truncated"]
    merged["page_note"] = _page_note(meta, len(rows))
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
    - `count` 收敛成总条数，与 `pagination.total` 同值；
    - 无条件写 `truncated`（本页不是全部）与 `page_note`（可读提示）：只回一页却不说
      还有多少，是 agent 把「前 50」当「全部」的根因（item 145）。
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
    meta = paged["pagination"]
    returned = len(paged["items"])
    merged = dict(fact)
    merged[key] = paged["items"]
    for alias in aliases:
        if alias != key:
            merged[alias] = paged["items"]
    merged["pagination"] = meta
    if count_key:
        merged[count_key] = meta["total"]
    merged["truncated"] = returned < meta["total"]
    merged["complete"] = not merged["truncated"]
    merged["page_note"] = _page_note(meta, returned)
    return merged
