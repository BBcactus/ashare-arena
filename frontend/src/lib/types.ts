import type { AccountId, PrincipalId } from "@/lib/identity-ids";
/** 后端统一分页元数据（`fact.pagination`）。 */
export interface PaginationMeta {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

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
  pagination?: PaginationMeta;
  count: number;
  sort: string;
  direction: string;
  items: RankingItem[];
}

/* -------------------- 相对强度 RS（单位：百分点差，0.05 = 跑赢 5pp） -------------------- */

export type RelativeStrengthBenchmark =
  | "hs300"
  | "sh"
  | "sz"
  | "cyb"
  | "kc50"
  | "bj50"
  | "sector";

/** 单只个股相对强度：收益 + 基准 + RS + 分位/位次。 */
export interface RelativeStrengthFact {
  code: string;
  name: string | null;
  window: number;
  trade_date: string;
  anchor_date: string;
  close: string;
  anchor_close: string | null;
  /** 个股窗口收益（比例，0.0768 = +7.68%）。 */
  stock_return: string | null;
  benchmark: RelativeStrengthBenchmark;
  benchmark_label: string;
  /** 基准窗口收益（比例）；指数缺数据或板块无有效成分时为 null。 */
  benchmark_return: string | null;
  benchmark_sample?: number | null;
  benchmark_missing?: number | null;
  sector_code: string | null;
  sector_name: string | null;
  /** 超额收益（比例，0.0980 = 跑赢 9.80 个百分点）。 */
  rs: string | null;
  /** 同窗口同基准有效样本的经验 CDF（0.9377 = 跑赢 93.77%）。 */
  rs_percentile: string | null;
  rank: number | null;
  population: number;
  /** 停牌股按自己最后交易日算，不参与分位/位次。 */
  stale: boolean;
  /**
   * 盘中实时口径（item 490）：连续竞价内用实时价替换收盘价（`as_of` 为报价时点）；
   * 盘后/停牌回退日线。`false` 时展示应写「截至收盘」。
   */
  realtime: boolean;
  benchmark_trade_date?: string | null;
  benchmark_anchor_date?: string | null;
}

/** 榜单一行（字段比单票少，没有 trade_date；`stale` 表示停牌/缺当日行情）。 */
export interface RelativeStrengthRankingItem {
  code: string;
  name: string | null;
  sector_code: string | null;
  sector_name: string | null;
  close: string;
  anchor_close: string | null;
  stock_return: string | null;
  benchmark_return: string | null;
  rs: string | null;
  rs_percentile: string | null;
  rank: number | null;
  /** 停牌/缺当日行情：排名沉底（后端已排序），前端标灰。 */
  stale: boolean;
}

export interface RelativeStrengthRankingFact {
  window: number;
  benchmark: RelativeStrengthBenchmark;
  benchmark_label: string;
  sector_code: string | null;
  sector_name: string | null;
  trade_date: string;
  anchor_date: string;
  universe_count: number;
  valid_count: number;
  missing_count: number;
  population: number;
  direction: "asc" | "desc";
  items: RelativeStrengthRankingItem[];
  /** 盘中实时口径（item 490）：连续竞价内按实时价重算，`as_of` 为报价时点。 */
  realtime: boolean;
  count?: number;
  pagination?: PaginationMeta;
  truncated?: boolean;
  page_note?: string | null;
  benchmark_trade_date?: string | null;
  benchmark_anchor_date?: string | null;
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
  is_final?: boolean;
}

export interface KlineFact {
  code: string;
  period: string;
  adjust: string;
  count: number;
  bars: KlineBar[];
}

/** 分时一根 bar：`bar_time` 是结束时刻（09:31 这根覆盖 09:30–09:31）。 */
export interface MinuteBarItem {
  bar_time: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: number;
  amount: string | null;
}

/** 个股分时：历史日读库时 `klt` 可能是 5（库里只存 5 分钟线），如实透出。 */
export interface MinuteFact {
  code: string;
  trade_date: string;
  klt: number;
  bars: MinuteBarItem[];
  /** 昨收（分时图基准线）；取不到是 null，不是 0。 */
  prev_close: string | null;
  source: string;
}

export interface IndexKlineFact {
  index: string;
  period: string;
  count: number;
  bars: KlineBar[];
}

/** 指数快照（顶栏指数带与首页指数卡共用）。 */
export interface IndexSnapshotItem {
  key: string;
  name: string;
  price: number | null;
  change: number | null;
  /** 涨跌幅，ratio（0.0467 = 4.67%），展示走 `formatRatioPct`。 */
  change_pct: number | null;
  as_of: string | null;
  source: string | null;
  /** true = 最新一根不是今天（`as_of` 就是数据日），展示要标「截至 MM-DD」 */
  stale: boolean;
}

