"""held 会话（平台唤醒）的下单时段边界。

owner 的裁决（2026-11-24，item 129）：「交易时段内限量自主：受 mandate + 每日 N 单约束」。
item 478 又两次改判：先放开两段可挂可撤的竞价窗口，再明确「不做任何限制，跟人一样，
人也会犯错，允许犯错」——**held 与 owner 直接指令（full）同权挂单**：凡是
`order_window.can_place=True` 的阶段（连续竞价、09:15–09:20 / 09:20–09:25 /
09:25–09:30 三张开盘竞价窗口、午休收单排队、14:57–15:00 收盘竞价）都能下。
撤单锁（09:20–09:25 / 14:57–15:00）是交易所规则，对所有人一致，不在这里拦。

于是这个模块只剩**非交易时段**这一道：非交易日、盘前、收盘后拒 `risk.held_session_forbidden`。
以前那条 `risk.held_auction_forbidden`（竞价窗口禁 held）随 item 478 二期一起退役。

**撤单不在这个闸门里**：撤单受 `order_window` 的撤单锁约束，见 `orders.cancel_order`。

这里只管「时段」，不管「额度」——额度（mandate 三档 + 每日自主笔数）在
`orders.place_order` 里按账户 / agent 分别校验，两道闸是并列的，不是二选一。
"""
from __future__ import annotations

from datetime import datetime

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import market_phase, trade_date_of
from app.trading.domain.session import order_window

#: held 在非交易时段下单（含非交易日、盘前、收盘后）
CODE_HELD_SESSION_FORBIDDEN = "risk.held_session_forbidden"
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
    return (
        CODE_HELD_SESSION_FORBIDDEN,
        (
            f"当前 {window.phase.value} 不可下单（盘前 09:15 前 / 收盘 15:00 后），"
            "平台唤醒的会话不能下单；09:15–09:30 开盘竞价、连续竞价、"
            "午休收单排队与 14:57–15:00 收盘竞价都可下"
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
