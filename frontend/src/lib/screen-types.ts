/**
 * 选股引擎（analysis/screen）与一句话选股请求（agent/screen）的类型。
 *
 * 对齐后端唯一事实来源：
 * - 字段目录 `backend/app/analysis/domain/screen_fields.py`（`FIELD_SPECS`）——前端**不硬编码字段清单**，
 *   一律读 `GET /analysis/screen/fields` 渲染；
 * - DSL `backend/app/analysis/domain/screen_dsl.py`（`parse`）——顶层只允许
 *   `trade_date/where/order_by/group_by/limit/offset/include`；
 * - 请求状态机 `backend/app/agent/application/screen_requests.py`（`_view`）。
 *
 * 单位口径（design §3）：`ratio` 一律小数（0.05 = 5%），`multiple` 是倍数（量比 2.34 ≠ 234%），
 * `yuan` 是元。展示换算只在 `screen-conditions.ts` 做，类型层保持后端原值。
 */
import type { ToolResult } from "@/lib/types";

export type ScreenPhase = "P0" | "P1" | "P2";

export type ScreenFieldType =
  | "number"
  | "ratio"
  | "money"
  | "int"
  | "bool"
  | "enum"
  | "string"
  | "time";

/** 单位（design §3）：ratio=小数、multiple=倍数、yuan=元、shares=股。 */
export type ScreenUnit =
  | "ratio"
  | "multiple"
  | "yuan"
  | "shares"
  | "days"
  | "count"
  | "time"
  | "none";

export interface ScreenFieldWindow {
  default?: number | null;
  max?: number | null;
}

/** 字段参数形态：`window`（N 日窗口）、`multiple`（多选值）、`enum`（枚举值表）。 */
export interface ScreenFieldParams {
  /** P1 窗口字段直接给数字（如 `20`），P0 可调窗口给 `{default,max}`。 */
  window?: ScreenFieldWindow | number | null;
  min_bars?: number | null;
  null_policy?: string | null;
  indicator_type?: string | null;
  /** 板块字段的查询级锁定口径（`sector_kind` + `sector_name`）。 */
  sector?: {
    kind_default?: string;
    kind_enum?: string[];
    lock_keys?: string[];
    pick?: string;
  } | null;
  multiple?: boolean;
  enum?: string[] | null;
  /** `box_days_*` 的默认振幅上限（0–1）；条件行可用 `amp_cap` 覆盖。 */
  amp_cap?: number | null;
}

export interface ScreenFieldSource {
  kind?: string;
  table?: string | null;
  column?: string | null;
}

export interface ScreenFieldSpec {
  name: string;
  label: string;
  category: string;
  category_label: string;
  type: ScreenFieldType;
  unit: ScreenUnit;
  ops: string[];
  params?: ScreenFieldParams;
  source?: ScreenFieldSource;
  phase: ScreenPhase;
  queryable: boolean;
  sortable: boolean;
  groupable: boolean;
  description?: string;
}

export interface ScreenFieldsFact {
  phase: string;
  count: number;
  fields: ScreenFieldSpec[];
  value_notes?: Record<string, string>;
}

export const SCREEN_OPS = [
  "=",
  "!=",
  ">",
  ">=",
  "<",
  "<=",
  "in",
  "not_in",
  "between",
  "contains",
] as const;

export type ScreenOp = (typeof SCREEN_OPS)[number] | string;

/** 一条人读条件；`text/label/category` 由 agent 回调带回，前端以 `field/op/value[/expr]` 重建 `where`。 */
export interface ScreenCondition {
  field: string;
  op: ScreenOp;
  value: unknown;
  /** 右值字段引用（字段对字段比较）；给了它，`value` 是右值系数，缺省 1。 */
  expr?: string | null;
  /** 箱体天数的自定义振幅上限（0–1）；只有 `box_days_*` 支持。 */
  amp_cap?: number | null;
  text?: string | null;
  label?: string | null;
  category?: string | null;
  params?: Record<string, unknown> | null;
}

export interface ScreenLeaf {
  field: string;
  op: ScreenOp;
  value: unknown;
  expr?: string;
  amp_cap?: number;
}

export type ScreenNode =
  | ScreenLeaf
  | { and: ScreenNode[] }
  | { or: ScreenNode[] }
  | { not: ScreenNode[] };

export type ScreenOrderBy = [string, "asc" | "desc"][];

/** 送引擎的 DSL（与 `screen_dsl.parse` 的 `_QUERY_KEYS` 一一对应，避免 422）。 */
export interface ScreenQueryDsl {
  trade_date?: string | null;
  /** 盘中实时模式：只读当日行情快照，不落日线事实表；与 trade_date 互斥。 */
  live?: boolean;
  where?: ScreenNode;
  /** 板块聚合字段（sector_*）的作用域：概念 / 行业；只在用到这类字段时有意义。 */
  sector_kind?: "concept" | "industry";
  order_by?: ScreenOrderBy;
  group_by?: string[];
  limit?: number;
  offset?: number;
  include?: string[];
}

export interface ScreenMatchedLeaf {
  text: string;
  field: string;
  op: string;
  expected: unknown;
  actual: unknown;
  passed: boolean;
}