/** 外盘指数（缺数据时 unavailable=true，绝不换标的）。 */
export interface OverseasItem {
  name: string;
  price: number | null;
  /** 涨跌幅，ratio（0.0467 = 4.67%），展示走 `formatRatioPct`。 */
  change_pct: number | null;
  us_date: string | null;
  source: string | null;
  unavailable: boolean;
}

export interface IndexSnapshotFact {
  trade_date: string;
  session: "auction" | "trading" | "closed";
  indexes: IndexSnapshotItem[];
  overseas: OverseasItem[];
}

/** 个股 / 板块搜索结果（价格缺失为 null）。 */
export interface MarketSearchStock {
  code: string;
  name: string;
  board: string | null;
  is_st: boolean | null;
  price: string | number | null;
  change_pct: string | number | null;
}

export interface MarketSearchSector {
  sector_code: string;
  sector_name: string;
  kind: string | null;
  change_pct: string | number | null;
  main_net: string | number | null;
  trade_date: string | null;
}

export interface MarketSearchFact {
  q: string;
  stocks: MarketSearchStock[];
  sectors: MarketSearchSector[];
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
  board_count: number;
  zt_stat: string | null;
  seal_ratio: string | null;
  float_cap: string | null;
  amount: string | null;
  price: string | null;
  change_pct: string | null;
  sector: string | null;
  as_of: string;
  ingested_at: string;
  source: string;
}

export interface LadderRung {
  days: number;
  label: string;
  count: number;
  stocks: Array<
    Partial<LadderStockItem> & Pick<LadderStockItem, "code" | "name">
  >;
}

/** 连板天梯：涨停池按 board_count 聚合。 */
export interface LadderFact {
  trade_date: string;
  is_final: boolean;
  count: number;
  max_days: number;
  ladder: LadderRung[];
  notes: string[];
}

/** 可用交易日（倒序，最新在前）：涨停页日期切换器用。 */
export interface LimitUpDatesFact {
  dates: string[];
  count: number;
}

export interface ZtPoolFact {
  pagination?: PaginationMeta;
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
  pagination?: PaginationMeta;
  trade_date: string;
  /** 当日上榜总家数（= pagination.total）；本页条数看 rows/items 的长度。 */
  count: number;
  rows: DragonTigerRow[];
  /** `rows` 的同页别名（agent/MCP 读 items）。 */
  items?: DragonTigerRow[];
  notes: string[];
}

/**
 * 板块资金流水位（net_inflow_pct / net_flow_ratio 都是 ratio，0.0142 = 1.42%）。
 *
 * `flow_derived` 起区分「这一行的资金是谁算的」（item 170）：true = 盘中由本地 Σ成分股
 * 实时算出，看 `net_flow_ratio`；false = 保留上游日频值，`local_gap` 说明算不出的原因。
 * 字段缺失（老后端）按上游看，不要当成「本地算出来但为 0」。
 */
export interface SectorFlowLevel {
  net_inflow_pct?: string | null;
  /** 该行资金是否由本地聚合算出；缺字段 = 老后端 / 非本地口径。 */
  flow_derived?: boolean;
  /** 本地没算出来的原因码（`sector_flow.*`），只在 flow_derived=false 时有。 */
  local_gap?: string | null;
  /** 本地口径的主力净流入占比 = Σmain_net / Σamount（与上游 main_pct 同口径）。 */
  net_flow_ratio?: string | null;
  member_count?: number | null;
  member_flow_count?: number | null;
  member_flow_coverage?: number | null;
  /** 本地这一拍的时点。 */
  local_as_of?: string | null;
  /** 行级其它上游字段（水位 / 涨停家数 …），不逐个声明。 */
  [key: string]: unknown;
}

export interface SectorFlowItem {
  sector_code: string;
  sector_name: string;
  kind?: string;
  /** 资金流为 null 表示上游没有这一行（`flow_missing=true`），不是 0。 */
  net_inflow: string | null;
  change_pct?: string | null;
  amount?: string | null;
  turnover_pct?: string | null;
  up_count?: number | null;
  down_count?: number | null;
  flow_missing?: boolean;
  flow_trade_date?: string | null;
  level: SectorFlowLevel;
  as_of: string | null;
  ingested_at: string | null;
  /** 行来源：local（本地聚合）/ db / eastmoney / sina … */
  source: string;
}

