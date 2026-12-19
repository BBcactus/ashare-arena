/**
 * item 548 回归：DSH 轮内 `wake_done` 先把 run 收尾，`/chat/active-turn`
 * 早于 SSE 的 `text/done` 回 `null`；batchId 变 null 时旧流不能被 abort。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { shouldAbortTurnStreamOnCleanup } from "./turn-stream-lifecycle.ts";

const AGENT = "agent-1";

test("batch 变 null（当前轮先收尾）不中断在途 SSE，等 done/end 自己收尾", () => {
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: "turn-a", agentId: AGENT },
      { batchId: null, agentId: AGENT }
    ),
    false
  );
});

test("换到新的非空 batch：中断旧流，不串到下一轮", () => {
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: "turn-a", agentId: AGENT },
      { batchId: "turn-b", agentId: AGENT }
    ),
    true
  );
  // batch 为 null 时挂上再换成新 batch（正常按条发送）：同样中断旧流
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: null, agentId: AGENT },
      { batchId: "turn-b", agentId: AGENT }
    ),
    true
  );
});

test("同一 batch 重新执行 effect（StrictMode 清理重挂）会中断后重建", () => {
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: "turn-a", agentId: AGENT },
      { batchId: "turn-a", agentId: AGENT }
    ),
    true
  );
});

test("换 agent 立即中断旧流，即使新 batch 还是 null", () => {
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: "turn-a", agentId: AGENT },
      { batchId: null, agentId: "agent-2" }
    ),
    true
  );
});

test("batch 为 null 时无 cleanup 可判定（返回 false 不产生副作用）", () => {
  assert.equal(
    shouldAbortTurnStreamOnCleanup(
      { batchId: null, agentId: AGENT },
      { batchId: null, agentId: AGENT }
    ),
    false
  );
});
