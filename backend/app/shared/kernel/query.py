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

from datetime import date
from typing import Annotated

from fastapi import Depends, Query

from app.shared.kernel.errors import InvalidArgument

CANONICAL_TRADE_DATE_NAME = "trade_date"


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