/** 盘中本地聚合这一拍的信息（两档口径的「本地」一侧）。 */
export interface SectorFlowLocal {
  source?: string;
  as_of?: string | null;
  trade_date?: string | null;
  /** boards / derived_boards 是全市场（行业 + 概念）口径，不是当前 kind 的数量。 */
  boards?: number;
  derived_boards?: number;
  requested_codes?: number;
  received_codes?: number;
  code_coverage?: number | null;
  stale_codes?: number;
  failed_batches?: number;
  elapsed_seconds?: number;
  /** 按 gap 原因码计数（当前 kind 的没算出来的板块）。 */
  skipped?: Record<string, number> | null;
}

export interface SectorFlowReconcileKind {
  compared: number;
  mismatched: number;
  max_rel_diff: number | null;
}

/** 收盘后 15:45 的影子对拍摘要（`sector_flow_recon` 留档近 5 个交易日）。 */
export interface SectorFlowReconcile {
  trade_date: string;
  compared: number;
  mismatched: number;
  max_rel_diff?: number | null;
  clean_ratio?: number | null;
  kinds?: Record<string, SectorFlowReconcileKind>;
  history?: {
    trade_date: string;
    kind: string;
    compared: number;
    mismatched: number;
    max_rel_diff: number | null;
  }[];
}

export interface SectorFlowFact {
  pagination?: PaginationMeta;
  kind?: string;
  /** 资金流数据日（上游口径）；盘中本地聚合时可能为空。 */
  trade_date?: string | null;
  level_trade_date?: string | null;
  stale?: boolean;
  count: number;
  missing_count?: number;
  sectors: SectorFlowItem[];
  notes?: string[];
  gap_fields?: string[];
  /** 原始数据源（eastmoney / db / sina / local …），契约只加不改。 */
  data_source?: string;
  /** 二值口径：local = 盘中本地聚合，upstream = 上游；缺字段 = 老后端。 */
  source?: "local" | "upstream";
  local?: SectorFlowLocal | null;
  reconcile?: SectorFlowReconcile | null;
}

/** 个股排序字段（与后端 SORTS 对齐）。 */
export type RankingSort = "change_pct" | "volume" | "amount" | "turnover_rate";

// ---------------------------------------------------------------------------
// trading 接口类型（与 backend/app/trading 领域模型 to_payload 一一对应）
// ---------------------------------------------------------------------------

export type OrderSide = "buy" | "sell";
export type OrderStatus =
  | "submitted"
  | "partial"
  | "filled"
  | "cancelled"
  | "expired";

/** 资金账户（金额均为字符串 Decimal）。 */
export interface TradingAccount {
  id: AccountId;
  principal_id: PrincipalId;
  currency: string;
  initial_capital: string;
  cash: string;
  frozen_cash: string;
  available_cash: string;
  withdrawable_cash: string;
  source: string;
}

/** 账户概览 = 账户 + 实时重估（equity = cash + 持仓市值）。 */
export interface AccountFact extends TradingAccount {
  market_value: string;
  equity: string;
  total_pnl: string;
  positions: PositionItem[];
}

export interface PositionItem {
  code: string;
  name: string | null;
  qty_total: number;
  qty_available: number;
  frozen_qty: number;
  sellable_qty: number;
  cost_price: string;
  last_price: string;
  market_value: string;
  pnl: string;
  quote_as_of: string | null;
  pnl_pct?: string | null;
  /** 本轮累计盈亏 = 浮动 + 已实现（后端 position_metrics） */
  total_pnl?: string | null;
  total_pnl_pct?: string | null;
  /** 本轮已实现（卖出回收 − 卖出股数对应成本） */
  realized_pnl?: string | null;
  /** 摊薄成本 =（含费买入 − 卖出净额）/ 剩余股数，与 cost_price 并存 */
  diluted_cost?: string | null;
  daily_pnl?: string | null;
  daily_pnl_pct?: string | null;
  daily_pnl_date?: string | null;
  daily_pnl_gap?: string | null;
  position_pct?: string | null;
  opened_on?: string | null;
  opened_at?: string | null;
  holding_days?: number | null;
  break_even_pct?: string | null;
  protected_qty?: number;
  unprotected_qty?: number;
  protection?: PositionProtection[];
}

/** 当日清仓的持仓（`qty_total=0`、当天有卖出）：当日盈亏要把它算进去才对得上账户顶部。 */
export interface ClosedPositionItem extends PositionItem {
  /** 当日卖出股数 */
  closed_qty: number;
  /** 当日卖出净额（扣费） */
  closed_net_amount: string;
  /** 当日卖出均价（按净额折算） */
  closed_avg_price: string | null;
  /** 最后一笔卖出成交时间 */
  closed_at: string | null;
}

export interface PositionProtection {
  trigger_id: number;
  kind: string;
  status: string;
  qty: number;
  reserved_qty: number;
  stop_price: string | number | null;
  take_profit_price: string | number | null;
  last_block_reason?: string | null;
}

