/**
 * 交易日志展示口径（纯函数）：中文标签、当时/实际/事后三块的行文本。
 *
 * 单位口径与 `docs/trade-journal.md` 一致：`*_pct` 是百分点（5.0 = +5%），
 * 缺数据是 null / unknown，展示成 `—` 或「未记录」，不当 0。
 */
import { formatPrice } from "./format.ts";
import type {
  JournalActual,
  JournalCounterfactual,
  JournalDecision,
  JournalEntry,
  JournalErrorType,
  JournalListFact,
  JournalMarketSnapshot,
  JournalReviewSummary,
  JournalVerdict,
} from "./journal-types.ts";

export const JOURNAL_DECISION_LABEL: Record<JournalDecision, string> = {
  buy: "买入",
  sell: "卖出",
  hold: "持有",
  watch: "观望",
};

export const JOURNAL_VERDICT_LABEL: Record<JournalVerdict, string> = {
  right: "对",
  wrong: "错",
  mixed: "部分对",
  unknown: "未判定",
};

export const JOURNAL_ERROR_TYPE_LABEL: Record<JournalErrorType, string> = {
  entry_timing: "入场时机",
  exit_timing: "离场时机",
  position_size: "仓位大小",
  risk_control: "风控纪律",
  thesis_error: "逻辑判断",
  missed_opportunity: "错过机会",
  execution: "执行偏差",
  other: "其他",
};

export const SAMPLE_STATUS_LABEL: Record<string, string> = {
  insufficient: "样本不足",
  preliminary: "初步",
  ok: "可用",
};

export const REFERENCE_BASIS_LABEL: Record<string, string> = {
  actual_fill: "实际成交价",
  next_open: "次日开盘价",
};

export const COUNTERFACTUAL_STATUS_LABEL: Record<string, string> = {
  ok: "可算",
  partial: "部分行情",
  unknown: "行情不足（unknown）",
};

/** 打法版本：`key@vN`；没引用打法或版本给 `—`。 */
export function journalPlaybookLabel(
  entry: Pick<JournalEntry, "playbook_key" | "playbook_version">
): string {
  if (!entry.playbook_key) return "—";
  return entry.playbook_version == null
    ? entry.playbook_key
    : `${entry.playbook_key}@v${entry.playbook_version}`;
}

/** 市场特征快照：没记录/未知一律明说，不编造。 */
export function marketSnapshotText(
  snapshot: JournalMarketSnapshot | null | undefined
): string {
  if (
    !snapshot ||
    snapshot.status !== "provided" ||
    !snapshot.data ||
    Object.keys(snapshot.data).length === 0
  ) {
    return "未记录（unknown）";
  }
  return Object.entries(snapshot.data)
    .map(([key, value]) => {
      const text = typeof value === "string" ? value : JSON.stringify(value);
      return `${key}=${text}`;
    })
    .join(" · ");
}

/** 百分点 → 文本（5.0 → +5.00%）；null → `—`。 */
export function pctText(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined) return "—";
  const num = Number(value);
  if (Number.isNaN(num)) return "—";
  return `${num > 0 ? "+" : ""}${num.toFixed(digits)}%`;
}

function fixedText(
  value: number | string | null | undefined,
  digits = 2
): string {
  if (value === null || value === undefined) return "—";
  const num = Number(value);
  if (Number.isNaN(num)) return "—";
  return num.toFixed(digits);
}

function signedText(
  value: number | string | null | undefined,
  digits = 2
): string {
  if (value === null || value === undefined) return "—";
  const num = Number(value);
  if (Number.isNaN(num)) return "—";
  return `${num > 0 ? "+" : ""}${num.toFixed(digits)}`;
}

export interface JournalRow {
  readonly label: string;
  readonly value: string;
}

/** 「实际事实」行：全部来自订单/成交/持仓/行情事实（不是 agent 手填）。 */
export function actualRows(actual: JournalActual): JournalRow[] {
  const fillState =
    actual.filled === true
      ? "已成交"
      : actual.filled === false
        ? "未成交"
        : "未知（无成交记录）";
  return [
    {
      label: "关联订单",
      value: actual.order_id == null ? "未关联" : `#${actual.order_id}`,
    },
    { label: "成交状态", value: fillState },
    {
      label: "成交数量",
      value: actual.filled_qty == null ? "—" : `${actual.filled_qty} 股`,
    },
    {
      label: "成交均价",
      value:
        actual.avg_fill_price == null ? "—" : formatPrice(actual.avg_fill_price),
    },
    { label: "成交金额", value: fixedText(actual.filled_amount) },
    { label: "费用", value: fixedText(actual.fees) },
    {
      label: "持仓数量",
      value: actual.open_qty == null ? "—" : `${actual.open_qty} 股`,
    },
    {
      label: "持仓成本",
      value:
        actual.open_avg_cost == null
          ? "—"
          : formatPrice(actual.open_avg_cost),
    },
    { label: "已实现盈亏", value: signedText(actual.realized_pnl) },
    { label: "浮动盈亏", value: signedText(actual.floating_pnl) },
  ];
}

