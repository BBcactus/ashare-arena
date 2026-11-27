"""当前市场时段（顶栏 / agent 时间语境）：`GET /api/v1/market/session`。

回答的是「此刻是盘前、集合竞价、早盘、午休、午盘、收盘集合竞价、盘后，还是休市」，
休息日尽量带上节日名（「国庆休市」「劳动节休市」）。判定全部来自纯函数
`marketdata/domain/trading_days.market_session`（`market_phase` + 休市表），
本用例只负责组响应：`now_text` 用北京时间墙钟，并说明判定依据。

**预估年份要报 gap**：2027 起的休市表是预估的（`ESTIMATED_YEARS`），那时段判断本身没问题，
但「这天是不是交易日」是猜的——按项目铁律不把不确定当确定，用 `trading_calendar.estimated`
提示调用方。HTTP 仍是 200（前端/agent 按 gap 判断，不当假数据）。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from app.marketdata.domain.trading_days import is_estimated, market_session
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn, to_cn

#: 休市表是预估的年份：交易日判定只是猜的（与日历详情 gap 同码）
GAP_TRADING_CALENDAR_ESTIMATED = "trading_calendar.estimated"

EVIDENCE = (
    "时段=shared/kernel/time.market_phase（Asia/Shanghai 墙钟，09:15/09:25/09:30/"
    "11:30/13:00/14:57/15:00 边界）；交易日=marketdata/infrastructure/holidays.json"
    "（工作日排除休市日，周末休市）；节日名=holidays.json 的 _names（可选增强）"
)


class GetMarketSession:
    """组装市场时段响应；`clock` 只为测试注入固定时刻，生产默认 `now_cn`。"""

    def __init__(self, clock: Callable[[], datetime] = now_cn) -> None:
        self._clock = clock

    async def execute(self, now: datetime | None = None) -> ToolResult:
        moment = to_cn(now or self._clock())
        session = market_session(moment)
        fact = {
            "now_text": moment.strftime("%Y-%m-%d %H:%M:%S"),
            "session_label": session.label,
            "is_trading_day": session.is_trading_day,
            "holiday": session.holiday,
        }
        gap = (
            GAP_TRADING_CALENDAR_ESTIMATED
            if is_estimated(moment.date())
            else None
        )
        return ToolResult(fact=fact, gap=gap, evidence=EVIDENCE, as_of=moment)
