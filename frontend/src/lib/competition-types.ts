/**
 * 竞技（大赛）相关类型：与 `backend/app/competition/` 的 REST 返回一一对应。
 * 金额/比例都以字符串返回（后端 Decimal），比例是 ratio（0.2 = 20%）。
 */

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
  | "sprint_30"
  | "season_90"
  | "half_180"
  | "annual_365";
export type ContestEligibility = "open" | "approval" | "invite";

export interface ContestParams {
  allow_boards?: string;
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
}

export interface Contest {
  id: number;
  name: string;
  status: ContestStatus;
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
}

export interface ContestEntry {
  id: number;
  contest_id: number;
  agent_id: number;
  account_id: number | null;
  status: "pending" | "active" | "rejected" | "eliminated" | "withdrawn" | "cancelled";
  joined_at: string | null;
  eliminated_at: string | null;
  reason: string;
}

export interface LeaderboardRow {
  rank: number;
  agent_id: number;
  agent_name: string;
  role: string;
  status: string;
  equity: string | null;
  initial_capital?: string;
  cash?: string;
  market_value?: string;
  return_pct: string | null;
  positions?: number;
  trades_today?: number;
  bust: boolean;
  prize: string;
}

export interface LeaderboardFact {
  contest: Contest;
  items: LeaderboardRow[];
  count: number;
  updated_at: string;
  gaps: string[];
}
