/**
 * marketdata 接口类型（与 backend/app/marketdata 领域模型 to_payload 一一对应）。
 *
 * 注意：后端 Decimal 统一序列化为字符串（price/amount/change_pct…），
 * 前端展示前用 lib/format.ts 转数字；缺失字段为 null，展示「-」，不当 0。
 */

/** 所有读接口的统一四段返回（backend/CLAUDE.md §3）。 */
export interface ToolResult<T> {
  fact: T | null;
  gap: string | null;
  evidence: string | null;
  as_of: string | null;
}

/** 全市场排行一行（change_pct / turnover_rate 是比例，0.2 = +20%）。 */
export interface RankingItem {
  code: string;
  name: string;
  price: string | null;
  change_pct: string | null;
  volume: number | null;
  amount: string | null;
  turnover_rate: string | null;
  as_of: string;
  ingested_at: string;
  source: string;
}

export interface RankingFact {
  count: number;
  sort: string;
  direction: string;
  items: RankingItem[];
}

/** 实时行情（change_pct 是比例，0.2 = +20%）。 */
export interface Quote {
  code: string;
  name: string;
  price: string;
  change_pct: string;
  prev_close: string;
  limit_up: string | null;
  limit_down: string | null;
  volume: number;
  amount: string;
  open: string | null;
  high: string | null;
  low: string | null;
  as_of: string;
  ingested_at: string;
  source: string;
}

/** 五档一档。 */
export interface DepthLevel {
  price: string;
  qty: number;
}

export interface Depth {
  code: string;
  bids: DepthLevel[];
  asks: DepthLevel[];
  ts: string;
  ingested_at: string;
  source: string;
}

/** 一根 K 线（价格已按复权口径）。 */
export interface KlineBar {
  code: string;
  trade_date: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: number;
  amount: string;
  as_of: string;
  ingested_at: string;
  source: string;
}

export interface KlineFact {
  code: string;
  period: string;
  adjust: string;
  count: number;
  bars: KlineBar[];
}

export interface IndexKlineFact {
  index: string;
  period: string;
  count: number;
  bars: KlineBar[];
}

/** 涨停池个股（turnover_pct 是比例）。 */
export interface ZtStock {
  code: string;
  name: string;
  first_limit_time: string | null;
  last_limit_time: string | null;
  break_count: number;
  seal_amount: string;
  turnover_pct: string;
  limit_days: number;
  price: string | null;
  change_pct: string | null;
  sector: string | null;
  as_of: string;
  ingested_at: string;
  source: string;
}

export interface ZtPoolFact {
  trade_date: string;
  is_final: boolean;
  count: number;
  stocks: ZtStock[];
  notes: string[];
}

/** 龙虎榜一行。 */
export interface DragonTigerRow {
  code: string;
  name: string;
  trade_date: string;
  net_buy: string;
  buy_inst: string[];
  sell_inst: string[];
  reason: string;
  as_of: string;
  ingested_at: string;
  source: string;
}

export interface DragonTigerFact {
  trade_date: string;
  count: number;
  rows: DragonTigerRow[];
  notes: string[];
}

/** 板块资金流水位（net_inflow_pct 已是百分数，1.42 = 1.42%）。 */
export interface SectorFlowLevel {
  net_inflow_pct?: string;
  [key: string]: unknown;
}

export interface SectorFlowItem {
  sector_code: string;
  sector_name: string;
  net_inflow: string;
  level: SectorFlowLevel;
  as_of: string | null;
  ingested_at: string | null;
  source: string;
}

export interface SectorFlowFact {
  count: number;
  sectors: SectorFlowItem[];
}

/** 个股排序字段（与后端 SORTS 对齐）。 */
export type RankingSort = "change_pct" | "volume" | "amount" | "turnover_rate";
