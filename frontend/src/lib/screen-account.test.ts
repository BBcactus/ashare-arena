import assert from "node:assert/strict";
import test from "node:test";

import { accountLimitUpEvidenceText, screenMatchSummary } from "./screen-account.ts";

test("账户规则证据区分命中、完整无命中与资料不足", () => {
  assert.equal(
    accountLimitUpEvidenceText({
      rule_id: 1,
      status: "hit",
      passed: true,
      days: 60,
      min_times: 1,
      hit_dates: ["2026-09-18"],
    }),
    "近 60 个已结束交易日收盘涨停 ≥1 次：命中（2026-09-18）",
  );
  assert.equal(
    accountLimitUpEvidenceText({
      rule_id: 1,
      status: "complete_no_hit",
      failure_reason: "not_met",
      days: 60,
      min_times: 1,
      window_start: "2026-09-17",
      window_end: "2026-12-14",
    }),
    "近 60 个已结束交易日收盘涨停 ≥1 次：不符合，2026-09-17~2026-12-14 内完整无命中",
  );
  assert.equal(
    accountLimitUpEvidenceText({
      rule_id: 1,
      status: "unknown",
      failure_reason: "unverified",
      days: 60,
      min_times: 2,
      insufficient_history: true,
      reason: "上市不足窗口长度",
    }),
    "近 60 个已结束交易日收盘涨停 ≥2 次：待核实，上市不足窗口长度",
  );
});

test("结果行区分指标条件与账户规则通过，不把账户过滤误读为命中 0 条", () => {
  const onlyRule = screenMatchSummary({
    matched: [],
    account_constraints: [{ passed: true }],
  });
  assert.equal(onlyRule.label, "账户规则已通过");
  assert.equal(onlyRule.mobileMetric, "0 条");
  assert.equal(onlyRule.mobileAccount, "已通过 1 条");

  const both = screenMatchSummary({
    matched: [{ field: "limit_up_seal_60d" }, { field: "amount" }],
    account_constraints: [{ passed: true }],
  });
  assert.equal(both.label, "指标条件 2 条 · 账户规则已通过");

  const metricOnly = screenMatchSummary({ matched: [{ field: "amount" }] });
  assert.equal(metricOnly.label, "指标条件 1 条");
  assert.equal(metricOnly.mobileAccount, "未套用");
});