/** 触发单种类（`trading/domain/trigger.py` 的 `TriggerKind`）。 */
export type TriggerKind =
  | "stop_loss"
  | "take_profit"
  | "oco_stop"
  | "oco_profit"
  | "conditional";

/** 触发单状态（`TriggerStatus`）；子单状态看 `child_order_id`，不是 `OrderStatus`。 */
export type TriggerItemStatus =
  | "pending_fill"
  | "armed"
  | "paused"
  | "firing"
  | "child_live"
  | "filled"
  | "cancelled"
  | "expired"
  | "rejected";

/**
 * 触发单一行（`GET /portfolio/trigger`，后端 `protection.trigger_payload`）。
 *
 * `stop_price` / `take_profit_price` 是同一个 `trigger_spec.value` 按比较方向拆出来的
 * 两个字段（`lte` → stop，`gte` → take_profit），两者都可能为 null。
 */
export interface TriggerItem {
  trigger_id: number;
  account_id: AccountId;
  agent_id: string | null;
  code: string;
  name?: string | null;
  side: OrderSide;
  kind: TriggerKind;
  status: TriggerItemStatus;
  qty: number;
  reserved_qty: number;
  oco_group: string | null;
  oco_role: "stop" | "profit" | null;
  parent_order_id: number | null;
  child_order_id: number | null;
  fire_seq: number;
  retry_count: number;
  stop_price: string | null;
  take_profit_price: string | null;
  trigger_price: string | null;
  action: Record<string, unknown>;
  last_block_reason: string | null;
  last_block_at: string | null;
  armed_at: string | null;
  triggered_at: string | null;
  valid_until: string | null;
  expires_reason: string | null;
  reason: string;
  created_at: string;
}


export interface OrderItem {
  name?: string | null;
  id: number;
  account_id: AccountId;
  code: string;
  side: OrderSide;
  price: string;
  qty: number;
  filled_qty: number;
  remaining_qty: number;
  avg_fill_price: string | null;
  status: OrderStatus;
  reason: string;
  submitted_at: string;
  filled_at: string | null;
  cancelled_at: string | null;
  expired_at: string | null;
  /**
   * 09:15–09:30 提交的委托先进竞价池：09:25 按开盘价一次性撮合，
   * 09:25–09:30 的暂存到 09:30 转连续竞价（后端 `Order.to_payload()` 同名字段）。
   */
  auction_pending?: boolean;
}

export interface TradeItem {
  name?: string | null;
  id: number;
  order_id: number;
  code: string;
  side: OrderSide;
  price: string;
  qty: number;
  amount: string;
  fee: string;
  commission: string;
  stamp_tax: string;
  transfer_fee: string;
  traded_at: string;
}

/** 下单返回 = 委托 + 账户快照 + 预估费/剩余冻结。 */
export interface OrderFact extends OrderItem {
  account: TradingAccount;
  est_fee: string;
  frozen_remaining: string;
  duplicate?: boolean;
}

/**
 * `GET /portfolio/accounts` 的一行（agent 通道账户清单）。
 *
 * `scope=owner` 时同一 owner 名下**其他 agent** 的账户也会出现，条目本身不带归属 agent，
 * 要区分来源得自己按 agent 的绑定集合做差集（后端只回账户维度）。
 */
export interface PortfolioAccountItem {
  account_id: AccountId;
  name: string;
  source: string;
  contest_id: number | null;
  cash: string;
  equity: string;
  position_count: number;
  /** 不传 `account_id` 时命中的那个户（只可能是个人户）。 */
  is_default: boolean;
  rules: Record<string, unknown>;
  playbook_id: number | null;
  playbook_key: string | null;
  playbook_source: "account" | "agent_fallback" | null;
}

/** 个股详情附加字段（东财 ulist；腾讯/新浪没有这些列时整套为 null）。 */
export interface StockExtras {
  code: string;
  turnover_rate: string | null;
  volume_ratio: string | null;
  pe_ttm: string | null;
  pb: string | null;
  float_cap: string | null;
  total_cap: string | null;
  main_net: string | null;
  industry: string | null;
}

/** 龙虎榜席位。 */
export interface LhbSeatRow {
  name: string;
  side: string;
  buy: string;
  sell: string;
  net: string;
  seat_type: string;
  seat_code?: string | null;
  alias?: string | null;
  grade?: string | null;
  tags?: string[];
  total_buy_rio?: string | null;
  rise_prob_3d?: string | null;
}

/** 买一/卖一（含游资别名）。 */
export interface LhbTopSeat {
  name: string;
  seat_code: string | null;
  seat_type: string;
  alias: string | null;
  grade?: string | null;
  tags?: string[];
  amount: string;
}

