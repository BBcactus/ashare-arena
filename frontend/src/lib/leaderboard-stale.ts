/**
 * 排行榜行级估值降级标记的展示口径（glossary「估值降级（stale valuation）」、
 * `docs/contest-config.md`「估值口径」）。
 *
 * `stale=true` 表示该行当日有持仓没拿到行情、估值退到 `last_price`；它**不是**行情源故障，
 * 也不改任何名次/奖金/爆仓判定。盘中受 item 375 可见性闸门约束，`stale_codes` 固定为 `[]`
 * （只留布尔），此时 tooltip 只能给不含代码的诚实说明，不能编造标的。
 */
export interface LeaderboardStaleView {
  /** 仅当 `stale === true` 且该行有净值（`equity !== null`）。 */
  show: boolean;
  /** 徽标短词：glossary 规范词「估值降级」。 */
  label: string;
  /** tooltip 文案；不显示时为 null。 */
  detail: string | null;
}

/** glossary 词条「估值降级（stale valuation）」；避免与数据源 failover 的「行情降级链」撞词。 */
export const STALE_LABEL = "估值降级";

/** A 股标的代码：6 位数字。异常字符串不得被描述成「标的」。 */
const STOCK_CODE = /^\d{6}$/;
/** tooltip 最多列 12 个代码，防止一只持仓很多的账户把浮层撑爆。 */
const MAX_DETAIL_CODES = 12;
/** 异常响应防御：只看前 500 条，避免超长数组拖慢渲染。 */
const MAX_INPUT_CODES = 500;

export function leaderboardStale(row: {
  stale?: boolean;
  stale_codes?: string[] | null;
  equity?: string | null;
}): LeaderboardStaleView {
  // 无净值（`equity=null`）时后端正常会给 `stale=false`；矛盾响应下不把「缺净值」
  // 和「估值降级」混成同一件事。严格布尔：非 `true` 一律不显示。
  if (row.stale !== true || row.equity === null) {
    return { show: false, label: STALE_LABEL, detail: null };
  }
  const { codes, rejected } = normalizeCodes(row.stale_codes);
  return { show: true, label: STALE_LABEL, detail: staleDetail(codes, rejected) };
}

/**
 * 只保留合法的 6 位数字代码（先 trim）：去重、保序、不排序（顺序是后端给的事实顺序）。
 * 返回 `rejected` 是被丢弃的非空异常项数，用于在 tooltip 里如实说明「代码不可用」。
 */
function normalizeCodes(raw: unknown): { codes: string[]; rejected: number } {
  if (!Array.isArray(raw)) return { codes: [], rejected: 0 };
  const seen = new Set<string>();
  const codes: string[] = [];
  let rejected = 0;
  for (const item of raw.slice(0, MAX_INPUT_CODES)) {
    if (typeof item !== "string") {
      rejected += 1;
      continue;
    }
    const code = item.trim();
    if (!code) continue;
    if (!STOCK_CODE.test(code)) {
      rejected += 1;
      continue;
    }
    if (seen.has(code)) continue;
    seen.add(code);
    codes.push(code);
  }
  return { codes, rejected };
}

function staleDetail(codes: string[], rejected: number): string {
  if (codes.length === 0) {
    // 盘中可见性闸门（正常）与异常输入（全部代码不可用）都可能走到这里：
    // 前者说「暂不可见」，后者如实给出被丢弃的代码数；都不编造标的、不暗示故障。
    if (rejected > 0) {
      return `部分持仓当日无行情，估值按最近价计算；${rejected} 个代码不可用`;
    }
    return "部分持仓当日无行情，估值按最近价计算；具体标的暂不可见";
  }
  const listed = codes.slice(0, MAX_DETAIL_CODES).join("、");
  const truncated =
    codes.length > MAX_DETAIL_CODES ? ` 等 ${codes.length} 只` : "";
  const rejectedNote = rejected > 0 ? `；另 ${rejected} 个代码不可用` : "";
  return `以下标的当日无行情，估值按最近价计算：${listed}${truncated}${rejectedNote}`;
}
