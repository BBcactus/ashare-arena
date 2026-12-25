/**
 * strategy 域 · 交易日志 / 事后反事实复盘类型（后端 `docs/trade-journal.md`）。
 *
 * 刻意分成三块、不混写：
 * - `JournalEntry`：决策**当时**记录（理由/打法版本/假设/失效条件/市场快照）；
 * - `JournalActual`：从订单/成交/持仓/行情事实回读（agent 不能手填覆盖）；
 * - `JournalReview.counterfactual`：**事后**视角（perspective=post_hoc），
 *   缺数据显式 `status: "unknown"`，不是 0。
 */
export type JournalDecision = "buy" | "sell" | "hold" | "watch";
export type JournalVerdict = "right" | "wrong" | "mixed" | "unknown";
export type JournalErrorType =
  | "entry_timing"
  | "exit_timing"
  | "position_size"
  | "risk_control"
  | "thesis_error"
  | "missed_opportunity"
  | "execution"
  | "other";

export interface JournalMarketSnapshot {
  status: "unknown" | "provided";
  data?: Record<string, unknown>;
}

export interface JournalEntry {
  id: number;
  agent_id: string;
  user_id: string | null;
  account_id: string | null;
  decision: JournalDecision;
  code: string | null;
  name: string | null;
  sector: string | null;
  playbook_key: string | null;
  playbook_version: number | null;
  setup: string | null;
  reason: string;
  hypothesis: string | null;
  invalidation: string | null;
  plan_position_pct: number | string | null;
  risk_points: string | null;
  market_snapshot: JournalMarketSnapshot;
  decision_at: string;
  order_id: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface JournalActual {
  perspective: "actual";
  status: "ok" | "unknown";
  source: string | null;
  order_id: number | null;
  filled: boolean | null;
  filled_qty: number | null;
  avg_fill_price: number | null;
  filled_amount: number | null;
  fees: number | null;
  trade_count: number | null;
  first_fill_date: string | null;
  open_qty: number | null;
  open_avg_cost: number | null;
  realized_pnl: number | null;
  floating_pnl: number | null;
  floating_pnl_basis: string | null;
  /** 未提供代码时记录决策当时所处时段：pre_open / intraday / post_close。 */
  trading_status_at_decision?: string | null;
  order?: Record<string, unknown> | null;
  trades?: Record<string, unknown>[];
  position?: Record<string, unknown> | null;
  unknown: string[];
}

export interface JournalCounterfactual {
  perspective: "post_hoc";
  note: string;
  status: "ok" | "partial" | "unknown";
  decision: JournalDecision;
  code: string | null;
  decision_date: string;
  horizon_days: number;
  price_basis: string | null;
  reference_price: number | null;
  reference_basis: "actual_fill" | "next_open" | null;
  reference_date: string | null;
  decision_day_close: number | null;
  fill_vs_decision_close_pct: number | null;
  slippage_pct: number | null;
  window: {
    start_date: string | null;
    end_date: string | null;
    bars: number;
    requested_bars: number;
  };
  max_favorable_excursion_pct: number | null;
  max_adverse_excursion_pct: number | null;
  end_close: number | null;
  return_pct: number | null;
  continue_hold_return_pct?: number | null;
  avoided_pct?: number | null;
  opportunity_return_pct?: number | null;
  would_have_gained?: boolean | null;
  unknown: string[];
  computed_at: string | null;
}

export interface JournalReview {
  id: number | null;
  journal_id: number;
  agent_id: string;
  verdict: JournalVerdict;
  error_type: JournalErrorType | null;
  lessons: string | null;
  tags: string[];
  notes: string | null;
  horizon_days: number;
  counterfactual: JournalCounterfactual;
  reviewed_by: string | null;
  reviewed_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface JournalReviewSummary {
  verdict: JournalVerdict;
  error_type: JournalErrorType | null;
  counterfactual_status: JournalCounterfactual["status"];
  reviewed_at: string | null;
}

export interface JournalListItem extends JournalEntry {
  review_summary: JournalReviewSummary | null;
}

export interface JournalListFact {
  items: JournalListItem[];
  count: number;
  /** 过滤后的全量条数（不只当前一页）。 */
  total: number;
  /** 过滤范围内已复盘的全量条数（服务端统计，不受 limit 截断）。 */
  reviewed_total: number;
  /** 过滤范围内待复盘的全量条数（= total - reviewed_total）。 */
  pending_total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface JournalDetailFact {
  journal: JournalEntry;
  actual: JournalActual;
  review: JournalReview | null;
}

export interface JournalStatsGroup {
  key: string;
  count: number;
  decided: number;
  wins: number;
  losses: number;
  flats: number;
  unknown_outcome_count: number;
  win_rate: number | null;
  avg_win_pct: number | null;
  avg_loss_pct: number | null;
  payoff_ratio: number | null;
  expectancy_pct: number | null;
  fees_total: number | null;
  filled_amount_total: number | null;
  fee_impact_pct: number | null;
  avg_slippage_pct: number | null;
  max_drawdown_pct: number | null;
  cash_opportunity_cost_pct: number | null;
  cash_opportunity_count: number;
  decisions: Partial<Record<JournalDecision, number>>;
  sample_status: "insufficient" | "preliminary" | "ok";
  note: string | null;
}

export interface JournalStatsFact {
  by: string;
  min_sample: number;
  total: number;
  group_count: number;
  groups: JournalStatsGroup[];
  summary: string[];
  notes: string[];
}