/** 龙虎榜明细基础字段（`/market/lhb/detail` 每条记录；个股详情页拿到的是装饰后的 `LhbDetailRow`）。 */
export interface LhbDetail {
  code: string;
  name: string;
  trade_date: string;
  close_price: string;
  change_pct: string;
  turnover_rate: string;
  accum_amount: string;
  net_buy: string;
  buy_inst: string;
  sell_inst: string;
  reason: string;
  seats_buy: LhbSeatRow[];
  seats_sell: LhbSeatRow[];
  as_of: string;
  ingested_at: string;
  source: string;
}

/** 龙虎榜记录 + 派生列（后端 enrich_lhb_rows 输出）。
 *
 * 四个净额都是**前五席位口径**，与派生表 `lhb_stock_stat` 同算法（跨买卖两榜按
 * 「完全相同行」去重）：`inst_net`/`north_net` 按席位类型求和；`active_net` 是活跃
 * 席位（评级 S/A/B）子集的同口径净额；`normal_net` 是**全部普通营业部席位（含活跃
 * 席位）直接求和**，不再是「净买额 − 机构 − 北向 − 游资」的残差——四列不构成净买额
 * 的拆分。没有对应席位时后端返回 `null`（页面显示「—」），不是 0。
 */
export interface LhbDetailRow extends LhbDetail {
  trade_id?: string;
  trade_market?: string | null;
  buy_amt?: string;
  sell_amt?: string;
  is_primary?: boolean;
  inst_net?: string | null;
  north_net?: string | null;
  active_net?: string | null;
  normal_net?: string | null;
  net_ratio?: string | null;
  top_buy?: LhbTopSeat | null;
  top_sell?: LhbTopSeat | null;
}

/** 龙虎榜日期条。 */
export interface LhbDateRow {
  trade_date: string;
  net_amt: string | null;
  inst_net_amt: string | null;
  lhb_count: number | null;
  capital_state: string | null;
}

export interface LhbDatesFact {
  count: number;
  dates: LhbDateRow[];
}

/** 活跃席位画像（lhb_seat_stats）。 */
export interface LhbSeatStat {
  seat_code: string;
  seat_name: string;
  as_of_date: string;
  window_days: number | null;
  n_buy: number | null;
  n_sell: number | null;
  net_sum: string | null;
  ret1_mean: string | null;
  ret3_mean: string | null;
  win1: string | null;
  lianban_hit: string | null;
  score: string | null;
  grade: string | null;
  tags: string[] | null;
}

export interface LhbSeatsFact {
  count: number;
  seats: LhbSeatStat[];
}

/** 资金画像（游资别名汇总）。 */
export interface LhbProfileRow {
  alias: string;
  alias_type: string;
  style: string | null;
  description: string | null;
  seat_count: number | null;
  window_days: number | null;
  n_buy: number | null;
  n_sell: number | null;
  net_sum: string | null;
  ret1_mean: string | null;
  ret3_mean: string | null;
  win1: string | null;
  lianban_hit: string | null;
  activity_rank: number | null;
  score: string | null;
  grade: string | null;
  tags: string[] | null;
}

export interface LhbProfilesFact {
  count: number;
  profiles: LhbProfileRow[];
}

/** 涨停原因（同花顺涨停揭秘）。 */
export interface ZtReasonRow {
  trade_date: string;
  code: string;
  name: string;
  reason: string | null;
  tags: string[];
  limit_up_type: string | null;
  high_days: string | null;
  first_seal: string | null;
  source: string;
}

/** 个股详情聚合：行情 + 估值资金 + 涨停身份 + 龙虎榜身份。 */
export interface StockProfileFact {
  quote: Quote;
  extras: StockExtras | null;
  traits: { board: string; is_st: boolean; industry: string | null };
  concepts?: StockProfileConcept[];
  concept_count?: number | null;
  limit_up: (ZtStock & { trade_date?: string }) | null;
  // 详情接口走与 /market/lhb/detail 同一条装饰链路，返回的是带四净额/top 的行。
  lhb: (LhbDetailRow & { trade_date?: string }) | null;
  zt_reason: (ZtReasonRow & { trade_date?: string }) | null;
  notes: string[];
}

export interface StockProfileConcept {
  board_code: string;
  board_name: string;
  kind: string;
  dynamic: boolean;
}

/** 盘面情绪（GET /market/emotion）。比例字段是 ratio，0.05 = 5%。 */
export interface WeatherCell {
  key: string;
  label: string;
  value: string;
  state: "good" | "mid" | "bad";
  hint: string;
}

