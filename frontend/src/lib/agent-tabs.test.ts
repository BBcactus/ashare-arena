import assert from "node:assert/strict";
import test from "node:test";

import { MEMORY_VIEWS, resolveMemoryView } from "./agent-tabs.ts";

test("记忆内层同时保留纪律与习惯和会话回忆两个入口", () => {
  assert.deepEqual([...MEMORY_VIEWS], ["files", "graph", "discipline", "recall"]);
  assert.equal(resolveMemoryView("discipline"), "discipline");
  assert.equal(resolveMemoryView("recall"), "recall");
  assert.equal(resolveMemoryView("bogus"), "files");
});
