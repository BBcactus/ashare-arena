/**
 * agent 自设交易规则的**纯展示口径**（后端 `trade_rule`）。
 *
 * 与抓取分离：这里不 import react/query，node --test 可以直测。参数是 `Record<string,
 * unknown>`，界面不能直接把 JSON 摊给用户看——每种规则有自己的读法，集中在这里，
 * 免得用户端、后台、文档三处各写一遍再对不上。
 */

export const RULE_TYPE_LABEL: Record<string, string> = {
  max_position_pct: "单票仓位上限",
  no_buy_after_limit_up: "涨停后禁买",
  forbid_board_buy: "板块禁买",
  stop_loss: "止损线",
  max_orders_per_day: "日频上限",
  require_limit_up_within: "近N日收盘涨停必要条件",
  min_order_amount: "单笔买入金额下限",
  buy_time_window: "买入时间窗",
  min_sell_amount: "单笔卖出金额下限",
};

/** 板块按代码判（`shared/kernel/trading_rules.board_of`）；ST 是戴帽状态，不在这里。 */
export const BOARD_LABEL: Record<string, string> = {
  main: "主板",
  gem: "创业板",
  star: "科创板",
  bse: "北交所",
};

export interface TradeRule {
  id: number | null;
  agent_id: string;
  rule_type: string;
  label: string;
  params: Record<string, unknown>;
  enabled: boolean;
  source: string;
  note: string;
  created_at: string | null;
}

export interface SupportedRuleType {
  rule_type: string;
  label: string;
  params: Record<string, string>;
  example: Record<string, unknown>;
  semantics: string;
}

export interface TradeRulesPayload {
  agent_id: string;
  rules: TradeRule[];
  count: number;
  enabled_count: number;
  supported_types: SupportedRuleType[];
}

/** 一条规则的中文读数：`{score: 20}` 这类参数翻成人话。 */
export function describeRule(rule: TradeRule): string {
  const p = rule.params ?? {};
  switch (rule.rule_type) {
    case "max_position_pct":
      return `单票不超过权益 ${Number(p.max_pct ?? 0)}%`;
    case "no_buy_after_limit_up":
      return "到涨停价不再买入";
    case "forbid_board_buy": {
      const boards = Array.isArray(p.boards) ? p.boards : [];
      const names = boards.map((key) => BOARD_LABEL[String(key)] ?? String(key));
      return names.length ? `不买 ${names.join("、")}` : "不买指定板块";
    }
    case "stop_loss":
      return `持仓跌破成本 ${Number(p.pct ?? 0)}% 不再加仓`;
    case "max_orders_per_day":
      return `当日最多 ${Number(p.max_orders ?? 0)} 笔委托（全部账户合计）`;
    case "require_limit_up_within": {
      const days = Number(p.days ?? 60);
      const minTimes = Number(p.min_times ?? 1);
      const accountIds = Array.isArray(p.account_ids) ? p.account_ids : [];
      const scope =
        accountIds.length > 0
          ? `（仅 ${accountIds.length} 个指定账户）`
          : "（未指定账户，不生效）";
      return `近 ${days} 个已结束交易日收盘涨停 ≥${minTimes} 次才可买入；资料不足待核实${scope}`;
    }
    case "min_order_amount":
      return `单笔买入金额不少于 ${Number(p.min_amount ?? 0)} 元`;
    case "buy_time_window":
      return `仅北京时间 ${String(p.start ?? "--:--")}–${String(p.end ?? "--:--")} 可买入`;
    case "min_sell_amount":
      return `单笔卖出金额不少于 ${Number(p.min_amount ?? 0)} 元`;
    default:
      return JSON.stringify(p);
  }
}

export interface RuleScopeAccount {
  account_id: string;
  name: string;
  archived?: boolean;
}

/**
 * 必要条件规则的作用账户读数：把 `account_ids` 翻成当前绑定账户名，
 * 明确哪些仍生效、哪些已解绑失效（历史保留但不扩大范围）。
 */
export function describeRuleAccountScope(
  rule: TradeRule,
  accounts: RuleScopeAccount[],
): string | null {
  if (rule.rule_type !== "require_limit_up_within") return null;
  const raw = Array.isArray(rule.params?.account_ids) ? rule.params.account_ids : [];
  const ids = raw.map(String);
  if (ids.length === 0) return "作用账户：未指定（不生效）";
  const byId = new Map(accounts.map((account) => [String(account.account_id), account]));
  const bound = ids.filter((id) => byId.has(id));
  const unbound = ids.filter((id) => !byId.has(id));
  const parts: string[] = [];
  for (const id of bound) {
    const account = byId.get(id)!;
    parts.push(`${account.name}${account.archived ? "（已归档）" : ""}`);
  }
  for (const id of unbound) parts.push(`已解绑账户 ${id.slice(0, 8)}（不生效）`);
  const suffix =
    unbound.length > 0
      ? bound.length > 0
        ? `；当前生效 ${bound.length} 个，已失效 ${unbound.length} 个`
        : "；均已解绑，当前不生效"
      : "";
  return `作用账户：${parts.join("、")}${suffix}`;
}
