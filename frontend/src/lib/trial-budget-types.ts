/**
 * strategy 域 · 策略试验预算与打法晋级/退役类型（后端 `docs/trial-budget.md`）。
 *
 * - `TrialBudget`：账户 + 打法版本上的小额风险预算（不新建资金池，只是额外约束）；
 * - `BudgetMetrics`：从该试验归属的成交重算出的消耗（盈亏/回撤/笔数/敞口）；
 * - `TrialEvaluation`：按样本/风险调整指标/回放给出的建议（不自动改状态，不强制交易）。
 * 缺数据时对应值为 `null` 并出现在 `gaps` 里，不把 0 当结论。
 */
export type TrialBudgetStatus =
  | "active"
  | "paused"
  | "exhausted"
  | "expired"
  | "retired";

export const TRIAL_BUDGET_STATUS_LABEL: Record<TrialBudgetStatus, string> = {
  active: "进行中",
  paused: "已暂停",
  exhausted: "已耗尽",
  expired: "已到期",
  retired: "已退役",
};

export const TRIAL_BUDGET_STATUS_TONE: Record<
  TrialBudgetStatus,
  "success" | "warning" | "danger" | "muted"
> = {
  active: "success",
  paused: "warning",
  exhausted: "danger",
  expired: "muted",
  retired: "muted",
};

export interface TrialBudget {
  id: number;
  account_id: string;
  agent_id: string;
  user_id: string | null;
  playbook_key: string;
  playbook_version: number | null;
  name: string;
  status: TrialBudgetStatus;
  baseline_equity: number;
  baseline_as_of: string;
  max_loss_per_trade: number | null;
  max_daily_loss: number | null;
  max_cumulative_loss: number | null;
  max_drawdown_pct: number | null;
  max_position_pct: number | null;
  max_trades_total: number | null;
  max_trades_per_day: number | null;
  deadline_at: string | null;
  status_reason: string | null;
  trigger_evidence: Record<string, unknown>;
  status_changed_at: string | null;
  idempotency_key: string | null;
  created_by_type: string;
  created_by_id: string;
  created_at: string;
  updated_at: string;
  is_active: boolean;
}

export interface BudgetMetrics {
  as_of?: string;
  baseline_equity?: number;
  trade_count: number;
  order_count: number;
  trades_today: number;
  buy_count: number;
  sell_count: number;
  fees_total: number;
  realized_pnl: number;
  realized_pnl_today: number;
  daily_loss: number;
  cumulative_loss: number;
  closed_trades: number;
  winning_trades?: number;
  losing_trades?: number;
  win_rate: number | null;
  profit_factor?: number | null;
  avg_win?: number | null;
  avg_loss?: number | null;
  expectancy_amount?: number | null;
  expectancy_pct: number | null;
  realized_return_pct: number | null;
  realized_equity?: number;
  open_positions: number;
  open_exposure: number | null;
  open_exposure_pct: number | null;
  equity_estimate?: number | null;
  drawdown_amount: number;
  drawdown_pct: number;
  gaps?: string[];
}

export interface TrialBudgetEvent {
  id: number;
  budget_id: number;
  event_type: string;
  from_status: string | null;
  to_status: string | null;
  reason_code: string | null;
  reason: string | null;
  evidence: Record<string, unknown>;
  as_of: string;
  actor_type: string;
  actor_id: string;
  trace_id: string | null;
  created_at: string;
}

export interface TrialBudgetCreateInput {
  account_id: string;
  playbook_key: string;
  name: string;
  playbook_version?: number | null;
  max_loss_per_trade?: number | null;
  max_daily_loss?: number | null;
  max_cumulative_loss?: number | null;
  max_drawdown_pct?: number | null;
  max_position_pct?: number | null;
  max_trades_total?: number | null;
  max_trades_per_day?: number | null;
  deadline_at?: string | null;
  idempotency_key?: string | null;
  agent_id?: string | null;
}

export interface TrialBudgetUpdateInput {
  name?: string;
  playbook_version?: number | null;
  max_loss_per_trade?: number | null;
  max_daily_loss?: number | null;
  max_cumulative_loss?: number | null;
  max_drawdown_pct?: number | null;
  max_position_pct?: number | null;
  max_trades_total?: number | null;
  max_trades_per_day?: number | null;
  deadline_at?: string | null;
  reason?: string | null;
}

export interface TrialBudgetListParams {
  account_id?: string;
  agent_id?: string;
  playbook_key?: string;
  status?: TrialBudgetStatus;
  limit?: number;
  offset?: number;
}

export interface TrialBudgetListFact {
  items: TrialBudget[];
  count: number;
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  scope?: Record<string, unknown>;
}

export interface TrialBudgetCreateFact {
  budget: TrialBudget;
  replayed: boolean;
  baseline: { equity: number; as_of: string; source: string };
  idempotency_key: string | null;
}

export interface TrialBudgetDetailFact {
  budget: TrialBudget;
  metrics: BudgetMetrics;
  gaps?: string[];
  events?: TrialBudgetEvent[];
}

export interface TrialBudgetTransitionFact {
  budget: TrialBudget;
  changed: boolean;
  idempotent_replay: boolean;
}

export interface TrialBudgetUpdateFact {
  budget: TrialBudget;
  changed_fields: string[];
}

export type TrialRecommendation =
  | "continue"
  | "scale_up"
  | "pause"
  | "retire";

export const TRIAL_RECOMMENDATION_LABEL: Record<TrialRecommendation, string> = {
  continue: "继续",
  scale_up: "放大仓位",
  pause: "暂停",
  retire: "退役",
};

export interface TrialEvaluation {
  recommendation: TrialRecommendation;
  data_recommendation: TrialRecommendation | null;
  effective_status: string;
  sample_status: "insufficient" | "preliminary" | "ok";
  sample_size: number;
  sample_basis: string;
  min_sample: number;
  conclusion_allowed: boolean;
  closed_trades: number;
  journal_decided: number;
  journal_records: number;
  metrics_basis: string;
  metrics: {
    win_rate: number | null;
    expectancy_pct: number | null;
    profit_factor: number | null;
    max_drawdown_pct: number | null;
    avg_win: number | null;
    avg_loss: number | null;
    total_return_pct: number | null;
  };
  journal: {
    available: boolean;
    group?: Record<string, unknown> | null;
    version_fallback?: boolean;
    gap?: string | null;
  };
  replay: {
    available: boolean;
    conclusion_allowed?: boolean;
    summary?: Record<string, unknown> | null;
    gap?: string | null;
  };
  cash_and_idle: Record<string, unknown>;
  reasons: { code: string; text: string }[];
  suggested_adjustment: Record<string, unknown> | null;
  gaps: string[];
  no_forced_trading: boolean;
  single_trade_conclusion: boolean;
  note: string;
  as_of: string;
}

export interface TrialEvaluationFact {
  budget: TrialBudget;
  metrics: BudgetMetrics;
  evaluation: TrialEvaluation;
  gaps: string[];
}
