import assert from "node:assert/strict";
import test from "node:test";

import {
  filterAccountPlaybooks,
  formatAccountPlaybook,
} from "./account-playbook.ts";

const items = [
  { id: 1, key: "trend", name: "趋势" },
  { id: 2, key: "mean_revert", name: "均值" },
];

test("账户打法选项遵守白名单，空白名单表示不限制", () => {
  assert.deepEqual(filterAccountPlaybooks(items, ["mean_revert"]), [items[1]]);
  assert.deepEqual(filterAccountPlaybooks(items, []), items);
});

test("后端返回 account 来源时显示打法名和账户设定", () => {
  assert.deepEqual(
    formatAccountPlaybook("trend", "account", items),
    { name: "趋势", sourceLabel: "本账户设定", hint: null },
  );
});

test("后端返回 agent_fallback 来源时显示跟随 agent 主打法", () => {
  assert.deepEqual(
    formatAccountPlaybook("mean_revert", "agent_fallback", items),
    { name: "均值", sourceLabel: "跟随 agent 主打法", hint: null },
  );
});

test("后端返回空打法时不自行推导 agent 语义", () => {
  assert.deepEqual(
    formatAccountPlaybook(null, null, items),
    {
      name: "未设打法",
      sourceLabel: null,
      hint: "该账户按 agent 主打法/无打法运行（以后端返回为准）",
    },
  );
});

test("账户来源但打法 key 为空时提示原打法已不可用", () => {
  assert.deepEqual(
    formatAccountPlaybook(null, "account", items),
    {
      name: "未设打法",
      sourceLabel: "本账户设定",
      hint: "原打法已不可用，请重新选择或恢复跟随",
    },
  );
});
