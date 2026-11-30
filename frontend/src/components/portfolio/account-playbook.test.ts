import assert from "node:assert/strict";
import test from "node:test";

import {
  effectiveAccountPlaybookId,
  filterAccountPlaybooks,
} from "./account-playbook.ts";

const items = [
  { id: 1, key: "trend", name: "趋势" },
  { id: 2, key: "mean_revert", name: "均值" },
];

test("账户打法选项遵守白名单，空白名单表示不限制", () => {
  assert.deepEqual(filterAccountPlaybooks(items, ["mean_revert"]), [items[1]]);
  assert.deepEqual(filterAccountPlaybooks(items, []), items);
});

test("账户未设置主打法时回退 agent 主打法", () => {
  assert.equal(effectiveAccountPlaybookId(null, 2), 2);
  assert.equal(effectiveAccountPlaybookId(1, 2), 1);
  assert.equal(effectiveAccountPlaybookId(undefined, undefined), null);
});