export interface LadderStockItem {
  code: string;
  name: string;
  price: string | null;
  change_pct: string | null;
  seal_ratio: string | null;
  first_limit_time: string | null;
  last_limit_time?: string | null;
  seal_amount?: string | null;
  board_count?: number | null;
  break_count?: number | null;
  sector?: string | null;
  zt_stat?: string | null;
  reason?: string | null;
  tags?: string[] | null;
}

export interface LadderLevelItem {
  days: number;
  label: string;
  count: number;
  stocks: LadderStockItem[];
}

export interface EmotionFact {
  trade_date: string;
  zt_count: number;
  zb_count: number;
  dt_count: number;
  max_board: number;
  zb_rate: string | null;
  promote_rate: string | null;
  premium_avg: string | null;
  sentiment: "冰点" | "退潮" | "震荡" | "修复" | "高潮" | "unknown";
  metrics: Record<string, string | null>;
  weather: WeatherCell[];
  ladder: LadderLevelItem[];
  warnings: string[];
}

export interface EmotionPoint {
  trade_date: string;
  zt_count: number | null;
  zb_count: number | null;
  dt_count: number | null;
  zb_rate: string | null;
  max_board: number | null;
  sentiment: string | null;
}

export interface MarginFact {
  trade_date: string;
  margin_balance: string | null;
  margin_finance: string | null;
  margin_securities: string | null;
}

export interface ThemeRow {
  trade_date: string;
  theme: string;
  zt_count: number | null;
  max_board: number | null;
  board_sum: string | null;
  codes: string | null;
}

export interface OverseasRow {
  secid: string;
  label: string;
  us_date: string | null;
  close: string | null;
  change_pct: string | null;
}

export interface LhbMarketRow {
  trade_date: string;
  lhb_count: number | null;
  net_amt: string | null;
  inst_net_amt: string | null;
  active_net_amt: string | null;
  capital_score: number | null;
  capital_state: string | null;
  top_net: string | null;
}

export interface BoardHistoryFact {
  emotion: EmotionPoint[];
  margin: MarginFact | null;
  themes: ThemeRow[];
  overseas: OverseasRow[];
  lhb_market: LhbMarketRow[];
}

/** 炸板/跌停池（行情首页右侧小卡只需最小字段）。 */
export interface PoolRow {
  code: string;
  name: string;
  price: string | null;
  change_pct: string | null;
  break_count?: number | null;
  open_times?: number | null;
  limit_days?: number | null;
  days?: number | null;
  turnover_pct?: string | null;
  sector?: string | null;
}

export interface PoolFact {
  pagination?: PaginationMeta;
  trade_date: string | null;
  count: number;
  stocks: PoolRow[];
}

export interface SealSlot {
  slot: string;
  count: number;
  seal_amount: number;
  avg_seal_ratio: number;
  late: number;
}

export interface SealTopRow {
  code: string;
  name: string | null;
  seal_amount: string | null;
  seal_ratio: string | null;
  board_count: number | null;
}

export interface SealFact {
  trade_date: string | null;
  slots: SealSlot[];
  top: SealTopRow[];
}

export interface SectorWaterRow {
  board_code: string;
  board_name: string;
  share: number;
  crowd: number | null;
  amount: string | null;
  rank: number;
}

export interface SectorWaterFact {
  kind: string;
  trade_date: string | null;
  boards: SectorWaterRow[];
}

export interface AuctionRow {
  code: string;
  name: string | null;
  auction_price: string | null;
  prev_close: string | null;
  change_pct: string | null;
  limit_up: string | null;
  is_limit: boolean;
  auction_volume: number | null;
  auction_amount: string | null;
  match_ratio: string | null;
  captured_at: string | null;
}

export interface AuctionSummary {
  count: number;
  counts: {
    up5: number;
    up3: number;
    up0: number;
    flat: number;
    down0: number;
    down3: number;
    down5: number;
  };
  avg_pct: number | null;
  amount: string;
  snapshot_rows: number;
  is_snapshot: boolean;
  limit_count: number;
  up_ratio: number;
}

export interface AuctionBoardFact {
  pagination?: PaginationMeta;
  items?: AuctionRow[];
  trade_date: string | null;
  summary: AuctionSummary;
  rows: AuctionRow[];
}

/** 五档一档：`[价, 量]`；两端都缺时后端给 null。 */
export type AuctionProcessLevel = [price: string | null, volume: number | null] | null;

/** 竞价过程一帧（09:15–09:25 逐帧虚拟匹配；价格/金额是 Decimal 字符串）。 */
export interface AuctionProcessFrame {
  t: string | null;
  match_price: string | null;
  match_volume: number | null;
  match_amount: string | null;
  unmatched_volume: number | null;
  unmatched_side: "bid" | "ask" | null;
  bid1: AuctionProcessLevel;
  ask1: AuctionProcessLevel;
  prev_close: string | null;
  change_pct: string | null;
}

