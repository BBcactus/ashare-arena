"""同标的行情一致性：价格与五档必须来自同一时刻（开盘竞价窗口加固）。

2026-12-04 600459 事故发生在 09:26（开盘集合竞价定价冻结段）：触发/撮合从不同
适配器分别取「单只行情」和「五档盘口」，两次请求之间可能换源、换批次，甚至串到
另一只股票。连续竞价里价格每 3 秒变一次，盘口年龄闸门（`book_gap`）还能兜住；
竞价段价格不动，时间戳看起来「都一样新」，错配反而不会被发现。

本模块的判据是**两个行情切片自身的时间戳**：`quote.as_of` 与 `book.ts` 的差值。
竞价窗口内超过阈值就拒绝这次触发/撮合——宁可这一轮不成交，也不能用两次请求拼出
来的价格+盘口定价。

理想态是「同一批响应同时解析价格与五档」（`TencentAdapter.get_depth` 的原始报文
其实两者都有），但交易侧 quote 走 DB 快照优先、五档走独立源，本片不重构取数链路；
时间戳一致性是可落地的最强兜底。理由见 `docs/changelog.md` 2026-12-04 条目。
"""
from __future__ import annotations

from datetime import datetime

from app.shared.kernel.time import is_opening_auction_window
from app.trading.domain.models import BookView


def auction_quote_book_skew_gap(
    *,
    quote_as_of: datetime | None,
    book: BookView | None,
    now: datetime,
    max_skew_seconds: float,
) -> str | None:
    """竞价窗口内 quote 与 book 时间戳偏差过大时返回稳定机器码，否则 None。

    - 非竞价窗口：不约束（连续竞价由 `book_gap` 管盘口年龄）；
    - 缺 book / 缺时间戳：无法证明同一批数据 → 拒绝（fail-closed）；
    - 偏差 > `max_skew_seconds`：拒绝。
    """
    if not is_opening_auction_window(now) or book is None:
        return None
    if quote_as_of is None:
        return "quote.missing"
    if book.ts is None:
        return "book.no_timestamp"
    if abs((quote_as_of - book.ts).total_seconds()) > max_skew_seconds:
        return "quote.book_skew"
    return None
