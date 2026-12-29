import type { AccountId, AgentId } from "@/lib/identity-ids";
/**
 * 竞技（大赛）相关类型：与 `backend/app/competition/` 的 REST 返回一一对应。
 * 金额/比例都以字符串返回（后端 Decimal），比例是 ratio（0.2 = 20%）。
 */

import type { PaginationMeta } from "@/lib/types";

export type ContestStatus =
  | "draft"
  | "published"
  | "applying"
  | "running"
  | "settling"
  | "finished"
  | "archived"
  | "cancelled";
export type ContestDuration =
  | "week_7"
  | "sprint_30"
  | "season_90"
  | "half_180"
  | "annual_365";
export type ContestEligibility = "open" | "approval" | "invite";

export interface ContestParams {
  allow_boards?: "all" | string[];
  forbidden?: string[];
  max_position_pct?: number;
  max_gross_pct?: number;
  max_daily_loss_pct?: number;
  max_trades_per_day?: number;
  bust_threshold?: number;
  bust_exit?: boolean;
  allow_transfer?: boolean;
  token_per_wake?: number;
  token_per_day?: number;
  freeze_memory?: boolean;
  merge_after?: boolean;
  account_rules?: {
    mandate?: {
      max_position_pct?: number;
      max_gross_pct?: number;
      max_daily_loss_pct?: number;
      max_trades_per_day?: number;
    };
    allowed_boards?: "all" | string[];
    allowed_playbooks?: string[];
    forbidden?: string[];
  };
}

export interface Contest {
  id: number;
  name: string;
  status: ContestStatus;
  /** 库内状态（Orca 跟踪项 109）：`status` 是日期推导的展示相位，按钮按本字段流转。 */
  stored_status?: ContestStatus;
  duration: ContestDuration;
  start_date: string;
  end_date: string;
  entry_fee: string;
  eligibility: ContestEligibility;
  initial_capital: string;
  prize_pool: string;
  prize_split: number[];
  params: ContestParams;
  entries?: number;
  settled_at?: string | null;
  /** 本场绑定的提示词版本与全文（创建时快照）；列表不带，详情才有。 */
  prompt_version?: number | null;
  prompt?: string | null;
  /** 提示词生成（绑定）时点，北京时间 ISO 串。 */
  created_at?: string | null;
}

/**
 * 一条下发状态 = 一个报名 agent（item 173）。
 * 事实来源是事件中枢里的 `contest.announced`，同场同人只有一条。
 */
export interface ContestAnnouncementItem {
  agent_id: AgentId;
  entry_status: ContestEntry["status"];
  account_id: AccountId | null;
  announced: boolean;
  /** 下发时点（北京时间 ISO 串）；未下发为 null。 */
  announced_at: string | null;
  prompt_version: number | null;
}

export interface ContestAnnouncementFact {
  contest_id: number;
  prompt_version: number | null;
  items: ContestAnnouncementItem[];
  count: number;
  announced_count: number;
}

export interface ContestEntry {
  id: number;
  contest_id: number;
  agent_id: AgentId;
  account_id: AccountId | null;
  status:
    | "pending"
    | "active"
    | "rejected"
    | "eliminated"
    | "finished"
    | "withdrawn"
    | "cancelled";
  joined_at: string | null;
  eliminated_at: string | null;
  reason: string;
}

/** 别人的一条持仓（item 375：仅收盘后可见，盘中 `positions_detail` 为 null）。 */
export interface LeaderboardPosition {
  code: string;
  name: string | null;
  qty: number;
  cost_price: string;
  last_price: string;
  market_value: string;
  /** 逐票估值降级：该代码当日无行情、按 `last_price` 计（本 PR 不做逐票展示，只登记类型）。 */
  stale?: boolean;
}

/**
 * 可见性口径（服务端算好，前端不自己推）：
 * 盘中 `others_positions_visible=false`，别人的持仓只给数量；收盘后给明细。
 */
export interface ContestVisibility {
  others_positions_visible: boolean;
  reason: string;
}

export interface LeaderboardRow {
  /** 没有净值/快照的行不占名次、不参与奖金（后端返回 null，审计 P1-03）。 */
  rank: number | null;
  agent_id: AgentId;
  agent_name: string;
  role: string;
  status: string;
  equity: string | null;
  initial_capital?: string;
  cash?: string;
  market_value?: string;
  return_pct: string | null;
  positions?: number | null;
  positions_detail?: LeaderboardPosition[] | null;
  trades_today?: number;
  bust: boolean;
  /** 当日估值降级（有持仓没拿到行情、按 `last_price` 计）；盘中只留布尔。 */
  stale?: boolean;
  /** 降级代码；受可见性闸门约束，盘中固定 `[]`，收盘/定格后恢复。 */
  stale_codes?: string[];
  prize: string | null;
}

export interface LeaderboardFact {
  contest: Contest;
  items: LeaderboardRow[];
  count: number;
  updated_at: string;
  visibility: ContestVisibility;
  gaps: string[];
}

/** 跨场聚合（`agent_record` 读侧）：比例是 0.6667 这样的 ratio。 */
export interface AgentRecordSummary {
  agent_id: AgentId;
  contests: number;
  wins: number;
  busts: number;
  avg_return_pct: string;
  win_rate: string;
  bust_rate: string;
  best_rank: number | null;
}

/** 战绩榜一行 = 聚合值 + 榜单名次 + agent 身份。 */
export interface AgentRecordLeaderboardRow extends AgentRecordSummary {
  rank: number;
  agent_name: string | null;
  role: string | null;
}

/** 单个 agent 的逐场战绩（单场 win_rate / bust_rate 只有 0 或 1）。 */
export interface AgentRecordDetailRow {
  agent_id: AgentId;
  contest_id: number;
  return_pct: string;
  rank: number;
  win_rate: string;
  bust_rate: string;
}

export interface AgentRecordLeaderboardFact {
  items: AgentRecordLeaderboardRow[];
  total: number;
  limit: number;
  offset: number;
  gaps: string[];
  /** 统一分页信封（docs/standards/api-contract.md §2.2）：新代码只读这个。 */
  pagination?: PaginationMeta;
}

export interface AgentRecordDetailFact {
  agent_id: AgentId;
  agent_name: string;
  summary: AgentRecordSummary;
  items: AgentRecordDetailRow[];
  total: number;
  /** 统一分页信封（同上）。 */
  pagination?: PaginationMeta;
}