export interface AuctionProcessJump {
  before: string | null;
  after: string | null;
  delta_pct: string | null;
}

export interface AuctionProcessSummary {
  first_price: string | null;
  last_price: string | null;
  high: string | null;
  low: string | null;
  jump_at_0920: AuctionProcessJump;
  peak_volume: number | null;
  touched_limit_up: boolean | null;
}

export interface AuctionProcessFact {
  code: string;
  name: string | null;
  trade_date: string;
  frame_count: number;
  expected_frames: number;
  frames: AuctionProcessFrame[];
  summary: AuctionProcessSummary;
}

/** 板块榜行（本地库；share 为同 kind 成交额占比 0..1，rank_pct 为当日 share 的横截面名次归一化）。 */
export interface SectorBoardRow {
  board_code: string;
  board_name: string;
  kind: string;
  trade_date: string;
  amount?: string | null;
  share: number | null;
  crowd?: number | null;
  change_pct?: string | null;
  up_count?: number | null;
  down_count?: number | null;
  main_net?: string | null;
  zt_count?: number | null;
  rank: number;
  rank_pct: number;
}

export interface SectorBoardFact {
  pagination?: PaginationMeta;
  kind: string;
  trade_date: string | null;
  count: number;
  boards: SectorBoardRow[];
  coverage?: { total: number; quoted: number; missing: number } | null;
  notes?: string[];
  /** 数据日不是今天（历史回看/上游日频落后）。当天实时行恒为 false。 */
  stale?: boolean;
  /**
   * 数据来源：`sector_flow_tick` 表示当天行从盘中资金流快照现算（实时），
   * 其它值/缺省为日频落库。响应时点在 `ToolResult.as_of`，实时行对应 `captured_at`。
   */
  data_source?: string | null;
  /** 采集口径：`local`（本地快照）/ `upstream`（上游直连）。 */
  source?: string | null;
  /** 实时行的报价采集时点（`data_source=sector_flow_tick` 时有值）。 */
  captured_at?: string | null;
}

export interface SectorPoolRow {
  board_code: string;
  board_name: string;
  main_net?: string | null;
  main_pct?: string | null;
  change_pct?: string | null;
  trade_date?: string | null;
}

export interface SectorPoolFact {
  kind: string;
  trade_date: string | null;
  inflow: SectorPoolRow[];
  outflow: SectorPoolRow[];
}

export interface SectorProfilePoint {
  trade_date: string;
  share?: string | null;
  amount?: string | null;
  change_pct?: string | null;
  main_net?: string | null;
}

export interface SectorProfileMember {
  code: string;
  name: string;
  board_name?: string | null;
  /** 最新一根日线收盘（不复权原价）；无日线为 null（不填 0）。 */
  price?: string | null;
  /** 涨跌幅，比例（0.0512 = +5.12%）。 */
  change_pct?: string | null;
  /** 成交额（元）。 */
  amount?: string | null;
  /** 该股最后一根日线的交易日；与事实的 trade_date 不同即 stale。 */
  trade_date?: string | null;
  /** 没有日线（B 股/新股/退市太久），价格涨跌幅全空。 */
  quote_missing?: boolean;
  /** 这根日线不是板块最新交易日（停牌或采集滞后）。 */
  stale?: boolean;
  /** 换手率（比例，0.0150 = 1.50%）；当日无日线或无流通股本时为 null。 */
  turnover_pct?: string | null;
}

export interface SectorProfileFact {
  board: {
    board_code: string;
    board_name: string;
    kind: string;
    trade_date: string | null;
    amount?: string | null;
    share?: string | null;
    change_pct?: string | null;
    turnover_pct?: string | null;
    up_count?: number | null;
    down_count?: number | null;
    main_net?: string | null;
    zt_count?: number | null;
  };
  history: SectorProfilePoint[];
  /** 独立的同日成分成交额聚合口径，不与官方历史拼接。 */
  local_history?: (SectorProfilePoint & {
    source: string; member_count: number; priced_count: number; universe_complete: boolean;
  })[];
  history_source?: "sector_daily" | "local_members_daily";
  share_window: { avg?: number | null; last?: number | null };
  flow: SectorProfilePoint[];
  members: SectorProfileMember[];
  member_count: number;
  notes?: string[];
}

/* -------------------- 资讯（marketdata /news，三源同题去重后） -------------------- */

export interface NewsStockTag {
  code: string;
  name?: string | null;
}

export interface NewsSectorTag {
  name: string;
}

