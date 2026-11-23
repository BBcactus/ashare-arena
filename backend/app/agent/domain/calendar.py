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

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum


class CalendarEntryKind(StrEnum):
    """条目类型：前端按它着色分组，也是 `?kind=` 的取值集合。"""

    NOTE = "note"  # 笔记（判断留痕）
    PLAN = "plan"  # 计划（意图）
    AGENDA = "agenda"  # 议程（agent 给自己排的问题）
    WAKE = "wake"  # 唤醒（run_record 或 wake 议程）
    MEMO = "memo"  # 预留：还没有存储来源，先占住枚举值


@dataclass(frozen=True, slots=True)
class CalendarEntry:
    """一天里的一件事。

    `entry_id` 带来源前缀（`note:12` / `plan:...`），因为四张表的 id 各自独立，
    前端要深链到详情页时只认这一份标识。
    """

    kind: CalendarEntryKind
    entry_id: str
    agent_id: int
    agent_name: str
    title: str
    at: datetime
    status: str | None
    source: str  # 来源表名，便于排查与后续扩展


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

    account_id: int
    trade_date: date
    equity_close: Decimal
    net_flow: Decimal  # 正=资金流入，负=流出（trading/domain/equity_daily.py）