/** 「事后视角」行：参考口径 + 窗口 + 最大浮盈/浮亏 + 决策专属机会结果。 */
export function counterfactualRows(cf: JournalCounterfactual): JournalRow[] {
  const rows: JournalRow[] = [
    {
      label: "参考价",
      value:
        cf.reference_price == null ? "—" : formatPrice(cf.reference_price),
    },
    {
      label: "参考口径",
      value: cf.reference_basis
        ? (REFERENCE_BASIS_LABEL[cf.reference_basis] ?? cf.reference_basis)
        : "—",
    },
    { label: "参考日", value: cf.reference_date ?? "—" },
    {
      label: "窗口",
      value: `${cf.window.start_date ?? "—"} ~ ${cf.window.end_date ?? "—"}（${cf.window.bars}/${cf.window.requested_bars} 根日线）`,
    },
    { label: "最大浮盈", value: pctText(cf.max_favorable_excursion_pct) },
    { label: "最大浮亏", value: pctText(cf.max_adverse_excursion_pct) },
    {
      label: "期末收盘",
      value: cf.end_close == null ? "—" : formatPrice(cf.end_close),
    },
    { label: "期末收益", value: pctText(cf.return_pct) },
  ];
  if (cf.decision === "sell") {
    rows.push({ label: "避开跌幅", value: pctText(cf.avoided_pct) });
  } else if (cf.decision === "watch") {
    rows.push(
      { label: "机会收益", value: pctText(cf.opportunity_return_pct) },
      {
        label: "若当时买入",
        value:
          cf.would_have_gained == null
            ? "—"
            : cf.would_have_gained
              ? "是"
              : "否",
      }
    );
  } else {
    rows.push({
      label: "继续持有收益",
      value: pctText(cf.continue_hold_return_pct),
    });
  }
  if (cf.slippage_pct != null) {
    rows.push({ label: "成交滑点", value: pctText(cf.slippage_pct) });
  }
  return rows;
}

/** 列表里的复盘摘要：「错 · 入场时机 · 部分行情」/「未复盘」。 */
export function journalReviewSummaryText(
  summary: JournalReviewSummary | null | undefined
): string {
  if (!summary) return "未复盘";
  const verdict = JOURNAL_VERDICT_LABEL[summary.verdict] ?? summary.verdict;
  const parts = [verdict];
  if (summary.error_type) {
    parts.push(
      JOURNAL_ERROR_TYPE_LABEL[summary.error_type] ?? summary.error_type
    );
  }
  if (summary.counterfactual_status !== "ok") {
    parts.push(
      COUNTERFACTUAL_STATUS_LABEL[summary.counterfactual_status] ??
        summary.counterfactual_status
    );
  }
  return parts.join(" · ");
}

/** 统计分组样本状态标签：不足/初步/可用，避免把 1–2 笔当结论。 */
export function sampleStatusLabel(status: string): string {
  return SAMPLE_STATUS_LABEL[status] ?? status;
}

/** 「我的」页日志卡的日志 / 已复盘 / 待复盘三类计数。 */
export interface JournalCardCounts {
  total: number;
  reviewed: number;
  pending: number;
}

/**
 * 日志卡计数口径：一律取列表接口的全量 total/reviewed_total/pending_total，
 * 不拿第一屏 items 去数已复盘/待复盘（>100 条时三者会对不上）。
 * 仅当旧响应缺这两个字段时才按 items 回退估算。
 */
export function journalCardCounts(
  fact: Pick<JournalListFact, "items" | "total"> &
    Partial<Pick<JournalListFact, "reviewed_total" | "pending_total">>
): JournalCardCounts {
  const items = fact.items ?? [];
  const total = fact.total ?? items.length;
  const reviewed =
    fact.reviewed_total ??
    Math.min(
      items.filter((item) => item.review_summary !== null).length,
      total
    );
  return {
    total,
    reviewed,
    pending: fact.pending_total ?? Math.max(total - reviewed, 0),
  };
}
