/**
 * 流式气泡交接口径的回归用例（对应 owner 2026-12-02 的「正文消失」现场）。
 *
 * 最要紧的一条是 `done` + 还没落库：旧实现到这里会把整块流式气泡摘掉，
 * 正文只存在于 `stream.text` 里，于是页面上什么都没有，刷新才回来。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { streamTail, type StreamTailInput } from "./chat-stream-handover.ts";

const BATCH = "turn-run-6246";

function input(overrides: Partial<StreamTailInput> = {}): StreamTailInput {
  return {
    activeBatchId: BATCH,
    streamBatchId: BATCH,
    streamStatus: "done",
    hasContent: true,
    items: [],
    ...overrides,
  };
}

test("done 之后落库消息还没到：流式气泡必须继续顶着正文", () => {
  const tail = streamTail(input());
  assert.equal(tail.batchId, BATCH);
  assert.equal(tail.materialized, false);
  assert.equal(tail.visible, true);
});

test("done 且 agent 气泡已落库：流式气泡退场，不重复显示", () => {
  const tail = streamTail(
    input({ items: [{ role: "user", batch_id: BATCH }, { role: "agent", batch_id: BATCH }] })
  );
  assert.equal(tail.materialized, true);
  assert.equal(tail.visible, false);
});

test("同 batch 只有 user 消息落库：不算交接完成", () => {
  const tail = streamTail(input({ items: [{ role: "user", batch_id: BATCH }] }));
  assert.equal(tail.materialized, false);
  assert.equal(tail.visible, true);
});

test("落库的是别的轮次：不算本轮交接完成", () => {
  const tail = streamTail(
    input({
      items: [{ role: "agent", batch_id: "turn-run-6000" }],
    })
  );
  assert.equal(tail.materialized, false);
  assert.equal(tail.visible, true);
});

test("规则唤醒轮：active-turn 先回 null，done 仍用 stream 自己的 batch 收尾", () => {
  const tail = streamTail(input({ activeBatchId: null }));
  assert.equal(tail.batchId, BATCH);
  assert.equal(tail.visible, true);
});

test("规则唤醒轮：null 之后落库消息到了就退场", () => {
  const tail = streamTail(
    input({
      activeBatchId: null,
      items: [{ role: "agent", batch_id: BATCH }],
    })
  );
  assert.equal(tail.visible, false);
});

test("active-batch 没了、stream 还停在流式中（noop 轮 reset 清屏后没有终态）：不挂气泡", () => {
  const tail = streamTail(input({ activeBatchId: null, streamStatus: "streaming", hasContent: false }));
  assert.equal(tail.batchId, null);
  assert.equal(tail.visible, false);
});

test("还没订阅到任何 batch：不渲染", () => {
  const tail = streamTail(
    input({ activeBatchId: null, streamBatchId: null, streamStatus: "idle", hasContent: false })
  );
  assert.equal(tail.visible, false);
});

test("终态 error：让位给失败行，不在末尾再挂一个流式气泡", () => {
  const tail = streamTail(input({ streamStatus: "error" }));
  assert.equal(tail.visible, false);
});

test("刚发出消息、还没有任何事件：流式中也先占位（思考中）", () => {
  const tail = streamTail(input({ streamStatus: "streaming", hasContent: false }));
  assert.equal(tail.visible, true);
});

test("done 但没有任何内容（noop 轮）：不渲染空气泡", () => {
  const tail = streamTail(input({ hasContent: false }));
  assert.equal(tail.visible, false);
});

test("换 batch 的那一帧 stream 还是上一轮终态：不串味", () => {
  const tail = streamTail(
    input({ activeBatchId: "turn-run-6300", streamBatchId: BATCH })
  );
  assert.equal(tail.batchId, null);
  assert.equal(tail.visible, false);
});

test("cancelling 也算在跑：正文照旧显示", () => {
  const tail = streamTail(input({ streamStatus: "cancelling" }));
  assert.equal(tail.visible, true);
});
