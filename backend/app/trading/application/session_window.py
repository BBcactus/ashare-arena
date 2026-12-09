"""held 会话（平台唤醒）的下单时段边界（item 129）。

owner 的裁决（2026-11-24）：「交易时段内限量自主：受 mandate + 每日 N 单约束」。
于是 held 的 `order_place` 不再一刀切拒绝，改成**按时段**放行：

| 时段 | held 能否下单 | 理由 |
|---|---|---|
| 连续竞价 09:30–11:30 / 13:00–14:57 | 可（仍过 mandate 三档 + 每日自主笔数 N） | 价格由连续撮合给出，自主决策有意义 |
| 开盘集合竞价 09:15–09:30（含 09:25 后的券商暂存段） | 不可 | 成交价由集合竞价一次性产生，下单即赌开盘价（D2=A） |
| 收盘集合竞价 14:57–15:00 | 不可 | 同上（尾盘定价不确定） |
| 其余（盘前 / 午休 / 收盘后 / 非交易日） | 不可 | 没有可撮合的市场 |

**撤单不在这个闸门里**：held 也可以撤单，但撤单本身受 `order_window` 的撤单锁
（09:20–09:25 / 14:57–15:00）约束，见 `orders.cancel_order`。

这里只管「时段」，不管「额度」——额度（mandate 三档 + 每日自主笔数）在
`orders.place_order` 里按账户 / agent 分别校验，两道闸是并列的，不是二选一。
"""
from __future__ import annotations

from datetime import datetime

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import market_phase, trade_date_of
from app.trading.domain.session import order_window

#: held 在非交易时段下单（含非交易日、盘前盘后、午休）
CODE_HELD_SESSION_FORBIDDEN = "risk.held_session_forbidden"
#: held 在集合竞价（开盘/收盘）下单
CODE_HELD_AUCTION_FORBIDDEN = "risk.held_auction_forbidden"
#: held 当日自主下单笔数达到上限（`agent.max_held_orders_per_day`）
CODE_HELD_QUOTA_EXCEEDED = "risk.held_order_quota_exceeded"


def held_order_blocked_reason(now: datetime) -> tuple[str, str] | None:
    """held 此刻不能下单时返回 (错误码, 人话)；可以下单返回 None。

    纯函数（只读时钟），REST 守卫与用例层都调它，避免两处各写一套时段判断。
    """
    today = trade_date_of(now)
    if not is_trading_day(today):
        return (
            CODE_HELD_SESSION_FORBIDDEN,
            f"{today.isoformat()} 不是交易日，平台唤醒的会话不能下单",
        )
    window = order_window(now)
    if window.can_place_held:
        return None
    if window.opening_auction or window.close_cancel_locked:
        return (
            CODE_HELD_AUCTION_FORBIDDEN,
            (
                "集合竞价时段（09:15–09:30 / 14:57–15:00）价格未定，"
                "平台唤醒的会话不自主下单；连续竞价再下，或等 owner 显式指令"
            ),
        )
    return (
        CODE_HELD_SESSION_FORBIDDEN,
        (
            f"当前 {window.phase.value} 不在连续竞价时段"
            "（09:30–11:30 / 13:00–14:57），平台唤醒的会话不能下单"
        ),
    )


def ensure_held_window(now: datetime) -> None:
    """held 下单入口的时段闸：不通过直接抛 `Forbidden`（平台不授权，scope=platform）。"""
    blocked = held_order_blocked_reason(now)
    if blocked is not None:
        code, message = blocked
        raise Forbidden(
            message,
            code=code,
            detail={"phase": market_phase(now).value, "as_of": now.isoformat()},
        )