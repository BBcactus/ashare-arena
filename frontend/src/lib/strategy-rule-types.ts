/**
 * 声明式盘中策略规则（REST 1–20 / MCP 131–144）的用户侧类型。
 *
 * 与后端 `app/strategy/api/rule_routes.py`、`application/rule_signals.py` 的四段信封同形。
 * 所有状态枚举保留 `string` 兜底：后端新增状态时前端不白屏，显示原始值。
 */

export type StrategyRuleStatus =
  | "draft"
  | "validated"
  | "replay_checked"
  | "shadow"
  | "active"
  | "paused"
  | "standby"
  | "auto_stopped"
  | "retired";

export type SignalStatus = "claimed" | "shadow" | "placed" | "rejected" | "error";
export type SignalMode = "live" | "shadow";
export type SignalLeg = "b" | "s" | "x";

export interface StrategyRuleBinding {
  trial_budget_id: number | null;
  playbook_key: string | null;
  playbook_version: number | null;
}

export interface StrategyRule {
  id: number;
  rule_key: string;
  name: string;
  account_id: string;
  agent_id: string | null;
  user_id: string | null;
  created_by_type: string;
  created_by_actor_id: string;
  current_version: number;
  status: string;
  retired_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface RuleShadowProgress {
  covered_seconds: number;
  evaluations: number;
  triggers: number;
  qualified: boolean;
}

export interface StrategyRuleListItem extends StrategyRule {
  spec_hash?: string | null;
  validated_at?: string | null;
  auto_stop_reason?: string | null;
  trial_budget_id?: number | null;
  playbook_key?: string | null;
  playbook_version?: number | null;
  /** 真实处于 active 的版本号（紧急操作定位用；不依赖可能滞后的 status 镜像）。 */
  active_versions?: number[];
  /** 当前版本的影子观察进度摘要；未进入影子为 null。 */
  shadow_progress?: RuleShadowProgress | null;
  /** 该规则最近一条信号时间（含影子与历史版本）。 */
  last_signal_at?: string | null;
}

export interface StrategyRuleListFact {
  items: StrategyRuleListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface ValidateError {
  code: string;
  path: string;
  message: string;
}

export interface ValidateReport {
  ok?: boolean;
  spec_hash?: string | null;
  checked_at?: string | null;
  feature_catalog_version?: string | null;
  warnings?: string[];
  [key: string]: unknown;
}

export interface StrategyRuleVersion {
  id: number;
  rule_id: number;
  version: number;
  status: string;
  spec?: Record<string, unknown>;
  spec_hash: string | null;
  validate_report: ValidateReport | null;
  replay_gate_id: number | null;
  binding: StrategyRuleBinding | null;
  auto_stop_reason: string | null;
  auto_stop_detail: Record<string, unknown> | null;
  validated_at: string | null;
  activated_at: string | null;
  paused_at: string | null;
  auto_stopped_at: string | null;
  retired_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ReplayGate {
  id: number;
  rule_id: number;
  version_id: number;
  account_id: string | null;
  spec_hash: string | null;
  engine_version: string | null;
  conclusion_allowed: boolean;
  exit_count: number | null;
  trading_days: number | null;
  missing_data_ratio: number | null;
  reason_code: string | null;
  data_fingerprint: string | null;
  request: Record<string, unknown> | null;
  summary: Record<string, unknown> | string | null;
  warnings: unknown[];
  as_of: string | null;
  created_by_actor: string | null;
  created_at: string | null;
  gate_valid?: boolean;
  gate_expires_at?: string | null;
}

export interface ReplayGateFact {
  rule_id: number;
  version: number;
  status: string;
  spec_hash: string | null;
  replay_gate: ReplayGate | null;
  gate_valid: boolean;
  gate_expires_at: string | null;
  summary?: Record<string, unknown> | string | null;
  warnings?: unknown[];
  data_fingerprint?: string | null;
}

export interface ReplayGateRunFact {
  rule_id: number;
  rule_key: string;
  version_id: number;
  version: number;
  status: string;
  spec_hash: string | null;
  conclusion_allowed: boolean;
  reason_code: string | null;
  replay_gate: ReplayGate | null;
  summary?: Record<string, unknown> | string | null;
  warnings?: unknown[];
  data_fingerprint?: string | null;
  as_of?: string | null;
}

export interface ShadowQualification {
  min_covered_seconds: number;
  min_evaluations: number;
  invariant_errors: number;
  gate_valid: boolean;
  gate_expires_at: string | null;
  met: boolean;
  unmet: string[];
}

export interface ShadowObservation {
  version_id: number;
  rule_id: number;
  started_at: string | null;
  last_eval_at: string | null;
  last_code_tick_at: string | null;
  covered_seconds: number;
  evaluations: number;
  triggers: number;
  triggers_today: number;
  trade_date: string | null;
  gaps_count: number;
  invariant_errors: number;
  qualified_at: string | null;
  qualified: boolean;
  qualification: ShadowQualification;
  updated_at: string | null;
}

export interface ShadowThresholds {
  min_covered_seconds: number;
  min_evaluations: number;
  max_signals_per_day: number;
  quote_max_age_seconds: number;
  frame_lookback_seconds: number;
}

export interface ShadowFact {
  rule_id: number;
  version: number;
  status: string;
  gate_valid: boolean;
  gate_expires_at: string | null;
  observation: ShadowObservation | null;
  thresholds: ShadowThresholds;
}

export interface EnterShadowFact {
  rule_id: number;
  rule_key: string;
  version_id: number;
  version: number;
  status: string;
  shadow_reset: boolean;
  observation: ShadowObservation | null;
}

export interface StrategyRuleDetailFact {
  rule: StrategyRule;
  version: StrategyRuleVersion | null;
  versions: StrategyRuleVersion[];
  current_version: number;
  auto_stop_reason: string | null;
  replay_gate: ReplayGate | null;
  shadow: ShadowObservation | null;
}

export interface StrategySignal {
  id: number;
  version_id: number;
  rule_id: number;
  account_id: string;
  code: string;
  trade_date: string;
  fire_seq: number;
  leg: string;
  mode: string;
  status: string;
  idempotency_key: string;
  order_id: number | null;
  reject_code: string | null;
  ref_price: string | number | null;
  intent_price: string | number | null;
  intent_qty: number | null;
  sizing_pct: string | number | null;
  features: Record<string, unknown> | null;
  snapshot: Record<string, unknown> | null;
  as_of: string | null;
  created_at: string | null;
  updated_at: string | null;
  placed_at: string | null;
  settled_at: string | null;
}

export interface SignalListFact {
  rule_id: number;
  version: number;
  items: StrategySignal[];
  total: number;
  limit: number;
  offset: number;
}

export interface SignalDetailFact {
  rule_id: number;
  rule_key: string;
  version: number;
  version_id: number;
  signal: StrategySignal;
  features: Record<string, unknown> | null;
  snapshot: Record<string, unknown> | null;
  reject_code: string | null;
  as_of: string | null;
}

export interface SignalLiveCounts {
  claimed: number;
  placed: number;
  rejected: number;
  error: number;
  total: number;
}

export interface SignalDaySummary {
  live: SignalLiveCounts;
  shadow: { total: number };
  placed_legs: { b: number; s: number; x: number };
  reject_codes: Record<string, number>;
}

export interface FillSummary {
  buy_count: number;
  sell_count: number;
  buy_qty: number;
  sell_qty: number;
  buy_amount: string | number;
  sell_amount: string | number;
  fee_total: string | number;
  realized_pnl: string | number | null;
}

export interface DailyStatCounts {
  evaluations: number;
  evaluated_codes: number;
  gap_ticks: number;
  entries: number;
  orders: number;
  rejects_autostop: number;
  rejects_other: number;
  shadow_evals: number;
  shadow_triggers: number;
  duration_ms_total: number;
  duration_ms_max: number;
}

export interface DailyStatRow extends DailyStatCounts {
  last_run_at: string | null;
}

export interface SkipAggregate {
  reason: string;
  count: number;
  first_at: string | null;
  last_at: string | null;
}

export interface StatsDay {
  trade_date: string;
  signals: SignalDaySummary | null;
  fills: FillSummary | null;
  exits: { sell_count: number; realized_pnl: string | number | null } | null;
  stats: DailyStatRow | null;
  skips: SkipAggregate[];
}

export interface StatsTotals {
  signals: SignalDaySummary;
  fills: FillSummary;
  stats: DailyStatCounts;
}

export interface RuleStatsFact {
  rule_id: number;
  rule_key: string;
  version: number;
  version_id: number;
  start_date: string | null;
  end_date: string | null;
  day_count: number;
  days: StatsDay[];
  totals: StatsTotals;
}

export interface StrategyHealthFact {
  enabled: boolean;
  ring_available: boolean;
  last_tick_at: string | null;
  last_tick_ms: number | null;
  active_versions: number;
  shadow_versions: number;
  claimed_stale: number;
  auto_stopped_24h: number;
  expired_gates: number;
  kill_switch: boolean;
  account_switches_on: number;
  orphan_positions: number;
  feature_catalog_version: string | null;
}

export interface AccountSwitch {
  account_id: string;
  account_name?: string | null;
  enabled: boolean;
  reason: string | null;
  by_type: string | null;
  by_actor_id: string | null;
  updated_at: string | null;
}

export interface AccountSwitchListFact {
  items: AccountSwitch[];
  total: number;
}

export interface PauseFact {
  rule_id: number;
  rule_key: string;
  version: number;
  version_id: number;
  status: string;
  paused_versions: { version_id: number; version: number; status: string; paused_at: string | null }[];
  cancel_open_buys: boolean;
  cancelled_orders: Record<string, number>;
  reason: string | null;
  cancel_failures?: string[];
}

export interface ResumeFact {
  rule_id: number;
  rule_key: string;
  version: number;
  version_id: number;
  status: string;
  activated_at: string | null;
  gate_expires_at: string | null;
  standby: boolean;
  reason: string | null;
}

export interface RetireFact {
  rule_id: number;
  rule_key: string;
  rule_status: string;
  scope: "version" | "rule";
  version?: number | null;
  retired_versions: { version_id: number; version: number; status: string; retired_at: string | null }[];
  cancelled_orders: Record<string, number>;
  reason: string | null;
  cancel_failures?: string[];
}

export interface CreateRuleFact extends StrategyRuleDetailFact {}

export interface SavedVersionFact {
  rule: StrategyRule;
  version: StrategyRuleVersion;
  spec_hash?: string | null;
  copied_from_version?: number | null;
}