/** 结果行：identity + `DEFAULT_DISPLAY` 字段 + 未取到的字段 + 逐条命中原因。 */
export interface ScreenAccountLimitUpEvidence {
  rule_id: number | null;
  kind?: string;
  text?: string;
  status?: string;
  passed?: boolean;
  failure_reason?: "not_met" | "unverified" | string;
  days?: number;
  min_times?: number;
  as_of?: string | null;
  window_start?: string | null;
  window_end?: string | null;
  hit_dates?: string[];
  unknown_days?: number;
  suspended_days?: number;
  listed_date?: string | null;
  insufficient_history?: boolean | null;
  gap?: string | null;
  reason?: string | null;
}

export interface ScreenAccountConstraintSummary {
  rule_id: number | null;
  kind?: string;
  text?: string;
  days?: number;
  min_times?: number;
  account_id?: string | null;
  agent_id?: string | null;
  source?: string | null;
  note?: string | null;
  as_of?: string | null;
  window?: { start?: string | null; end?: string | null; days?: number } | null;
  gap?: string | null;
  scanned?: number;
  batches?: number;
  hit?: number;
  complete_no_hit?: number;
  unknown?: number;
}

export interface ScreenAccountConstraintsFact {
  applied: number;
  constraints: ScreenAccountConstraintSummary[];
  excluded_count: number;
}

export interface ScreenAccountContext {
  agent_id: string;
  account_id: string;
  account_name?: string;
  constraints_applied: number;
  rule_ids: number[];
}

export interface ScreenItem {
  code: string;
  name: string;
  board?: string | null;
  is_st?: boolean | null;
  close?: number | string | null;
  change_pct_1d?: number | string | null;
  turnover_rate?: number | string | null;
  volume_ratio?: number | string | null;
  missing?: string[];
  matched?: ScreenMatchedLeaf[];
  account_constraints?: ScreenAccountLimitUpEvidence[];
  [field: string]: unknown;
}

export interface ScreenPagination {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

export interface ScreenQueryLiveCoverage {
  requested?: number;
  quotes?: number;
  missing_quotes?: number;
  ratio?: number | null;
}

export interface ScreenQueryLiveFact {
  enabled: boolean;
  trade_date?: string | null;
  prev_trade_date?: string | null;
  quote_as_of?: string | null;
  coverage?: ScreenQueryLiveCoverage;
  gaps?: string[];
  sector?: {
    status?: string;
    as_of?: string | null;
  } | null;
}

export interface ScreenQueryFact {
  trade_date: string | null;
  /** 盘中实时模式元信息（`query.live=true` 时存在）。 */
  live?: ScreenQueryLiveFact | null;
  is_exact_date?: boolean;
  data_version?: string;
  universe_count: number;
  matched_count: number;
  items: ScreenItem[];
  pagination: ScreenPagination;
  /** `universe.empty` / `data.not_ready` / `filter.too_strict`；命中时 null。 */
  empty_reason: string | null;
  conditions: string[];
  account_context?: ScreenAccountContext;
  account_constraints?: ScreenAccountConstraintsFact;
}

export interface ScreenExplainCondition {
  index: number;
  text: string;
  field: string;
  passed: number;
  missing: number;
  kind?: string;
}

export interface ScreenExplainFact {
  trade_date: string | null;
  universe_count: number;
  matched_count: number;
  empty_reason: string | null;
  conditions: string[];
  per_condition: ScreenExplainCondition[];
  near_miss: Record<string, unknown>[];
  suggested_relaxations: string[];
  account_context?: ScreenAccountContext;
  account_constraints?: ScreenAccountConstraintsFact;
  excluded_by_account_constraints?: ScreenAccountLimitUpEvidence[];
}

export type ScreenRequestStatus =
  | "pending"
  | "parsed"
  | "rejected"
  | "expired"
  | "failed";

/** 一句选股请求（design §6.5）：状态 + 解析结果 + 是否在线 + 过期时间。 */
export interface ScreenRequestFact {
  request_id: string;
  status: ScreenRequestStatus;
  question: string;
  agent_id: string;
  agent_name: string | null;
  query: ScreenQueryDsl | null;
  conditions: ScreenCondition[];
  unparsed: string[];
  confidence: number | null;
  note: string | null;
  created_at: string;
  responded_at: string | null;
  expires_at: string;
  is_expired: boolean;
  agent_online: boolean;
}

export interface ScreenRequestsFact {
  requests: ScreenRequestFact[];
  total: number;
}

export type ScreenFieldsResult = ToolResult<ScreenFieldsFact>;
export type ScreenQueryResult = ToolResult<ScreenQueryFact>;
export type ScreenExplainResult = ToolResult<ScreenExplainFact>;
export type ScreenRequestResult = ToolResult<ScreenRequestFact> & {
  deduped?: boolean;
};
export type ScreenRequestsResult = ToolResult<ScreenRequestsFact>;

/** 前端本地动态分组（design §7.1：不落服务端）。 */
export interface ScreenGroup {
  id: string;
  mode: "ask" | "manual";
  /** 组标题 = 用户原话（ask）或「手工条件」（manual）。 */
  title: string;
  question: string;
  agent_id: string | null;
  agent_name: string | null;
  conditions: ScreenCondition[];
  query: ScreenQueryDsl;
  /** 手工条件的组内关系；老数据没这个键时按 `and` 处理。 */
  logic?: "and" | "or";
  created_at: string;
}
