/**
 * 日历读接口（`GET /api/v1/calendar`）的类型与请求。
 *
 * DTO 由后端 `app/agent/application/calendar.py` 钉死：一天一格，`entries` 是当天的
 * 日记 / 计划 / 日程 / 唤醒；`days` 是连续自然日（**非交易日也返回**，空着不等于没这天）。
 *
 * `pnl` 来自日终权益快照表 `account_equity_daily`（每个交易日 15:40 写）。没有快照的
 * 交易日仍是 `null` + gap `pnl.history_unavailable`：按 `null` 渲染占位，**不能当 0**。
 */
import { apiGet } from "@/lib/api";
import type { CalendarEntryKind } from "@/lib/labels";

export type { CalendarEntryKind };

/** 一条日历条目：来源表在 `source` 里，`id` 是 `note:12` 这种「表:主键」形式。 */
export interface CalendarEntry {
  kind: CalendarEntryKind;
  id: string;
  title: string;
  /** 北京时间 ISO（`+08:00`） */
  at: string;
  status: string | null;
  agent_id: number;
  agent_name: string;
  source: string;
}

/**
 * 当日盈亏，两种口径都给（owner 定）：含出入金 / 剔除出入金。
 * 金额是 Decimal → JSON 字符串（`docs/standards/api-contract.md` §4）；
 * 百分比是 ratio（0.2 = 20%），分母为上一交易日权益，分母 <= 0 时给 `null`。
 */
export interface CalendarPnl {
  /** 含入金/出金：账上实际变动 = 今日权益 − 上一交易日权益 */
  amount_net: string;
  /** ratio（0.2 = 20%）；上一交易日权益 <= 0 时为 null */
  pct_net: number | null;
  /** 不含入金/出金：再减当日净出入金，只看交易本身 */
  amount_ex_flow: string;
  pct_ex_flow: number | null;
  /** 数据来源表，便于排障 */
  source: string;
  gaps: string[];
}

/** 一天的数量统计：**全量**，不是当页/当视图的条数（item 125）。 */
export interface CalendarDayStats {
  /** 当天全部运行账（含 noop） */
  runs: number;
  /** 当天写的日记 */
  notes: number;
  /** 当天立下/到期的计划 */
  plans: number;
  /** agent 自排的普通议程 */
  agenda: number;
  /** 上日历的唤醒（有产出的 run + 节律唤醒议程） */
  wakes: number;
}

export interface CalendarDay {
  /** 北京日期 `YYYY-MM-DD` */
  date: string;
  is_trading_day: boolean;
  /** 超出权威休市表范围（2027 起按节假日预估）时为 true */
  estimated: boolean;
  /** 节日名；休市表只有日期，本切片恒 `null`（gap `holiday.name_unavailable`） */
  holiday: string | null;
  pnl: CalendarPnl | null;
  /** 全量计数，`runs - wakes` = 没有产出、没上日历的唤醒 */
  stats: CalendarDayStats;
  entries: CalendarEntry[];
}

export interface CalendarFact {
  range: { from: string; to: string };
  days: CalendarDay[];
  /** 机器可读缺口码，例如 `pnl.history_unavailable` */
  gaps: string[];
}

/** 取 `[from, to]`（含两端，≤62 天）的日历；`agentId` 为空 = 我的全部 agent 并集。 */
export function fetchCalendar(from: string, to: string, agentId: number | null) {
  return apiGet<CalendarFact>("/calendar", {
    from,
    to,
    agent_id: agentId,
  });
}
