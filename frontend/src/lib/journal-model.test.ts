/**
 * 交易日志展示口径（`journal-model.ts`）单测：标签、unknown 不写 0、
 * 三块（实际事实 / 事后反事实）行文本，以及复盘摘要。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  actualRows,
  COUNTERFACTUAL_STATUS_LABEL,
  counterfactualRows,
  JOURNAL_DECISION_LABEL,
  JOURNAL_ERROR_TYPE_LABEL,
  JOURNAL_VERDICT_LABEL,
  journalCardCounts,
  journalPlaybookLabel,
  journalReviewSummaryText,
  marketSnapshotText,
  pctText,
  sampleStatusLabel,
} from "./journal-model.ts";
import type { JournalActual, JournalCounterfactual } from "./journal-types.ts";

function actual(overrides: Partial<JournalActual> = {}): JournalActual {
  return {
    perspective: "actual",
    status: "ok",
    source: "oms_order+oms_trade",
    order_id: 101,
    filled: true,
    filled_qty: 100,
    avg_fill_price: 10.06,
    filled_amount: 1006,
    fees: 5.05,
    trade_count: 1,
    first_fill_date: "2026-12-01",
    open_qty: 100,
    open_avg_cost: 10.1105,
    realized_pnl: 0,
    floating_pnl: 88.95,
    floating_pnl_basis: "latest_close(2026-12-05) vs fifo_avg_cost",
    unknown: [],
    ...overrides,
  };
}

function counterfactual(
  overrides: Partial<JournalCounterfactual> = {}
): JournalCounterfactual {
  return {
    perspective: "post_hoc",
    note: "事后视角（post-hoc）：使用决策日之后的行情复盘，决策当时不可知",
    status: "ok",
    decision: "buy",
    code: "600519",
    decision_date: "2026-12-01",
    horizon_days: 3,
    price_basis: "raw",
    reference_price: 10.06,
    reference_basis: "actual_fill",
    reference_date: "2026-12-01",
    decision_day_close: 10.1,
    fill_vs_decision_close_pct: null,
    slippage_pct: -0.396,
    window: {
      start_date: "2026-12-01",
      end_date: "2026-12-03",
      bars: 3,
      requested_bars: 3,
    },
    max_favorable_excursion_pct: 5.37,
    max_adverse_excursion_pct: -1.79,
    end_close: 10.5,
    return_pct: 4.37,
    continue_hold_return_pct: 4.37,
    unknown: [],
    computed_at: "2026-12-05T00:00:00+00:00",
    ...overrides,
  };
}

function valueOf(
  rows: ReturnType<typeof actualRows>,
  label: string
): string | undefined {
  return rows.find((row) => row.label === label)?.value;
}

test("标签表：四类决策、四类 verdict、八类错误类型齐全且不漂移", () => {
  assert.equal(JOURNAL_DECISION_LABEL.buy, "买入");
  assert.equal(JOURNAL_DECISION_LABEL.watch, "观望");
  assert.equal(JOURNAL_VERDICT_LABEL.wrong, "错");
  assert.equal(Object.keys(JOURNAL_ERROR_TYPE_LABEL).length, 8);
  assert.equal(JOURNAL_ERROR_TYPE_LABEL.missed_opportunity, "错过机会");
  assert.equal(COUNTERFACTUAL_STATUS_LABEL.unknown, "行情不足（unknown）");
  assert.equal(sampleStatusLabel("insufficient"), "样本不足");
  assert.equal(sampleStatusLabel("preliminary"), "初步");
  assert.equal(sampleStatusLabel("ok"), "可用");
});

test("打法版本：key@vN；没 key 显示 —", () => {
  assert.equal(
    journalPlaybookLabel({ playbook_key: "daban", playbook_version: 2 }),
    "daban@v2"
  );
  assert.equal(
    journalPlaybookLabel({ playbook_key: "daban", playbook_version: null }),
    "daban"
  );
  assert.equal(
    journalPlaybookLabel({ playbook_key: null, playbook_version: null }),
    "—"
  );
});

test("市场特征快照：未记录/unknown 明说，不当成 0；有数据按键值展开", () => {
  assert.equal(marketSnapshotText(null), "未记录（unknown）");
  assert.equal(
    marketSnapshotText({ status: "unknown" }),
    "未记录（unknown）"
  );
  assert.equal(
    marketSnapshotText({ status: "provided", data: {} }),
    "未记录（unknown）"
  );
  assert.equal(
    marketSnapshotText({
      status: "provided",
      data: { market_stage: "repair", limit_up_count: 45 },
    }),
    "market_stage=repair · limit_up_count=45"
  );
});

test("百分点文本：带符号、null 显示 —", () => {
  assert.equal(pctText(5), "+5.00%");
  assert.equal(pctText(-1.5), "-1.50%");
  assert.equal(pctText(null), "—");
  assert.equal(pctText(undefined), "—");
});

test("实际事实行：成交回读数值 + 未关联/未知不编造", () => {
  const rows = actualRows(actual());
  assert.equal(valueOf(rows, "关联订单"), "#101");
  assert.equal(valueOf(rows, "成交状态"), "已成交");
  assert.equal(valueOf(rows, "成交数量"), "100 股");
  assert.equal(valueOf(rows, "成交均价"), "10.06");
  assert.equal(valueOf(rows, "成交金额"), "1006.00");
  assert.equal(valueOf(rows, "费用"), "5.05");
  assert.equal(valueOf(rows, "持仓成本"), "10.11");
  assert.equal(valueOf(rows, "已实现盈亏"), "0.00");
  assert.equal(valueOf(rows, "浮动盈亏"), "+88.95");

  const unfilled = actualRows(
    actual({ filled: false, filled_qty: 0, fees: 0, filled_amount: 0 })
  );
  assert.equal(valueOf(unfilled, "成交状态"), "未成交");

  const unknown = actualRows(
    actual({
      status: "unknown",
      order_id: null,
      filled: null,
      filled_qty: null,
      avg_fill_price: null,
      filled_amount: null,
      fees: null,
      open_qty: null,
      open_avg_cost: null,
      realized_pnl: null,
      floating_pnl: null,
    })
  );
  assert.equal(valueOf(unknown, "关联订单"), "未关联");
  assert.equal(valueOf(unknown, "成交状态"), "未知（无成交记录）");
  assert.equal(valueOf(unknown, "成交均价"), "—");
  assert.equal(valueOf(unknown, "浮动盈亏"), "—");
});

test("事后反事实行：买入看继续持有收益与滑点；观望看机会；卖出看避开跌幅", () => {
  const buy = counterfactualRows(counterfactual());
  assert.equal(valueOf(buy, "参考口径"), "实际成交价");
  assert.equal(valueOf(buy, "最大浮盈"), "+5.37%");
  assert.equal(valueOf(buy, "最大浮亏"), "-1.79%");
  assert.equal(valueOf(buy, "继续持有收益"), "+4.37%");
  assert.equal(valueOf(buy, "成交滑点"), "-0.40%");
  assert.equal(
    valueOf(buy, "窗口"),
    "2026-12-01 ~ 2026-12-03（3/3 根日线）"
  );

  const watch = counterfactualRows(
    counterfactual({
      decision: "watch",
      reference_basis: "next_open",
      opportunity_return_pct: 3,
      would_have_gained: true,
      slippage_pct: null,
    })
  );
  assert.equal(valueOf(watch, "参考口径"), "次日开盘价");
  assert.equal(valueOf(watch, "机会收益"), "+3.00%");
  assert.equal(valueOf(watch, "若当时买入"), "是");
  assert.equal(valueOf(watch, "成交滑点"), undefined);

  const sell = counterfactualRows(
    counterfactual({ decision: "sell", avoided_pct: 2.5, slippage_pct: null })
  );
  assert.equal(valueOf(sell, "避开跌幅"), "+2.50%");
});

test("复盘摘要：未复盘 / verdict + 错误类型 + 非 ok 反事实状态", () => {
  assert.equal(journalReviewSummaryText(null), "未复盘");
  assert.equal(
    journalReviewSummaryText({
      verdict: "right",
      error_type: null,
      counterfactual_status: "ok",
      reviewed_at: "2026-12-05T00:00:00+00:00",
    }),
    "对"
  );
  assert.equal(
    journalReviewSummaryText({
      verdict: "wrong",
      error_type: "entry_timing",
      counterfactual_status: "partial",
      reviewed_at: "2026-12-05T00:00:00+00:00",
    }),
    "错 · 入场时机 · 部分行情"
  );
  assert.equal(
    journalReviewSummaryText({
      verdict: "unknown",
      error_type: "other",
      counterfactual_status: "unknown",
      reviewed_at: "2026-12-05T00:00:00+00:00",
    }),
    "未判定 · 其他 · 行情不足（unknown）"
  );
});

test("日志卡计数：总览与已复盘/待复盘同口径（>100 条也不靠第一屏 items 数）", () => {
  // 第一屏只有 2 条且都没复盘，但全量 total=250，已复盘 40、待复盘 210
  const fact = {
    items: [
      { review_summary: null },
      { review_summary: null },
    ] as never,
    total: 250,
    reviewed_total: 40,
    pending_total: 210,
  };
  const counts = journalCardCounts(fact);
  assert.deepEqual(counts, { total: 250, reviewed: 40, pending: 210 });
  assert.equal(counts.reviewed + counts.pending, counts.total);
});

test("日志卡计数：旧响应缺 reviewed_total/pending_total 时才按 items 回退", () => {
  const fact = {
    items: [{ review_summary: null }, { review_summary: { verdict: "right" } }],
    total: 2,
  } as never;
  assert.deepEqual(journalCardCounts(fact), {
    total: 2,
    reviewed: 1,
    pending: 1,
  });
  assert.deepEqual(journalCardCounts({ items: [], total: 0 } as never), {
    total: 0,
    reviewed: 0,
    pending: 0,
  });
});
