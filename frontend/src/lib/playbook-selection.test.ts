/**
 * 打法多选纯函数的用例（`node --test src/lib/playbook-selection.test.ts`）。
 *
 * 钉住两件事：主用只能有一个；附加清单里不能出现主用（与后端归一同一口径）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  mergeSelectedIds,
  togglePlaybookSelection,
  withoutMain,
} from "./playbook-selection.ts";

test("toggle 勾选与取消不改动其它 id", () => {
  assert.deepEqual(togglePlaybookSelection([3, 9], 11), [3, 9, 11]);
  assert.deepEqual(togglePlaybookSelection([3, 9, 11], 9), [3, 11]);
});

test("已选列表 = 附加 ∪ 主，主不进重复", () => {
  assert.deepEqual(mergeSelectedIds([9, 11], 3), [9, 11, 3]);
  assert.deepEqual(mergeSelectedIds([3, 9], 3), [3, 9]);
  assert.deepEqual(mergeSelectedIds([9], null), [9]);
});

test("提交时主从附加里剔除（主为空则原样）", () => {
  assert.deepEqual(withoutMain([3, 9, 11], 3), [9, 11]);
  assert.deepEqual(withoutMain([3, 9], null), [3, 9]);
});
