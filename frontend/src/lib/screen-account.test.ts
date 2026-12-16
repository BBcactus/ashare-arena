import assert from "node:assert/strict";
import test from "node:test";

import { accountLimitUpEvidenceText } from "./screen-account.ts";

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
