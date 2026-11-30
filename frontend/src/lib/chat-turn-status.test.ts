import assert from "node:assert/strict";
import test from "node:test";

import type { ActiveTurnFact } from "./agent-types.ts";
import { chatTurnStatus, TURN_STALL_THRESHOLD_MS } from "./chat-turn-status.ts";
import { createTurnState } from "./turn-events.ts";

const NOW = Date.parse("2026-11-30T10:00:30+08:00");
const BATCH_ID = "turn-c-1";

function activeTurn(overrides: Partial<ActiveTurnFact> = {}): ActiveTurnFact {
  return {
    batch_id: BATCH_ID,
    session_id: "wake:88",
    origin: "human",
    started_at: "2026-11-30T10:00:00+08:00",
    turn_index: 1,
    ...overrides,
  };
}

test("StreamingBubble 未认领：保留等待认领，不误报卡住", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 120_000),
    progress: "已投递，等待 agent 认领",
    lastEventAt: NOW - TURN_STALL_THRESHOLD_MS,
  };

  assert.deepEqual(chatTurnStatus(stream, null, NOW), {
    claimed: false,
    stalled: false,
    label: "已投递，等待 agent 认领",
    detail: "已投递，等待 agent 认领",
  });
});

test("StreamingBubble 已认领且事件流在动：显示处理状态和 active-turn 耗时", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    // 旧 ack 即使仍在 state 里，也不能盖过服务端已认领事实。
    progress: "已投递，等待 agent 认领",
    lastEventAt: NOW - 1_000,
  };

  assert.deepEqual(chatTurnStatus(stream, activeTurn(), NOW), {
    claimed: true,
    stalled: false,
    label: "agent 正在处理（已跑 30 秒）",
    detail: "思考中…",
  });
});

test("StreamingBubble 已认领但事件流静默 60 秒：才提示可能卡住", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 120_000),
    lastEventAt: NOW - TURN_STALL_THRESHOLD_MS,
  };

  assert.deepEqual(chatTurnStatus(stream, activeTurn(), NOW), {
    claimed: true,
    stalled: true,
    label: "agent 正在处理（已跑 30 秒）",
    detail: "思考中…",
  });
});
