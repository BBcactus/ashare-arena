"""日历用例：把区间内的条目按**北京日期**分桶，交易日由休市表纯函数给出。

为什么是「读聚合」而不是新表：日历要回答的「这天发生了什么」全都已存在于
agenda_item / note / plan / run_record 里，只是各自的时间字段语义不同
（排的时间 / 写的时间 / 立意图的时间 / 被唤醒的时间）。这里统一到自然日后，
前端只认一份 `CalendarDay`。

盈亏（`pnl`）来自**日终权益快照** `account_equity_daily`（`trading/application/
equity_daily.py` 每交易日 15:40 写）。两种口径都给（owner 拍板）：
- `amount_net` / `pct_net`：含出入金，`今日权益 − 上一交易日权益`
- `amount_ex_flow` / `pct_ex_flow`：剔除出入金，再减 `net_flow`
百分比分母是**上一交易日聚合权益**（ratio，0.0123 = 1.23%），分母 <= 0 时为 `null`。

**没有快照的交易日一律 `null` + gap，不编数**：历史补不出来就是补不出来。
`pnl` 按交易日给（非交易日没有收盘价）；账户是「这些 agent 当前有效绑定的账户之和」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.agent.domain.calendar import (
    CalendarEntry,
    DayStats,
    EquityPoint,
    status_label,
)
from app.agent.domain.ports import CalendarEquityPort, CalendarRepositoryPort
from app.marketdata.domain.trading_days import day_flags, previous_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import combine_cn, now_cn, to_beijing_iso, to_cn, trade_date_of
from app.trading.domain.equity_daily import pnl_measures

#: 一次最多看两个月：月视图翻页够用，再大就是「导全量历史」的另一个需求。
MAX_CALENDAR_DAYS = 62

#: 机器可读的缺口码（前端按码出占位文案，不解析中文）。
PNL_HISTORY_GAP = "pnl.history_unavailable"
PNL_NO_ACCOUNT_GAP = "pnl.account_unbound"
HOLIDAY_NAME_GAP = "holiday.name_unavailable"
CALENDAR_ESTIMATED_GAP = "trading_calendar.estimated"

PNL_SOURCE = "account_equity_daily"

EVIDENCE = (
    "agenda_item.due_at / note.created_at / plan.created_at / plan.expiry / "
    "run_record.started_at 按北京日期聚合；"
    "stats 为当日全量计数（runs=全部运行账，wakes=上日历的唤醒，agenda=agent 自排议程，"
    "按 agenda_item.created_by 的 `;schedule=` 后缀区分）；"
    "交易日=holidays.json（工作日排除休市日）；"
    "盈亏=account_equity_daily（收盘权益按当日行情重估）"
)


def entry_item(entry: CalendarEntry) -> dict[str, Any]:
    """一条日历条目：字段与 spec 的 `entries[]` 逐字对齐。"""
    return {
        "kind": entry.kind.value,
        "id": entry.entry_id,
        "title": entry.title,
        "at": to_beijing_iso(entry.at),
        # 契约里 status 是给人看的：后端认原始枚举，展示一律中文
        "status": status_label(entry.status),
        "raw_status": entry.status,
        "agent_id": entry.agent_id,
        "agent_name": entry.agent_name,
        "source": entry.source,
        # 来源编码：`owner:2` 是人在日历上留的，`agent:7` 是它自己排的（item 127）
        "created_by": entry.created_by,
        "body": entry.body,
        "details": entry.details,
    }


def pnl_payload(prev_equity: Decimal, equity_close: Decimal, net_flow: Decimal) -> dict[str, Any]:
    """一天的两个口径。金额→字符串（`api-contract` §4），比例→float ratio 或 null。"""
    measures = pnl_measures(prev_equity, equity_close, net_flow)
    return {
        "amount_net": str(measures.amount_net),
        "pct_net": None if measures.pct_net is None else float(measures.pct_net),
        "amount_ex_flow": str(measures.amount_ex_flow),
        "pct_ex_flow": None if measures.pct_ex_flow is None else float(measures.pct_ex_flow),
        "source": PNL_SOURCE,
        "gaps": [],
    }


@dataclass(slots=True)
class GetCalendar:
    """`GET /calendar`：跨 agent 并集，按天分桶。

    agent 归属检查在 api 层（先 `GetMyAgent` 钉 owner），这里只负责聚合——
    用例拿不到「谁是当前用户」，也就不该在这里做权限判断。
    `equity` 可选：不传就是「pnl 恒 null + gap」（切片 1 的退化形态，测试用）。
    """

    calendar: CalendarRepositoryPort
    equity: CalendarEquityPort | None = None

    async def execute(
        self, agent_ids: list[UUID], *, start: date, end: date
    ) -> ToolResult:
        if end < start:
            raise InvalidArgument("to 不能早于 from")
        span = (end - start).days + 1
        if span > MAX_CALENDAR_DAYS:
            raise InvalidArgument(f"区间最多 {MAX_CALENDAR_DAYS} 天（本次 {span} 天）")

        # 右端开区间：DB 里是 timestamptz，用北京日界切，不能用 date 直接比
        span_start = combine_cn(start, time.min)
        span_end = combine_cn(end + timedelta(days=1), time.min)
        entries = await self.calendar.collect_entries(
            agent_ids=agent_ids, start=span_start, end=span_end
        )
        # 计数单独取：`runs` 要含没上日历的 noop 唤醒，不能从 entries 反推
        stats_by_day = await self.calendar.collect_stats(
            agent_ids=agent_ids, start=span_start, end=span_end
        )

        by_day: dict[date, list[CalendarEntry]] = {}
        for entry in entries:
            by_day.setdefault(to_cn(entry.at).date(), []).append(entry)

        flags = day_flags(start, end)
        pnl_by_day, pnl_gaps = await self._pnl_by_day(agent_ids, flags)
        days: list[dict[str, Any]] = [
            {
                "date": day.isoformat(),
                "is_trading_day": is_trading,
                "estimated": estimated,
                "holiday": None,  # 休市表只有日期没有节日名
                # pnl 与 stats 并列：一个是钱，一个是「做了多少事」，互不改写（契约只加不改）
                "pnl": pnl_by_day.get(day),
                "stats": stats_by_day.get(day, DayStats()).as_dict(),
                "entries": [entry_item(item) for item in by_day.get(day, ())],
            }
            for day, is_trading, estimated in flags
        ]

        gaps = [*pnl_gaps, HOLIDAY_NAME_GAP]
        if any(estimated for _, _, estimated in flags):
            gaps.append(CALENDAR_ESTIMATED_GAP)

        fact = {
            "range": {"from": start.isoformat(), "to": end.isoformat()},
            "days": days,
            "gaps": gaps,
        }
        # 显式构造而不是 `ok(...)`：`ok()` 的 `gap` 会掉进 extra，绕开 ToolResult.ok 判定。
        return ToolResult(
            fact=fact, gap=_gap_text(gaps), evidence=EVIDENCE, as_of=now_cn()
        )

    async def _pnl_by_day(
        self, agent_ids: list[UUID], flags: list[tuple[date, bool, bool]]
    ) -> tuple[dict[date, dict[str, Any]], list[str]]:
        """有快照的交易日给两种口径，其余留空；返回 (按日的 pnl, 缺口码)。"""
        trading_days = [day for day, is_trading, _ in flags if is_trading]
        if not trading_days:
            return {}, []
        if self.equity is None:
            return {}, [PNL_HISTORY_GAP]

        account_ids = await self.equity.account_ids_of_agents(agent_ids)
        if not account_ids:
            # 名下还没账户（或都解绑了）：不是「历史丢了」，是还没开始，分开报码
            return {}, [PNL_NO_ACCOUNT_GAP]

        # 首日也要比上一交易日，所以往前多取一个交易日的快照
        span_start = previous_trading_day(trading_days[0])
        points = await self.equity.daily_equity(
            account_ids, start=span_start, end=trading_days[-1]
        )
        index = {(point.account_id, point.trade_date): point for point in points}
        openings = await self.equity.account_openings(account_ids) if hasattr(self.equity, "account_openings") else {}

        today = trade_date_of(now_cn())
        pnl_by_day: dict[date, dict[str, Any]] = {}
        missing_history = False
        for day in trading_days:
            prev = previous_trading_day(day)
            closes: dict[UUID, EquityPoint] = {}
            prev_closes: dict[UUID, EquityPoint] = {}
            for account_id in account_ids:
                opened = openings.get(account_id)
                current = index.get((account_id, day))
                # 历史导入的快照比账户元数据更早时，以实际快照为准。
                if current is None and opened is not None and day < opened:
                    continue
                before = index.get((account_id, prev))
                if before is None and opened is not None and prev < opened <= day:
                    before = EquityPoint(account_id=account_id, trade_date=prev, equity_close=Decimal(0), net_flow=Decimal(0))
                if current is None or before is None:
                    break
                closes[account_id] = current
                prev_closes[account_id] = before
            else:
                if not closes:
                    continue
                pnl_by_day[day] = pnl_payload(
                    prev_equity=sum((p.equity_close for p in prev_closes.values()), Decimal(0)),
                    equity_close=sum((p.equity_close for p in closes.values()), Decimal(0)),
                    net_flow=sum((p.net_flow for p in closes.values()), Decimal(0)),
                )
                continue
            # 今天及未来还没收盘，没快照是正常的；过去的交易日缺了才是历史缺口
            if day < today:
                missing_history = True

        return pnl_by_day, [PNL_HISTORY_GAP] if missing_history else []


def _gap_text(gaps: list[str]) -> str:
    """把机器码翻成一句人话（REST 顶层 `gap` 字段用；前端仍以 `fact.gaps` 为准）。"""
    reasons: list[str] = []
    if PNL_HISTORY_GAP in gaps:
        reasons.append("盈亏：部分交易日没有权益快照，那天 pnl 为 null")
    if PNL_NO_ACCOUNT_GAP in gaps:
        reasons.append("盈亏：名下没有可用账户")
    if HOLIDAY_NAME_GAP in gaps:
        reasons.append("节假日：休市表只有日期没有节日名")
    if CALENDAR_ESTIMATED_GAP in gaps:
        reasons.append("交易日：超出权威休市表范围，按工作日预估")
    return "；".join(reasons)
