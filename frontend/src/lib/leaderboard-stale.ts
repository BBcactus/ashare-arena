import type { LeaderboardRow } from "./competition-types.ts";

/**
 * 排行榜行级估值降级标记的展示口径（后端字段见 `docs/contest-config.md`「估值口径」）。
 *
 * `stale=true` 表示该行当日有持仓没拿到行情、估值退到 `last_price`；它**不是**数据故障。
 * 盘中受 item 375 可见性闸门约束，`stale_codes` 固定为 `[]`（只留布尔），此时 tooltip
 * 只能给不含代码的诚实说明，不能编造标的；收盘/定格后代码恢复。
 */
export interface LeaderboardStaleView {
  /** 仅当 `row.stale === true`。 */
  show: boolean;
  /** 徽标短词：说「降级」而不是「过期/错误」，避免被读成数据坏了。 */
  label: string;
  /** tooltip 文案；不显示时为 null。 */
  detail: string | null;
}

const STALE_LABEL = "行情降级";
/** tooltip 最多列 12 个代码，防止一只持仓很多的账户把浮层撑爆。 */
const MAX_DETAIL_CODES = 12;

export function leaderboardStale(
  row: Pick<LeaderboardRow, "stale" | "stale_codes">,
): LeaderboardStaleView {
  if (row.stale !== true) {
    return { show: false, label: STALE_LABEL, detail: null };
  }
  return {
    show: true,
    label: STALE_LABEL,
    detail: staleDetail(normalizeCodes(row.stale_codes)),
  };
}

/** 按传入顺序去重，顺手丢掉空串；不排序（顺序是后端给的事实顺序）。 */
function normalizeCodes(codes: string[] | undefined): string[] {
  if (!codes?.length) return [];
  const seen = new Set<string>();
  const ordered: string[] = [];
  for (const raw of codes) {
    const code = raw.trim();
    if (!code || seen.has(code)) continue;
    seen.add(code);
    ordered.push(code);
  }
  return ordered;
}

function staleDetail(codes: string[]): string {
  if (codes.length === 0) {
    // 盘中代码级字段被可见性闸门收起；说清「不展示标的」，不暗示代码缺失是故障。
    return "部分持仓当日无行情，估值按最近价计算；盘中不展示具体标的";
  }
  const listed = codes.slice(0, MAX_DETAIL_CODES).join("、");
  const truncated =
    codes.length > MAX_DETAIL_CODES ? ` 等 ${codes.length} 只` : "";
  return `以下标的当日无行情，估值按最近价计算：${listed}${truncated}`;
}