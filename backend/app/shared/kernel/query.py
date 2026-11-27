"""查询参数字段的兼容入口（跨域复用）。

为什么需要这一层：`/api/v1/market/**` 历史上把交易日查询参数叫 `date`，
`/api/v1/analysis/**` 叫 `trade_date`。FastAPI 对未知查询参数**静默忽略**，
调用方（前端/agent/用户脚本）传错名字不会报错，只会悄悄拿到默认值——
2026-11-23 的「涨停天梯切不了日期」就是这么来的（`docs/consistency-audit-2026-11-23.md`）。

约定：
- **规范名是 `trade_date`**（与 `docs/glossary.md` 的交易日字段一致）；
- `date` 作为历史别名**继续接收**，不删除；两个都传且值不同 → 422，不猜；
- 新接口只声明 `TradeDateParam`，不要自己再写 `Query(alias=...)`。
"""
from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Annotated, Any

from fastapi import Depends, Query, Request

from app.shared.kernel.errors import InvalidArgument

CANONICAL_TRADE_DATE_NAME = "trade_date"

#: 同一个概念的历史写法 → 规范名。**只在这里维护**：REST 与 MCP 两层共用，
#: 新增别名等于新增一个会被静默接受的入口，别在工具/路由里各写一份。
#:
#: 注意两层的能力不同：MCP 侧 `check_arguments` 会把别名键改写成规范名（真的接受）；
#: REST 侧只能用于「你是不是想写 X」的提示与守门的白名单提示——FastAPI 要接受别名，
#: 路由必须显式声明两个名字（交易日就是这么做的，见 `resolve_trade_date`）。
#: 所以别把别名当成「不用改路由也能收」的通行证。
ARGUMENT_ALIASES: dict[str, str] = {
    "date": CANONICAL_TRADE_DATE_NAME,
    # 板块/事件的分类字段统一叫 `kind`；agent 很自然写成 `type`，按别名接受。
    "type": "kind",
}

#: 只用于「你是不是想写 X」的提示，不自动接受——写错了照样 422，但要能一眼看懂该改成什么。
ARGUMENT_SYNONYMS: dict[str, str] = {
    "day": CANONICAL_TRADE_DATE_NAME,
    "dt": CANONICAL_TRADE_DATE_NAME,
    "trade_day": CANONICAL_TRADE_DATE_NAME,
}


def suggest_argument(
    name: str,
    candidates: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> str | None:
    """给一个写错的参数名找最可能的正确写法（先查别名/同义词，再做近似匹配）。

    `aliases` 是调用方自己的 per-tool 别名表：同名参数在不同工具里含义不同
    （`limit` 对 kline_get 是 `count`，对列表工具是 `page_size`），所以这张表不能
    塞进全局 `ARGUMENT_ALIASES`。查不到时再走 difflib 近似匹配兜底。
    """
    candidates = set(candidates)
    for known in (aliases or {}, ARGUMENT_ALIASES, ARGUMENT_SYNONYMS):
        target = known.get(name)
        if target and target in candidates:
            return target
    matches = difflib.get_close_matches(name, sorted(candidates), n=1, cutoff=0.6)
    return matches[0] if matches else None


def resolve_trade_date(
    trade_date_value: Annotated[
        date | None,
        Query(alias="trade_date", description="交易日 YYYY-MM-DD（规范名）"),
    ] = None,
    date_value: Annotated[
        date | None,
        Query(alias="date", description="交易日 YYYY-MM-DD（历史别名，等同上一个参数）"),
    ] = None,
) -> date | None:
    """同时接收 `trade_date` 与 `date`，返回非空的那个。

    两个都给且不相等时抛 `InvalidArgument`（422）——静默选一个会让「为什么数据不对」
    变成下一次考古题，宁可显式失败。
    """
    if (
        trade_date_value is not None
        and date_value is not None
        and trade_date_value != date_value
    ):
        raise InvalidArgument(
            f"trade_date={trade_date_value} 与 date={date_value} 不一致",
            code="invalid_argument.conflicting_trade_date",
        )
    return trade_date_value if trade_date_value is not None else date_value


TradeDateParam = Annotated[date | None, Depends(resolve_trade_date)]


def _declared_query_names(dependant: Any) -> set[str]:
    """收集路由（含子依赖）声明过的全部查询参数名。

    `depends` 里的参数（如 `TradeDateParam` 展开的两个名字）挂在子
    `Dependant.query_params` 上，必须递归收集，否则会把自己的合法参数判成未知。
    """
    names: set[str] = set()
    stack = [dependant]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        for param in getattr(node, "query_params", ()) or ():
            alias = getattr(param, "alias", None)
            if alias:
                names.add(alias)
        stack.extend(getattr(node, "dependencies", ()) or ())
    return names


def reject_unknown_query_params(request: Request) -> None:
    """路由级依赖：未声明的查询参数直接 422，不让 FastAPI 静默忽略。

    这条守门和 `resolve_trade_date` 是一对：那个负责「同一个参数两个名字都能用」，
    这个负责「第三个名字不能悄悄被丢掉」。历史事故见 `docs/consistency-audit-2026-11-23.md`。
    """
    dependant = getattr(request.scope.get("route"), "dependant", None)
    if dependant is None:  # 非 APIRoute（挂载点/文档页）不管
        return
    allowed = _declared_query_names(dependant)
    unknown = sorted({key for key in request.query_params if key not in allowed})
    if not unknown:
        return
    suggestions = {key: suggest_argument(key, allowed) for key in unknown}
    raise InvalidArgument(
        f"未知查询参数：{', '.join(unknown)}；该接口接受：{', '.join(sorted(allowed))}",
        code="invalid_argument.unknown_query_param",
        detail={
            "unknown": unknown,
            "expected": sorted(allowed),
            "suggest": (
                suggestions[unknown[0]]
                if len(unknown) == 1
                else {key: value for key, value in suggestions.items()}
            ),
        },
    )
