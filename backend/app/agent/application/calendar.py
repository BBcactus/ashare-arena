"""日历用例：把区间内的条目按**北京日期**分桶，交易日由休市表纯函数给出。

为什么是「读聚合」而不是新表：日历要回答的「这天发生了什么」全都已存在于
agenda_item / note / plan / run_record 里，只是各自的时间字段语义不同
（排的时间 / 写的时间 / 立意图的时间 / 被唤醒的时间）。这里统一到自然日后，
前端只认一份 `CalendarDay`。

盈亏（`pnl`）本切片恒为 `null`：历史快照表不存在，`capital_account.day_start_equity`
每天 09:20 被覆盖，事后算不出某天的净盈亏。字段名按两种口径先钉死
（含/不含入金）并显式给 gap，**不允许前端把空当 0**。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Any

from app.agent.domain.calendar import CalendarEntry
from app.agent.domain.ports import CalendarRepositoryPort
from app.marketdata.domain.trading_days import day_flags
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import combine_cn, now_cn, to_beijing_iso, to_cn

#: 一次最多看两个月：月视图翻页够用，再大就是「导全量历史」的另一个需求。
MAX_CALENDAR_DAYS = 62

#: 机器可读的缺口码（前端按码出占位文案，不解析中文）。
PNL_HISTORY_GAP = "pnl.history_unavailable"
HOLIDAY_NAME_GAP = "holiday.name_unavailable"
CALENDAR_ESTIMATED_GAP = "trading_calendar.estimated"

EVIDENCE = (
    "agenda_item.due_at / note.created_at / plan.created_at / run_record.started_at "
    "按北京日期聚合；交易日=holidays.json（工作日排除休市日）"
)


def entry_item(entry: CalendarEntry) -> dict[str, Any]:
    """一条日历条目：字段与 spec 的 `entries[]` 逐字对齐。"""
    return {
        "kind": entry.kind.value,
        "id": entry.entry_id,
        "title": entry.title,
        "at": to_beijing_iso(entry.at),
        "status": entry.status,
        "agent_id": entry.agent_id,
        "agent_name": entry.agent_name,
        "source": entry.source,
    }


@dataclass(slots=True)
class GetCalendar:
    """`GET /calendar`：跨 agent 并集，按天分桶。

    agent 归属检查在 api 层（先 `GetMyAgent` 钉 owner），这里只负责聚合——
    用例拿不到「谁是当前用户」，也就不该在这里做权限判断。
    """

    calendar: CalendarRepositoryPort

    async def execute(
        self, agent_ids: list[int], *, start: date, end: date
    ) -> ToolResult:
        if end < start:
            raise InvalidArgument("to 不能早于 from")
        span = (end - start).days + 1
        if span > MAX_CALENDAR_DAYS:
            raise InvalidArgument(f"区间最多 {MAX_CALENDAR_DAYS} 天（本次 {span} 天）")

        entries = await self.calendar.collect_entries(
            agent_ids=agent_ids,
            # 右端开区间：DB 里是 timestamptz，用北京日界切，不能用 date 直接比
            start=combine_cn(start, time.min),
            end=combine_cn(end + timedelta(days=1), time.min),
        )

        by_day: dict[date, list[CalendarEntry]] = {}
        for entry in entries:
            by_day.setdefault(to_cn(entry.at).date(), []).append(entry)

        flags = day_flags(start, end)
        days: list[dict[str, Any]] = [
            {
                "date": day.isoformat(),
                "is_trading_day": is_trading,
                "estimated": estimated,
                "holiday": None,  # 休市表只有日期没有节日名
                "pnl": None,  # 历史快照未落表，见 PNL_HISTORY_GAP
                "entries": [entry_item(item) for item in by_day.get(day, ())],
            }
            for day, is_trading, estimated in flags
        ]

        gaps = [PNL_HISTORY_GAP, HOLIDAY_NAME_GAP]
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


def _gap_text(gaps: list[str]) -> str:
    """把机器码翻成一句人话（REST 顶层 `gap` 字段用；前端仍以 `fact.gaps` 为准）。"""
    reasons = [
        "盈亏：无历史快照表，pnl 一律为 null",
        "节假日：休市表只有日期没有节日名",
    ]
    if CALENDAR_ESTIMATED_GAP in gaps:
        reasons.append("交易日：超出权威休市表范围，按工作日预估")
    return "；".join(reasons)
