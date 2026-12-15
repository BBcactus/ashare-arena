/**
 * I34 回归：候选池日期控件空值 = 最新交易日，且结果数据日期必须写出来。
 *
 * 修复前空日期只显示浏览器占位 `yyyy/mm/dd`，摘要里也只有裸日期，
 * 用户分不清「没选日期」和「选了但没数据」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { candidateDateHint, candidateResultSummary } from "./candidate-date-view.ts";

test("日期为空说清默认含义，不让人以为要自己选一天", () => {
  assert.equal(candidateDateHint(""), "默认最新交易日");
  assert.equal(candidateDateHint("2026-06-12"), "历史交易日");
});

test("结果摘要带「数据日期」前缀与条数，避免裸日期被当成查询条件", () => {
  assert.equal(
    candidateResultSummary("2026-06-12", 12, ""),
    "数据日期 2026-06-12 · 12 只",
  );
  assert.equal(
    candidateResultSummary("2026-06-12", 12, "真龙"),
    "数据日期 2026-06-12 · 12 只 · 真龙",
  );
});

test("零只候选也保留日期，空态能区分「这天没有」和「还没生成」", () => {
  assert.equal(
    candidateResultSummary("2026-06-12", 0, ""),
    "数据日期 2026-06-12 · 0 只",
  );
});
