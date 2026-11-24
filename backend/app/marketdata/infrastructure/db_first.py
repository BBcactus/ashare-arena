"""读库优先（DB-first）的统一封装：定格的数据只读库，缺就报缺口，不在请求里现场回源。

为什么要把这段逻辑收成一处（item 117）：
- 行情页是轮询的（排行 3s、指数快照 10s、池子 10s）。「库空 → 回源」在轮询下会变成
  对上游的持续重试，正是 owner 说的「每次打开页面都重新拉一遍」；
- 但「库空」不等于「数据为空」：盘后上游能给的也是同一份终值，缺的只是采集任务那一跑。
  所以库空就抛 `DataUnavailable`，由用例层转成 `gap`，由 `system` 的采集调度补齐；
  **不把缺失当 0，也不在用户请求里替采集任务干活**；
- 只有「本库结构上不可能有」的数据（停牌股当日没有日线、当日日线还没采完）才允许回源，
  这种情况显式传 `fallback_when_empty=True`，并在调用点注释理由。
  （换手率/流通股本曾经也在这条清单里：`securities` 补上 `float_shares` 之后，它已经能在库内算了。）

盘中（数据未定格）一律走实时源：`locked=False` 时直接调 live，不碰库——
盘中那半根日线不是终值，读库会把「当时的价」当收盘价用。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from app.shared.kernel.errors import DataUnavailable, LocalDataMissing

logger = logging.getLogger(__name__)


async def locked_first[T](
    *,
    locked: bool,
    label: str,
    read_db: Callable[[], Awaitable[T]],
    read_live: Callable[[], Awaitable[T]],
    fallback_when_empty: bool = False,
) -> T:
    """`locked` 为真时读库，否则读实时源。

    - 库空 + `fallback_when_empty=False`（默认）：抛 `LocalDataMissing`（`DataUnavailable` 子类），
      上层转 gap；它同时告诉用例「别换备用源」——换源补不出已定格的历史；
    - 库空 + `fallback_when_empty=True`：回源，且**只在库结构上不覆盖该数据时**用。
    """
    if not locked:
        return await read_live()
    try:
        return await read_db()
    except DataUnavailable as exc:
        if not fallback_when_empty:
            logger.warning(
                "%s：库内无数据，按 DB-first 契约返回缺口（不回源，等采集任务补齐）", label
            )
            raise LocalDataMissing(str(exc), code="local_data_missing") from exc
    logger.info("%s：库内无数据，回退实时源（本库结构上不覆盖该数据）", label)
    return await read_live()
