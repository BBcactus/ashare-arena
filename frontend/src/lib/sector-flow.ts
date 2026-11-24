/**
 * 板块资金流「这一行 / 这一页是谁算的」口径（item 169/170）。
 *
 * 后端起 `/market/sector-flow` 有两套口径，同一次响应里逐行混着来：
 * - **盘中**：本地每 5 分钟 Σ成分股算一遍，算出来的行覆盖 `net_inflow`/`change_pct`/`amount`
 *   并把 `level.flow_derived` 标 true；算不出来的行（申万 sw1/sw2、70 个动态板块、成分全 B 股）
 *   原样保留上游值，`level.flow_derived=false` + `level.local_gap` 给原因。
 * - **收盘后 / 首拍缺失**：整页上游日频值（`source="upstream"`），`fact.reconcile` 才有影子对拍。
 *
 * 前端不能只看页面级 `source` 就断定每行都是本地算的，也不能把「本地没算出来」显示成 0 ——
 * 这里把三种来源、行标记、缺失原因都收成纯函数，组件只负责排版（口径见 docs/api-reference.md
 * 的 `/market/sector-flow` 一行）。
 *
 * 本文件零运行时依赖（`node --test` 直接跑，见 `sector-flow.test.ts`）：时间格式化仍走
 * `@/lib/time`，由组件传入已格式化的时点。
 */
import type { SectorFlowFact, SectorFlowItem } from "@/lib/types";

/** 页面级口径：本地聚合 / 上游实时（老后端盘中直连东财）/ 上游日频（库）。 */
export type SectorFlowOrigin = "local" | "upstream_live" | "upstream_day";

/** 来源徽标的主词（时点由调用方拼）。 */
export const SECTOR_FLOW_ORIGIN_LABEL: Record<SectorFlowOrigin, string> = {
  local: "本地实时",
  upstream_live: "上游实时",
  upstream_day: "上游",
};

/**
 * 判来源：只认后端给的 `source`，不猜。
 *
 * `source="upstream"` 再按 `trade_date` 分「日频（有资金流数据日）」与「实时（老后端盘中直连
 * 东财，没有数据日）」——两者都算上游，但一个该显示日期、一个该显示时分。
 */
export function sectorFlowOrigin(
  fact?: SectorFlowFact | null,
): SectorFlowOrigin {
  if (fact?.source === "local") return "local";
  if (fact?.trade_date) return "upstream_day";
  return "upstream_live";
}

export interface SectorFlowStamp {
  origin: SectorFlowOrigin;
  /** 主词：本地实时 / 上游实时 / 上游。 */
  label: string;
  /** 需要按「HH:mm」格式化的时点（本地快照时点 / 上游实时响应的 as_of）。 */
  clockIso: string | null;
  /** 已经是交易日的日期串（上游日频口径），直接显示。 */
  day: string | null;
}

/**
 * 徽标要显示什么时点：
 * - 本地 → 快照时点（`fact.local.as_of`，不是页面 envelope 的 as_of）；
 * - 上游日频 → `fact.trade_date`（资金流数据日，比如 2026-11-23）；
 * - 上游实时 → envelope 的 `as_of`（老后端 wedge 就是此刻）。
 */
export function sectorFlowStamp(
  fact?: SectorFlowFact | null,
  envelopeAsOf?: string | null,
): SectorFlowStamp | null {
  if (!fact) return null;
  const origin = sectorFlowOrigin(fact);
  if (origin === "local") {
    return {
      origin,
      label: SECTOR_FLOW_ORIGIN_LABEL[origin],
      clockIso: fact.local?.as_of ?? envelopeAsOf ?? null,
      day: null,
    };
  }
  if (origin === "upstream_day") {
    return {
      origin,
      label: SECTOR_FLOW_ORIGIN_LABEL[origin],
      clockIso: null,
      day: fact.trade_date ?? null,
    };
  }
  return {
    origin,
    label: SECTOR_FLOW_ORIGIN_LABEL[origin],
    clockIso: envelopeAsOf ?? null,
    day: null,
  };
}

