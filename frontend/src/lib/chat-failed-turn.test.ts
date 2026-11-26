/**
 * 失败行挂载位置测试（`node --test`，纯函数，不碰 React / fetch）。
 *
 * 现场反馈（2026-11-26，/chat 页）：失败行「每次有失败会卡在对话最下面」。
 * 这里锁的是「失败行跟着自己那一轮走」以及「下一轮开始后不再渲染上一轮的失败行」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { ChatMessage } from "./agent-types.ts";
import { placeFailedTurn } from "./chat-failed-turn.ts";

function message(
  role: ChatMessage["role"],
  batchId: string | null
): Pick<ChatMessage, "role" | "batch_id"> {
  return { role, batch_id: batchId };
}

test("失败行挂在失败那一轮的 user 消息之后，而不是列表末尾", () => {
  const items = [message("user", "turn-a"), message("user", "turn-b")];

  const placement = placeFailedTurn({
    items,
    activeBatchId: "turn-a",
    streamBatchId: "turn-a",
    streamStatus: "error",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: true, afterIndex: 0 });
});

test("下一轮开始后（activeBatchId 已换、effect 还没重跑）不再渲染上一轮的失败行", () => {
  const items = [message("user", "turn-a"), message("user", "turn-b")];

  // 换 batch 的那一帧：stream.batchId 还是上一轮的 turn-a
  const placement = placeFailedTurn({
    items,
    activeBatchId: "turn-b",
    streamBatchId: "turn-a",
    streamStatus: "error",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: false, afterIndex: -1 });
});

test("新一轮正常开跑时也不渲染失败行", () => {
  const placement = placeFailedTurn({
    items: [message("user", "turn-b")],
    activeBatchId: "turn-b",
    streamBatchId: "turn-b",
    streamStatus: "streaming",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: false, afterIndex: -1 });
});

test("本轮的 agent 气泡已落库：失败行让位给服务端消息", () => {
  const items = [message("user", "turn-a"), message("agent", "turn-a")];

  const placement = placeFailedTurn({
    items,
    activeBatchId: "turn-a",
    streamBatchId: "turn-a",
    streamStatus: "error",
    materialized: true,
  });

  assert.deepEqual(placement, { visible: false, afterIndex: -1 });
});

test("同一轮有多条消息时挂在最后一条之后（= agent 回复位）", () => {
  const items = [
    message("user", "turn-a"),
    message("agent", "turn-a"),
    message("user", "turn-b"),
  ];

  const placement = placeFailedTurn({
    items,
    activeBatchId: "turn-a",
    streamBatchId: "turn-a",
    streamStatus: "error",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: true, afterIndex: 1 });
});

test("规则唤醒轮没有 user 消息：退回列表末尾（afterIndex -1）", () => {
  const items = [message("agent", "turn-old")];

  const placement = placeFailedTurn({
    items,
    activeBatchId: "turn-run-43",
    streamBatchId: "turn-run-43",
    streamStatus: "error",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: true, afterIndex: -1 });
});

test("没有当前轮（activeBatchId 为 null）时不渲染", () => {
  const placement = placeFailedTurn({
    items: [message("user", "turn-a")],
    activeBatchId: null,
    streamBatchId: null,
    streamStatus: "error",
    materialized: false,
  });

  assert.deepEqual(placement, { visible: false, afterIndex: -1 });
});
