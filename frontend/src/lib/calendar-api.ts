import type { AgentId } from "@/lib/identity-ids";
/**
 * 日历读接口（`GET /api/v1/calendar`）的类型与请求。
 *
 * DTO 由后端 `app/agent/application/calendar.py` 钉死：一天一格，`entries` 是当天的
 * 日记 / 计划 / 日程 / 唤醒；`days` 是连续自然日（**非交易日也返回**，空着不等于没这天）。
 *
 * `pnl` 来自日终权益快照表 `account_equity_daily`（每个交易日 15:40 写）。没有快照的
 * 交易日仍是 `null` + gap `pnl.history_unavailable`：按 `null` 渲染占位，**不能当 0**。
 */
import { apiDelete, apiGet, apiPost } from "@/lib/api";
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
  raw_status?: string | null;
  agent_id: AgentId;
  agent_name: string;
  source: string;
  /**
   * 谁写的：`owner:2`（我留的，可删）、`agent:7`、`agent:7;schedule=...`（节律唤醒）。
   * 老条目可能没有这个字段，按 null 处理。
   */
  created_by: string | null;
  /** 来源正文：日记判断、事项正文、完整计划论点。 */
  body?: string | null;
  details?: {
    reason?: string | null;
    evidence?: string | null;
    triggers?: Record<string, unknown>;
    sizing?: Record<string, unknown>;
    stop?: Record<string, unknown>;
    invalidations?: unknown[];
    result?: string | null;
    outcome?: string | null;
    origin?: string | null;
    event_type?: string | null;
    event_name?: string | null;
    event_summary?: string | null;
  };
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
export function fetchCalendar(from: string, to: string, agentId: AgentId | null) {
  return apiGet<CalendarFact>("/calendar", {
    from,
    to,
    agent_id: agentId,
  });
}

/** 我在日历上给 agent 留一件事（item 127）：到 `due_at` 按 `wake` 决定叫不叫醒它。 */
export interface OwnerCalendarEntryInput {
  title: string;
  body?: string | null;
  /** 必须是 `+08:00` 或 UTC 的 ISO，前端用 `beijingIsoFromLocal()` 生成 */
  due_at: string;
  wake: boolean;
}

export interface OwnerCalendarEntryFact {
  /** 同一条重复提交（同 owner/agent/时点/标题）时为 false，`agenda_id` 仍是那条 */
  created: boolean;
  agenda_id: number;
  title: string;
  body: string | null;
  due_at: string;
  wake: boolean;
  created_by: string;
  /** `pending` / `due` / `done` */
  status: string;
}

export function createOwnerCalendarEntry(
  agentId: AgentId,
  input: OwnerCalendarEntryInput,
) {
  return apiPost<OwnerCalendarEntryFact>(
    `/my/agents/${agentId}/calendar/entries`,
    input,
  );
}

/** 只删我自己留的；agent 自己写的会被后端 403。 */
export function deleteOwnerCalendarEntry(agentId: AgentId, agendaId: number) {
  return apiDelete<{ agenda_id: number; deleted: boolean }>(
    `/my/agents/${agentId}/calendar/entries/${agendaId}`,
  );
}


export interface CalendarPosition {
  code: string; name: string | null; qty: number; cost_price: string;
  close_price: string | null; market_value: string | null;
  unrealized_pnl: string | null; unrealized_pct: number | null;
}
export interface CalendarAccountPortfolio {
  account_id: string; name: string; source: string;
  equity_close: string | null; cash_close: string | null; market_value: string | null;
  pnl: CalendarPnl | null; positions: CalendarPosition[] | null; trades: CalendarTrade[]; gaps: string[];
}
export interface CalendarTrade {
  code: string; name: string | null; side: "buy" | "sell"; qty: number;
  price: string; amount: string; fee: string; cost_amount: string | null;
  realized_pnl: string | null; realized_pct: number | null;
}
export interface CalendarPortfolio {
  date: string; valuation_date: string; accounts: CalendarAccountPortfolio[]; gaps: string[]; source: string;
}
export function fetchCalendarPortfolio(day: string, agentId: AgentId | null) {
  return apiGet<CalendarPortfolio>("/calendar/portfolio", { day, agent_id: agentId });
}
