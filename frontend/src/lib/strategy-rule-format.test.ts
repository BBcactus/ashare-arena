/**
 * 策略规则展示口径回归：标签映射、未知兜底、缺失值不当 0、422 错误提取。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  autoStopReasonLabel,
  extractValidationErrors,
  gateSummaryEntries,
  gateWarningText,
  moneyText,
  pnlText,
  progressPct,
  ratioText,
  ruleStatusLabel,
  ruleStatusTone,
  signalLegLabel,
  signalStatusLabel,
  skipReasonLabel,
  unmetLabel,
} from "./strategy-rule-format.ts";

test("九种规则状态都有中文标签，未知状态回退原始码", () => {
  for (const status of [
    "draft",
    "validated",
    "replay_checked",
    "shadow",
    "active",
    "paused",
    "standby",
    "auto_stopped",
    "retired",
  ]) {
    assert.notEqual(ruleStatusLabel(status), status);
  }
  assert.equal(ruleStatusLabel("active"), "运行中");
  assert.equal(ruleStatusLabel("new_status"), "new_status");
  assert.equal(ruleStatusLabel(null), "—");
  assert.equal(ruleStatusTone("active"), "success");
  assert.equal(ruleStatusTone("auto_stopped"), "danger");
  assert.equal(ruleStatusTone("new_status"), "neutral");
});

test("信号状态 / 腿 / 跳过原因 / 自动停用原因 未知码回退原值", () => {
  assert.equal(signalStatusLabel("placed"), "已发单");
  assert.equal(signalStatusLabel("weird"), "weird");
  assert.equal(signalLegLabel("b"), "开仓买");
  assert.equal(signalLegLabel("z"), "z");
  assert.equal(skipReasonLabel("quote_stale"), "盘口过期");
  assert.equal(skipReasonLabel("unknown_reason"), "unknown_reason");
  assert.equal(autoStopReasonLabel("rejects_limit"), "当日拒单达上限");
  assert.equal(autoStopReasonLabel("x"), "x");
  assert.equal(unmetLabel("shadow.insufficient_evals"), "评估次数不足");
  assert.equal(unmetLabel("other"), "other");
});

test("缺失数值显示「—」，不伪装成 0", () => {
  assert.equal(moneyText(null), "—");
  assert.equal(moneyText(undefined), "—");
  assert.equal(moneyText(""), "—");
  assert.equal(moneyText(0), "¥0.00");
  assert.equal(moneyText("150000.00"), "¥15.00万");
  assert.equal(ratioText(null), "—");
  assert.equal(ratioText(0), "0.0%");
  assert.equal(ratioText(0.125, 2), "12.50%");
  assert.equal(pnlText(null), "—");
  assert.equal(pnlText("0"), "¥0.00");
  assert.equal(pnlText("1234.5"), "+¥1234.50");
  assert.equal(pnlText("-50"), "-¥50.00");
});

test("影子进度百分比夹在 0–100，目标非法返回 null", () => {
  assert.equal(progressPct(900, 1800), 50);
  assert.equal(progressPct(3000, 1800), 100);
  assert.equal(progressPct(0, 20), 0);
  assert.equal(progressPct(5, 0), null);
  assert.equal(progressPct(null, 20), null);
});

test("extractValidationErrors 支持 detail.errors 与 fact.errors，并过滤非对象项", () => {
  assert.deepEqual(extractValidationErrors(null), []);
  assert.deepEqual(extractValidationErrors("bad"), []);
  const fromDetail = extractValidationErrors({
    detail: {
      errors: [{ code: "spec.no_exit", path: "$.exit", message: "缺少退出条件" }],
    },
  });
  assert.equal(fromDetail.length, 1);
  assert.equal(fromDetail[0].code, "spec.no_exit");
  const fromFact = extractValidationErrors({
    fact: { errors: [{ path: "$.universe.codes", message: "不能为空" }, "junk"] },
  });
  assert.deepEqual(fromFact, [
    { code: "spec.invalid", path: "$.universe.codes", message: "不能为空" },
  ]);
});

test("gateSummaryEntries 渲染对象摘要（不把对象直接当 React child），字符串摘要走单行", () => {
  assert.deepEqual(gateSummaryEntries(null), []);
  assert.deepEqual(gateSummaryEntries(undefined), []);
  assert.deepEqual(gateSummaryEntries("历史文本摘要"), [{ label: "摘要", value: "历史文本摘要" }]);
  assert.deepEqual(
    gateSummaryEntries({ exits: 12, win_rate: 0.5, nested: { a: 1 }, missing: null }),
    [
      { label: "exits", value: "12" },
      { label: "win_rate", value: "0.5" },
      { label: "nested", value: '{"a":1}' },
      { label: "missing", value: "—" },
    ],
  );
});

test("gateWarningText 字符串原样、对象转 JSON、空值空串", () => {
  assert.equal(gateWarningText("缺 3 天行情"), "缺 3 天行情");
  assert.equal(gateWarningText({ code: "gap", days: 3 }), '{"code":"gap","days":3}');
  assert.equal(gateWarningText(null), "");
  assert.equal(gateWarningText(undefined), "");
});
