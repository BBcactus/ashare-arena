/**
 * 纪律反馈请求体：修复必须真的替换标题；清除反例不要求文本但要求明确勾选。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  buildDisciplineFeedbackInput,
  disciplineFeedbackError,
} from "./discipline-feedback.ts";

test("直接纠正：同时发纠正证据与标题 patch，旧习惯不会继续注入", () => {
  const input = buildDisciplineFeedbackInput({
    outcome: "correction",
    text: "  复盘先看依据再看盈亏  ",
    runId: " run-1 ",
    clearAll: false,
  });
  assert.equal(input.outcome, "correction");
  assert.equal(input.correction, "复盘先看依据再看盈亏");
  assert.deepEqual(input.patch, { title: "复盘先看依据再看盈亏" });
  assert.equal(input.run_id, "run-1");
});

test("清除反例：无文本可提交，但必须显式勾选清空", () => {
  const draft = { outcome: "cleared_counterexample" as const, text: "", runId: "", clearAll: false };
  assert.equal(disciplineFeedbackError(draft), "勾选「清除全部反例」");
  assert.equal(disciplineFeedbackError({ ...draft, clearAll: true }), null);
  assert.deepEqual(buildDisciplineFeedbackInput({ ...draft, clearAll: true }), {
    outcome: "cleared_counterexample",
    run_id: "",
    clear_all: true,
  });
});

test("证据/反例：空文本被拦，正常文本落到对应字段", () => {
  assert.equal(
    disciplineFeedbackError({ outcome: "evidence", text: "  ", runId: "", clearAll: false }),
    "写一句这次观察到的结果或反例",
  );
  const evidence = buildDisciplineFeedbackInput({
    outcome: "evidence",
    text: "按计划执行",
    runId: "",
    clearAll: false,
  });
  assert.equal(evidence.summary, "按计划执行");
  assert.equal(evidence.patch, undefined);

  const counterexample = buildDisciplineFeedbackInput({
    outcome: "counterexample",
    text: "追高后次日低开",
    runId: "",
    clearAll: false,
  });
  assert.equal(counterexample.counterexample, "追高后次日低开");
});
