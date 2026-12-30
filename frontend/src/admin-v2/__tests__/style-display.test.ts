/** 风格评估展示口径（纯函数）：低置信/未映射不给数值，指标缺失写 `—`。 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  styleConfidenceLabel,
  styleDeclaredText,
  styleMentorSimilarityText,
  styleMetricRows,
  styleModeLabel,
  styleScoreText,
  styleStatusLabel,
} from "../pages/agents/style-display.ts";

test("导师相似度只在 computed 且数值存在时才显示百分比", () => {
  assert.equal(
    styleMentorSimilarityText({
      alias: "示例导师",
      similarity: 0.734,
      status: "computed",
    }),
    "73%",
  );
  const low = styleMentorSimilarityText({
    alias: "示例导师",
    similarity: null,
    status: "low_confidence",
  });
  assert.equal(low, "映射置信度低");
  assert.doesNotMatch(low, /%/);
  const unmapped = styleMentorSimilarityText({
    alias: null,
    similarity: null,
    status: "unmapped",
  });
  assert.equal(unmapped, "未映射");
  const selfCreated = styleMentorSimilarityText({
    alias: null,
    similarity: null,
    status: "not_applicable",
  });
  assert.match(selfCreated, /不适用/);
  assert.match(selfCreated, /自创/);
  assert.equal(styleMentorSimilarityText(null), "暂无导师基准信息");
});

test("模式 / 状态 / 置信度口径", () => {
  assert.equal(styleModeLabel("apprentice"), "学徒模仿");
  assert.equal(styleModeLabel("self_created"), "自创");
  assert.equal(styleModeLabel("hybrid"), "混合");
  assert.equal(styleModeLabel("incubating"), "孵化中");
  assert.equal(styleStatusLabel("incubating"), "孵化中（不评分）");
  assert.equal(styleStatusLabel("insufficient_sample"), "样本不足");
  assert.equal(styleConfidenceLabel(0.2), "低");
  assert.equal(styleConfidenceLabel(0.6), "中");
  assert.equal(styleConfidenceLabel(0.9), "高");
  assert.equal(styleConfidenceLabel(null), "—");
});

test("声明风格与指标渲染：缺失保持 —，不做猜测", () => {
  assert.equal(styleDeclaredText(null), "尚未声明可评估风格");
  assert.equal(
    styleDeclaredText({ declared: false, labels: [], keywords: [] }),
    "尚未声明可评估风格",
  );
  assert.equal(
    styleDeclaredText({
      declared: true,
      labels: ["short_term", "limit_up"],
      keywords: ["短线", "打板"],
    }),
    "short_term、limit_up（关键词：短线、打板）",
  );

  const rows = styleMetricRows({
    return_pct: -0.02,
    max_drawdown: 0.05,
    trade_count: 6,
    turnover: 1.2,
    top_sector: "电子",
    avg_holding_days: null,
  });
  const byKey = new Map(rows.map((row) => [row.key, row.value]));
  assert.equal(byKey.get("return_pct"), "-2.0%");
  assert.equal(byKey.get("max_drawdown"), "5.0%");
  assert.equal(byKey.get("trade_count"), "6");
  assert.equal(byKey.get("turnover"), "1.20×");
  assert.equal(byKey.get("top_sector"), "电子");
  assert.equal(byKey.get("avg_holding_days"), "—");
  assert.deepEqual(styleMetricRows(null), []);
  assert.equal(styleScoreText(null), "—");
  assert.equal(styleScoreText(0.5), "0.50");
});
