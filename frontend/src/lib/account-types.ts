import type {
  AccountId,
  AgentId,
  PrincipalId,
  UserId,
} from "@/lib/identity-ids";
/**
 * agent ↔ 股票账户分离管理的类型（`docs` 口径：agent 可绑 0..n 个账户，
 * 一个账户最多绑 1 个 agent，有交易记录的账户只能归档不能删）。
 */
import type { ToolResult } from "@/lib/types";

/** `/my/accounts` 与 `/my/accounts/{id}` 的公共字段。 */
export interface MyAccount {
  account_id: AccountId;
  name: string;
  principal_id: PrincipalId;
  source: string;
  currency: string;
  initial_capital: number;
  cash: number;
  available_cash: number;
  archived: boolean;
  archived_at: string | null;
  bound_agent_ids: AgentId[];
  /** 「一账户一 agent」后是 0 或 1 个，列表/详情直接用它 */
  bound_agent_id: AgentId | null;
  /** 当前生效打法（后端解析后的字段）。 */
  playbook_id?: number | null;
  playbook_key: string | null;
  playbook_source: "account" | "agent_fallback" | null;
  market_value?: number;
  equity?: number;
  total_pnl?: number;
  today_pnl?: number | null;
  position_count?: number;
  rules: AccountRules;
  /** 比赛账户的归属信息由后端按实际可用字段返回。 */
  contest_name?: string | null;
  contest?: { name?: string | null } | null;
  /** 比赛账户（`source="contest"`）：`/my/agents/{id}/accounts` 带这几个字段。 */
  contest_id?: number | null;
  is_contest?: boolean;
  /** 比赛相位；比赛行读不到时 null 且 `binding_locked` 为 true（fail-closed）。 */
  contest_phase?: string | null;
  /** true = 现在解绑会被 409 `account.contest_locked`，按钮据此禁用。 */
  binding_locked?: boolean;
  /** 禁用理由（中文，直接当 tooltip）；未锁定时 null。 */
  binding_lock_reason?: string | null;
  /** 当日仍生效的账户级熔断；旧后端或未触发时可能缺失/为 null。 */
  breaker?: AccountBreaker | null;
}

/** `/my/accounts` 与详情共用的当日账户级熔断投影。 */
export interface AccountBreaker {
  id: number | null;
  kind: "daily_loss" | "anomaly_pause";
  status: "active" | "cleared";
  day: string;
  account_id: AccountId;
  principal_id: PrincipalId | null;
  agent_id: AgentId | null;
  loss_pct: string;
  limit_pct: string;
  equity: string;
  day_start_equity: string;
  triggered_at: string | null;
  cleared_at: string | null;
  cleared_by: string | null;
  note: string;
}

export interface ClearAccountBreakerResult extends AccountBreaker {
  account_name: string;
  gate_open: true;
}

export interface AccountRules {
  mandate: {
    max_position_pct: number;
    max_gross_pct: number;
    max_daily_loss_pct: number;
    max_trades_per_day: number;
  };
  allowed_boards: string[];
  allowed_playbooks: string[];
  forbidden: string[];
}

export type AccountRulesInput = Partial<{
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
  allowed_boards: string[];
  allowed_playbooks: string[];
}>;

/** 账户详情：多出记录条数与持仓数（决定能否删除）。 */
export interface AccountDetail extends MyAccount {
  activity: {
    orders: number;
    trades: number;
    ledger: number;
    positions: number;
    total: number;
  };
  position_count: number;
  gaps: string[];
}

/** 「我的」页汇总。 */
export interface MyOverview {
  agents: { total: number; bound: number; unbound: number };
  accounts: {
    total: number;
    active: number;
    archived: number;
    unbound: number;
  };
  cash: number;
  market_value: number;
  equity: number;
  initial_capital: number;
  total_pnl: number;
  total_pnl_pct: number | null;
  today_pnl: number | null;
  evidence: string;
  gaps: string[];
}

export interface AccountList {
  items: MyAccount[];
  count: number;
}

/** agent 视角的绑定行（binding + account 合并）。 */
export interface AgentAccountBinding extends MyAccount {
  binding_id: number;
  agent_id: AgentId;
  owner_user_id: UserId | null;
  is_default: boolean;
  created_at: string | null;
  updated_at: string | null;
  revoked_at: string | null;
}

export interface AgentBindingList {
  items: AgentAccountBinding[];
  count: number;
}

export interface BindAccountResult {
  binding_id: number;
  agent_id: AgentId;
  account_id: AccountId;
  is_default: boolean;
  created: boolean;
}

export interface CreateAccountInput {
  name?: string;
  initial_capital?: number;
}

export type { ToolResult };
