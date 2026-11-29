"""日历视图的读模型（纯类型，零依赖）。

日历不是新表，是**把已有的时间语义聚合成「一天」**：agenda 排的、note 写的、
plan 动的、wake 跑的。所以这里只有值对象，没有仓储方法。

口径（`docs/frontend-pages.md` §我的 / item 109）：
- note 归到 `created_at` 的北京日期（"哪天写的"）；`as_of` 是"说的哪天的市场"，不进日历；
- agenda 归到 `due_at`（排在哪天做），不是 createdAt；
- plan 归到 `created_at`（何时立下的意图），数据库没有生效区间；
- 一次唤醒只在有产出/失败/人指令时成为一条条目，纯 noop 唤醒是噪声，不进日历。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.agent.domain.agenda_origin import is_owner_origin, scheduled_event_type


class CalendarEntryKind(StrEnum):
    """条目类型：前端按它着色分组，也是 `?kind=` 的取值集合。"""

    NOTE = "note"  # 笔记（判断留痕）
    PLAN = "plan"  # 计划（意图）
    AGENDA = "agenda"  # 议程（agent 给自己排的问题）
    WAKE = "wake"  # 唤醒（run_record 或 wake 议程）
    MEMO = "memo"  # 预留：还没有存储来源，先占住枚举值
    OWNER_AGENDA = "owner_agenda"  # owner 在日历上留给 agent 的事项（item 127）


def agenda_entry_kind(created_by: str) -> CalendarEntryKind:
    """一条 `agenda_item` 在日历上算哪一类（唯一判定，仓储与统计共用）。

    三档只看 `created_by`：
    - `owner:{id}` / `owner:{id};nowake` → 人留的事项，与 agent 自排的分开显示；
    - 带 `;schedule=` → agent 自己声明的节律唤醒；
    - 其余 → agent 自排的普通议程。

    **不认 `agent:` 前缀**：普通议程的 created_by 也是 `agent:{id}`，按前缀判会把
    15 条议程里的 13 条误标成唤醒（item 125 踩过）。
    """
    if is_owner_origin(created_by):
        return CalendarEntryKind.OWNER_AGENDA
    if scheduled_event_type(created_by) is not None:
        return CalendarEntryKind.WAKE
    return CalendarEntryKind.AGENDA


@dataclass(frozen=True, slots=True)
class CalendarEntry:
    """一天里的一件事。

    `entry_id` 带来源前缀（`note:12` / `plan:...`），因为四张表的 id 各自独立，
    前端要深链到详情页时只认这一份标识。
    """

    kind: CalendarEntryKind
    entry_id: str
    agent_id: UUID
    agent_name: str
    title: str
    at: datetime
    status: str | None
    source: str  # 来源表名，便于排查与后续扩展
    #: 原始来源编码（`agent:7` / `owner:2` / `owner:2;nowake`）：前端据此说清「谁留的」
    created_by: str | None = None
    #: 来源正文：笔记判断 / 事项正文 / 完整计划论点
    body: str | None = None
    #: 来源专属详情；只投影可展示字段，不泄露整个数据库行。
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DayStats:
    """一天的数量统计（`days[].stats`）：**全量**，不是当页/当视图的条数。

    `runs` 是当天全部运行账（含 noop），其余按日历条目的口径计数：
    `wakes` = 上日历的唤醒（run_record 过滤后 + 节律唤醒议程），`agenda` = agent
    自排的普通议程。runs 与 wakes 的差就是「没有产出、没上日历的唤醒」。
    """

    runs: int = 0
    notes: int = 0
    plans: int = 0
    agenda: int = 0
    wakes: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "runs": self.runs,
            "notes": self.notes,
            "plans": self.plans,
            "agenda": self.agenda,
            "wakes": self.wakes,
        }


#: 状态枚举 → 中文（日历/详情页展示用；后端只认原始枚举，不在契约里露英文）
_STATUS_LABELS: dict[str, str] = {
    # agenda_item.status
    "pending": "未到期",
    "due": "到点",
    "done": "已完成",
    "dropped": "已放弃",
    # plan.status
    "draft": "草稿",
    "active": "生效中",
    "triggered": "已触发",
    "executed": "已执行",
    "invalidated": "已失效",
    "expired": "已过期",
    # run_record.state
    "running": "进行中",
    "ok": "完成",
    "failed": "失败",
    "timeout": "超时",
    # run_record.outcome（wake.done）
    "acted": "有动作",
    "noop": "空转",
    "blocked": "被阻塞",
}


def status_label(status: str | None) -> str | None:
    """日历条目的状态 → 中文；未登记的取值原样返回（不静默吞掉新枚举）。"""
    if status is None:
        return None
    return _STATUS_LABELS.get(status, status)


@dataclass(frozen=True, slots=True)
class CalendarDay:
    """一个自然日：是否交易日 + 落在这一天的条目。"""

    day: date
    is_trading_day: bool
    estimated: bool  # 超出权威休市表覆盖范围（2027+），只能按工作日预估
    entries: tuple[CalendarEntry, ...]


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """某账户某交易日的收盘权益（`account_equity_daily` 的最小投影）。

    为什么不用 trading 域的 `EquityDaily`：agent 的端口不该 import 另一个领域的模型，
    日历算 pnl 只要权益 + 净出入金两列（`cash_close` 不参与）。
    """

    account_id: UUID
    trade_date: date
    equity_close: Decimal
    net_flow: Decimal  # 正=资金流入，负=流出（trading/domain/equity_daily.py）