/** 徽标悬停说明：一句白话讲清「这个数是本地算的还是上游给的」。 */
export function sectorFlowStampTitle(fact?: SectorFlowFact | null): string | null {
  if (!fact) return null;
  const origin = sectorFlowOrigin(fact);
  if (origin === "local") {
    const local = fact.local;
    if (!local?.requested_codes) return "本地计算：盘中按成分股资金流聚合";
    const stale = local.stale_codes
      ? `，${local.stale_codes} 只沿用上一拍`
      : "";
    return (
      "本地计算：盘中按成分股资金流聚合" +
      `，成分股覆盖 ${local.received_codes ?? 0}/${local.requested_codes} 只${stale}`
    );
  }
  return origin === "upstream_day"
    ? "上游日频值（每天 15:40 落库）"
    : "上游实时值（东财 clist，本地快照不在有效期内）";
}

/** 本地算不出的原因（`level.local_gap`）→ 人话；未知码原样显示，便于对照日志。 */
export const SECTOR_LOCAL_GAP_LABELS: Record<string, string> = {
  "sector_flow.no_members": "无成分股（申万板块）",
  "sector_flow.no_tradeable_members": "成分股非 A 股 / 停牌",
  "sector_flow.member_flow_missing": "成分股无资金流",
  "sector_flow.member_flow_partial": "成分股资金流覆盖不足",
  "sector_flow.dynamic_members": "动态板块（成分每日重算）",
  "sector_flow.not_in_reference": "不在本地板块名单",
  "sector_flow.not_derived": "本地未算出",
};

export function localGapLabel(code?: string | null): string | null {
  if (!code) return null;
  return SECTOR_LOCAL_GAP_LABELS[code] ?? code;
}

/** 本地这一拍覆盖了多少个板块（`boards`/`derived_boards` 是全市场口径，两档 tab 共用）。 */
export function localCoverageNote(fact?: SectorFlowFact | null): string | null {
  if (!fact || sectorFlowOrigin(fact) !== "local") return null;
  const local = fact.local;
  if (!local || typeof local.boards !== "number" || typeof local.derived_boards !== "number") {
    return "本地计算";
  }
  return `本地计算 ${local.derived_boards}/${local.boards} 个板块`;
}

/** 收盘后的影子对拍一行小字；没有留档（盘中）返回 null，不编造。 */
export function reconcileNote(fact?: SectorFlowFact | null): string | null {
  const recon = fact?.reconcile;
  if (!recon) return null;
  const mismatched = Number(recon.mismatched);
  if (!Number.isFinite(mismatched)) return null;
  return `与上游对拍：误差 >5% 的板块 ${mismatched} 个`;
}

/**
 * 这一行的资金是不是「上游值」。
 *
 * 只有本地口径**已生效**（`fact.source="local"`）时才谈得上「上游值」：盘中算不出来的行
 * 保留上游的数，要标出来；上游口径下整页都是上游值，逐行标是噪音。
 * `flow_derived` 缺字段（老后端）一律当上游，不冒充本地。
 */
export function isUpstreamValueRow(
  item: SectorFlowItem,
  fact?: SectorFlowFact | null,
): boolean {
  if (fact?.source !== "local") return false;
  return item.level?.flow_derived === false;
}

/** 行悬停说明：缺数据 / 上游值 + 原因；本地算出来的行不需要说明。 */
export function rowValueHint(
  item: SectorFlowItem,
  fact?: SectorFlowFact | null,
): string | null {
  if (item.flow_missing || item.net_inflow === null || item.net_inflow === undefined) {
    return "无资金流数据（上游没给这一行），不是 0";
  }
  if (!isUpstreamValueRow(item, fact)) return null;
  const gap = localGapLabel(item.level?.local_gap);
  return gap ? `上游值：${gap}` : "上游值：本地未算出";
}

/** 主力净流入占比：本地口径优先 `net_flow_ratio`，上游口径是 `net_inflow_pct`。 */
export function rowFlowRatio(item: SectorFlowItem): string | null {
  const ratio = item.level?.net_flow_ratio ?? item.level?.net_inflow_pct;
  return ratio === undefined ? null : ratio;
}