/** 来源原始标记：cls 是 C/B/A/S 重要度、wscn 是 score、ths 是颜色，口径不统一，前端不强行解释。 */
export interface NewsTopics {
  level?: string | number | null;
  stocks?: NewsStockTag[] | null;
  sectors?: NewsSectorTag[] | null;
}

export interface NewsItem {
  id: string;
  source: string;
  title: string;
  content?: string | null;
  topics?: NewsTopics | null;
  /** 原文链接；源站给不出稳定地址时为 null（后端不拼假链接）。 */
  url?: string | null;
  /** 平台分级 0=P0 / 1=P1 / 2=P2，与 `topics.level` 的源站重要度不是一回事。 */
  severity?: number | null;
  published_at: string;
}

/** 资讯流分页结果：`count` 是去重后的总条数（= `total`），本页条数看 `news`/`items` 长度。 */
export interface NewsFact {
  count: number;
  /** 以下分页字段可空以兼容只返回 `{count, news}` 的旧调用。 */
  page?: number;
  page_size?: number;
  total?: number;
  total_pages?: number;
  news: NewsItem[];
  /** `news` 的同页别名（agent/MCP 读 items）。 */
  items?: NewsItem[];
}

export interface NewsDayCount {
  date: string;
  count: number;
}

/** 题材榜一项：全范围原始资讯（不去重）里该题材出现的条数。 */
export interface NewsTopicCount {
  name: string;
  count: number;
}

/** 资讯原始统计（**不去重**，库里真实条数）。 */
export interface NewsStatsFact {
  total: number;
  by_source: Record<string, number>;
  by_day: NewsDayCount[];
  /** 题材榜：按 q + 日期范围 + `source` 统计，切媒体时题材分布跟着变。 */
  by_topic: NewsTopicCount[];
}

/* ---------------- 龙头识别打分卡（analysis/candidates） ---------------- */

/** 角色判定，与后端 `analysis/domain/scoring.py` 的 ROLES 一一对应。 */
export type CandidateRole =
  | "真龙"
  | "空间板"
  | "卡位"
  | "跟风"
  | "补涨"
  | "伪龙头"
  | "观察";

/** 各维度得分；`concept` 概念共振 14 分、`industry` 行业共振 8 分（v5 起拆开）；
 * `flow` 是资金流附加分；`lhb` 为龙虎榜附加分（v6 起启用，≤10：净买占上榜成交额 ≥5% 加满，
 * 当日榜 20:30 重评分后才纳入，15:35 首评为 0）。 */
export interface CandidateDims {
  concept?: number;
  industry?: number;
  seal?: number;
  time?: number;
  height?: number;
  break?: number;
  turnover?: number;
  cap?: number;
  flow?: number;
  lhb?: number;
}

/** 候选股命中的一个概念板块（v5 起落库）。 */
export interface CandidateConcept {
  board_code: string;
  board_name: string;
  hits: number;
}

/**
 * 候选股。
 *
 * 注意：`score`/`seal_pct`/`seal_amount`/`turnover`/`float_cap` 在库里是 Numeric，
 * FastAPI 序列化成**十进制字符串**（如 `"82.20"`、`"159198083.00"`），不是 number。
 * 展示前一律走 `lib/format` 的 `toNumber`，不要在渲染里直接 `.toFixed()` 或做算术。
 */
export interface Candidate {
  trade_date: string;
  code: string;
  name: string;
  role: CandidateRole;
  score: string | number;
  board_count: number | null;
  /** 行业（东财 hybk 口径），`sector_zt` 是行业内当日涨停家数。 */
  sector: string | null;
  sector_zt: number | null;
  /** 当日最强概念（按概念内涨停家数取最大），`concept_zt` 是它的涨停家数。 */
  concept: string | null;
  concept_zt: number | null;
  /** 命中的概念，按涨停家数降序，最多 3 个。 */
  concepts: CandidateConcept[] | null;
  /** 封单比，ratio（0.05 = 5%），展示走 `formatRatioPct(v, 2, false)`。 */
  seal_pct: string | number | null;
  seal_amount: string | number | null;
  break_count: number | null;
  /** 换手率，ratio（0.10 = 10%），展示走 `formatRatioPct(v, 2, false)`。 */
  turnover: string | number | null;
  float_cap: string | number | null;
  /** 首次封板时间，后端已格式化成 "HH:MM:SS"。 */
  first_seal: string | null;
  uniboard: boolean | null;
  dims: CandidateDims | null;
  reasons: string[] | null;
  engine_version: string | null;
}

export interface CandidatesFact {
  trade_date: string;
  role: CandidateRole | null;
  count: number;
  /** 该日候选的实际写库时刻（北京时间 ISO）：15:35 首评，20:30 龙虎榜重评分后更新。 */
  scored_at: string | null;
  items: Candidate[];
}
