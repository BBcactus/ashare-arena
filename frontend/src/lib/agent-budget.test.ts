/**
 * 运行预算的提交口径：只发改过的键、空 = 回落默认、非法值不发。
 *
 * 为什么单独钉住：这个面板一次改四项，**发错一个键就会把别的上限悄悄改掉**
 * （后端 PATCH 是部分更新，`null` 还是「删掉这项」）。回归不会报错，只会让
 * 预算静默变样，所以用断言钉死。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { diffBudget, toBudgetDraft, type BudgetDraft } from "./agent-budget.ts";

const FULL = {
  max_wakes_per_day: 100,
  max_tokens_per_day: 2_000_000,
  quiet_hours: [23, 8] as [number, number],
  coalesce_ms: 0,
};

const draft = (overrides: Partial<BudgetDraft> = {}): BudgetDraft => ({
  ...toBudgetDraft(FULL, 100),
  ...overrides,
});

test("回显：唤醒上限没配时用实际生效值，其余没配就留空", () => {
  assert.deepEqual(toBudgetDraft({}, 60), {
    wakes: "60",
    tokens: "",
    quietStart: "",
    quietEnd: "",
    coalesceMs: "",
  });
  assert.deepEqual(toBudgetDraft(FULL, 60), {
    wakes: "100",
    tokens: "2000000",
    quietStart: "23",
    quietEnd: "8",
    coalesceMs: "0",
  });
});

test("没改就不发任何字段", () => {
  const { changes, errors } = diffBudget(draft(), draft());
  assert.deepEqual(changes, {});
  assert.deepEqual(errors, []);
});

test("只发改过的那一个键，其它原样不动", () => {
  const { changes, errors } = diffBudget(draft(), draft({ tokens: "3000000" }));
  assert.deepEqual(changes, { max_tokens_per_day: 3_000_000 });
  assert.deepEqual(errors, []);
});

test("清空输入框 = 删掉这一项回落默认，不是改成 0", () => {
  const { changes, errors } = diffBudget(
    draft(),
    draft({ tokens: "", quietStart: "", quietEnd: "", coalesceMs: "" }),
  );
  assert.deepEqual(changes, {
    max_tokens_per_day: null,
    quiet_hours: null,
    coalesce_ms: null,
  });
  assert.deepEqual(errors, []);
});

test("静默时段两头一起改，跨零点照发（23–8）", () => {
  const { changes } = diffBudget(
    draft(),
    draft({ quietStart: "1", quietEnd: "6" }),
  );
  assert.deepEqual(changes, { quiet_hours: [1, 6] });
});

test("非法输入进错误、不产生提交", () => {
  const cases: Array<[Partial<BudgetDraft>, RegExp]> = [
    [{ wakes: "-3" }, /唤醒上限要是非负整数/],
    [{ tokens: "1.5" }, /token 上限要是非负整数/],
    [{ quietStart: "24" }, /静默时段两头都得填 0–23 的整点/],
    [{ quietStart: "", quietEnd: "8" }, /静默时段两头都得填 0–23 的整点/],
    [{ coalesceMs: "-1" }, /合并窗口得是不小于 0 的整数/],
  ];
  for (const [patch, pattern] of cases) {
    const { changes, errors } = diffBudget(draft(), draft(patch));
    assert.equal(Object.keys(changes).length, 0, JSON.stringify(patch));
    assert.match(errors.join("；"), pattern, JSON.stringify(patch));
  }
});

test("0 为不限制，保存后回显且区别于清空默认", () => {
  const { changes, errors } = diffBudget(
    draft(),
    draft({ wakes: "0", tokens: "0" }),
  );
  assert.deepEqual(changes, { max_wakes_per_day: 0, max_tokens_per_day: 0 });
  assert.deepEqual(errors, []);
  assert.equal(
    toBudgetDraft({ max_wakes_per_day: 0, max_tokens_per_day: 0 }, 60).wakes,
    "0",
  );
  assert.equal(toBudgetDraft({ max_tokens_per_day: 0 }, 60).tokens, "0");
});
