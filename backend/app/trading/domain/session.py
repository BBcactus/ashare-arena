"""交易时段窗口：把「现在什么阶段」翻译成「允许做什么」。

`shared.kernel.time.market_phase()` 只回答阶段（开盘竞价 / 连续竞价 / 收盘竞价…），
本模块回答每个阶段能挂单、能撤单、能撮合、held 单能不能下——所有时段闸门
（下单、撤单、matcher、held）都从这里取判据，避免各处再写一遍 hour/minute 比较。

口径（设计见 `docs/design/auction-matching-research.md` §5）：

- 09:15–09:20 开盘集合竞价：可挂可撤、不撮合；
- 09:20–09:25 开盘集合竞价撤单锁：可挂、不可撤、不撮合；
- 09:25–09:30 开盘价已定：平台「券商暂存」口径，可挂可撤、不撮合（D1=B），
  竞价单在 09:25 由 `SettleOpenAuction` 按真实开盘价一次性撮合；
- 09:30–11:30 / 13:00–14:57 连续竞价：可挂可撤、撮合；
- 11:30–13:00 午间休市：交易所不收申报，平台「收单排队」口径可挂可撤、不撮合，
  13:00 起参与连续竞价（`docs/trading-rules-reference.md` §1）；
- 14:57–15:00 收盘集合竞价：可挂、不可撤、不撮合（本片不做收盘竞价撮合，D6=A）；
- 其余（盘前 / 收盘后）：不可挂、不可撤、不撮合。

`held`（平台唤醒的自主单）与 owner 直接指令（full）**同权挂单**：所有 `can_place=True`
的阶段（含三张开盘竞价窗口、午休收单排队、收盘竞价）都能下；撤单锁
（09:20–09:25 / 14:57–15:00）对所有会话一致，是交易所规则，不是对 held 的限制
（item 478 owner 改判：「不做任何限制，跟人一样，人也会犯错」）。held 的差别只剩
额度（mandate 三档 + 每日自主笔数），不在时段上。

本函数只看墙钟，不看交易日历；节假日/周末由调用方（matcher、下单闸门）
先用 `TradingCalendarPort` 判断——行情和账务都不是「按星期」决定的。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.shared.kernel.time import MarketPhase, market_phase

#: 09:15–09:30：开盘集合竞价全窗口（含 09:25 后的平台暂存段）。
_OPENING_AUCTION_PHASES = frozenset(
    {
        MarketPhase.CALL_AUCTION_OPEN,
        MarketPhase.CALL_AUCTION_LOCKED,
        MarketPhase.AUCTION_SETTLED,
    }
)

#: 连续竞价阶段。
_CONTINUOUS_PHASES = frozenset({MarketPhase.MORNING, MarketPhase.AFTERNOON})

#: 「收单排队」阶段：交易所已停止连续撮合，行情源停在上一段连续竞价的最后成交
#: 时点（东财 f86），平台的行情新鲜度闸门对这些阶段必须放宽（见 `OrderWindow.is_queued`）。
_QUEUED_PHASES = frozenset({MarketPhase.LUNCH_BREAK, MarketPhase.CLOSING_AUCTION})


@dataclass(frozen=True, slots=True)
class OrderWindow:
    """某一时刻的委托窗口。`can_*` 就是各闸门唯一该看的判据。"""

    phase: MarketPhase
    can_place: bool
    #: held 的挂单权（item 478 二期后恒等于 `can_place`：held 与 full 同权下所有可挂时段）；
    #: 保留独立字段是为了「哪天要重新收紧」时只改这一处，不用在调用方散开特判。
    can_place_held: bool
    can_cancel: bool
    can_match: bool
    #: 09:15–09:30：开盘集合竞价窗口（含 09:25–09:30 的券商暂存段）
    opening_auction: bool = False
    #: 09:20–09:25：开盘竞价撤单锁
    open_cancel_locked: bool = False
    #: 14:57–15:00：收盘竞价撤单锁
    close_cancel_locked: bool = False

    @property
    def is_continuous(self) -> bool:
        return self.phase in _CONTINUOUS_PHASES

    @property
    def is_queued(self) -> bool:
        """收单排队阶段（午休 / 收盘竞价占位）：可挂、不撮合、行情停在上一段竞价。

        这些阶段行情源的 `as_of` 必然落后墙钟（午休停在 11:30、收盘竞价停在 14:57），
        行情新鲜度闸门要按 `is_queued` 放宽，否则「收单排队」在真实行情口径下被
        `quote.stale` 全量拒掉（PR #292 评审 P1-1）。
        """
        return self.phase in _QUEUED_PHASES


def order_window(now: datetime) -> OrderWindow:
    """墙钟 → 委托窗口。纯函数，无 IO、不看日历。"""
    phase = market_phase(now)
    match phase:
        case MarketPhase.CALL_AUCTION_OPEN:
            # 可挂可撤：09:15 后的撤单是真实可行的（交易所 09:20 才锁）。
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=True,
                can_match=False,
                opening_auction=True,
            )
        case MarketPhase.CALL_AUCTION_LOCKED:
            # 撤单锁：能挂但撤不掉。挂单权 held 与 full 一样有；撤单锁是交易所规则。
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=False,
                can_match=False,
                opening_auction=True,
                open_cancel_locked=True,
            )
        case MarketPhase.AUCTION_SETTLED:
            # 09:25–09:30：开盘价已定，交易所不接受申报；平台按券商暂存口径
            # 先收下（可挂可撤），09:30 统一转连续竞价（D1=B）。
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=True,
                can_match=False,
                opening_auction=True,
            )
        case MarketPhase.MORNING | MarketPhase.AFTERNOON:
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=True,
                can_match=True,
            )
        case MarketPhase.LUNCH_BREAK:
            # 午间休市：交易所不收申报，平台按「收单排队」口径先收下（可挂可撤），
            # 13:00 起参与连续竞价。撤单是**立即生效**的（改状态、解冻、发事件，
            # matcher 不参与撤单）；「排队」只描述委托要等 13:00 才会被撮合。
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=True,
                can_match=False,
            )
        case MarketPhase.CLOSING_AUCTION:
            # 收盘集合竞价：交易所接受申报、不接受撤单；本片不撮合（D6=A）。
            # 挂单权 held 与 full 一样有；不可撤是交易所规则，对人一样。
            return OrderWindow(
                phase=phase,
                can_place=True,
                can_place_held=True,
                can_cancel=False,
                can_match=False,
                close_cancel_locked=True,
            )
        case _:
            # 盘前 / 收盘后：三个动作全关。
            return OrderWindow(
                phase=phase,
                can_place=False,
                can_place_held=False,
                can_cancel=False,
                can_match=False,
            )
