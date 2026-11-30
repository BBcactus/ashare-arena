"""比赛信息可见性（item 375；口径表见 `docs/design/contest-lifecycle.md` §1.7）。

三条口径，**在服务端出口统一执行**（REST 与 MCP 同源，前端不承担隐藏义务）：

1. **自己的**持仓/成交：实时可见。账户读路径按 principal/agent 绑定解析
   （`trading.application.orders.resolve_account`），别人的账户压根查不到，
   这里不需要再拦一次。
2. **别人的**持仓：盘中只给数量，收盘后给明细。理由：盘中能看到别人买了什么，
   就能在同一天跟着买——这是抄作业；数量只暴露仓位轻重，不暴露标的。
3. **排行榜**：盘中照常按实时收益排名，不降级、不延迟。理由：收益率是标量，
   本身不透露持仓结构；延迟排名会让榜单在盘中失去意义（agent 靠它判名次与爆仓线）。

「盘中」= 交易日 09:15–15:00（集合竞价开始到收盘，边界与 `shared/kernel/time.py`
同源）。非交易日、09:15 之前、15:00 之后持仓已经定格，不存在抄作业窗口，直接给明细。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.competition.domain.models import Contest, ContestStatus
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.time import (
    MARKET_CLOSE,
    PRE_MARKET_END,
    market_phase,
    to_cn,
    trade_date_of,
)

#: 「盘中」的起止：集合竞价开始（09:15）到收盘（15:00）。改边界只改
#: `shared/kernel/time.py`，这里只引用，不另立一套。
INTRADAY_START = PRE_MARKET_END
INTRADAY_END = MARKET_CLOSE

#: 赛事已定格的状态：结算完 / 归档 / 取消后持仓不再变化，明细对所有人开放。
_SETTLED_STATUSES = frozenset(
    {ContestStatus.FINISHED, ContestStatus.ARCHIVED, ContestStatus.CANCELLED}
)


@dataclass(frozen=True, slots=True)
class ContestVisibility:
    """此刻「别人能看到的」范围（进 `fact.visibility`，调用方不用自己推）。"""

    #: 他人持仓明细是否可见：True 给代码/数量/成本/市值，False 只给持仓数量。
    others_positions_visible: bool
    #: 判定依据，排障用：`contest.finished` / `market.intraday` / `market.closed`。
    reason: str

    def to_payload(self) -> dict[str, object]:
        return {
            "others_positions_visible": self.others_positions_visible,
            "reason": self.reason,
        }


def is_intraday(now: datetime) -> bool:
    """该时刻是否落在「盘中」（交易日 09:15–15:00，含午休；naive 按上海时间）。"""
    moment = to_cn(now)
    if not is_trading_day(moment.date()):
        return False
    return INTRADAY_START <= moment.timetz().replace(tzinfo=None) < INTRADAY_END


def contest_visibility(contest: Contest, now: datetime) -> ContestVisibility:
    """判定此刻的可见性口径（`now` 可注入，测试用固定时刻）。"""
    moment = to_cn(now)
    phase = contest.phase(trade_date_of(moment))
    if phase in _SETTLED_STATUSES:
        return ContestVisibility(
            others_positions_visible=True, reason=f"contest.{phase.value}"
        )
    if is_intraday(moment):
        return ContestVisibility(
            others_positions_visible=False, reason="market.intraday"
        )
    if not is_trading_day(moment.date()):
        return ContestVisibility(
            others_positions_visible=True, reason="market.non_trading_day"
        )
    # 交易日 15:00 后 / 09:15 前：持仓已定格，直接给明细。reason 带出具体时段，
    # 排障时能区分「收盘后」与「盘前」。
    return ContestVisibility(
        others_positions_visible=True, reason=f"market.{market_phase(moment).value}"
    )


__all__ = ["ContestVisibility", "contest_visibility", "is_intraday"]
