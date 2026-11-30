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

/** 老后端整个字段都不返回：真删键，不是置 undefined。 */
function activeTurnWithoutIndex(): ActiveTurnFact {
  const turn = activeTurn();
  Reflect.deleteProperty(turn, "turn_index");
  return turn;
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

test("StreamingBubble 已认领且事件流在动：显示第 N 轮、处理状态和 active-turn 耗时", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    // 旧 ack 即使仍在 state 里，也不能盖过服务端已认领事实。
    progress: "已投递，等待 agent 认领",
    lastEventAt: NOW - 1_000,
  };

  assert.deepEqual(chatTurnStatus(stream, activeTurn(), NOW), {
    claimed: true,
    stalled: false,
    label: "agent 正在处理（第 1 轮，已跑 30 秒）",
    detail: "思考中…",
  });
});

test("StreamingBubble 已认领：轮次号取服务端 turn_index（第 7 轮）", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    lastEventAt: NOW - 1_000,
  };

  assert.equal(
    chatTurnStatus(stream, activeTurn({ turn_index: 7 }), NOW).label,
    "agent 正在处理（第 7 轮，已跑 30 秒）"
  );
});

test("StreamingBubble 已认领但缺 turn_index：退化为不带轮次，不显示第 undefined 轮", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    lastEventAt: NOW - 1_000,
  };

  const status = chatTurnStatus(stream, activeTurnWithoutIndex(), NOW);
  assert.equal(status.label, "agent 正在处理（已跑 30 秒）");
  assert.doesNotMatch(status.label, /第/);
});

test("StreamingBubble 已认领但 turn_index 非正整数：同样退化为不带轮次", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    lastEventAt: NOW - 1_000,
  };

  for (const turnIndex of [0, -3, 1.5, null]) {
    const status = chatTurnStatus(stream, activeTurn({ turn_index: turnIndex }), NOW);
    assert.equal(status.label, "agent 正在处理（已跑 30 秒）");
    assert.doesNotMatch(status.label, /第/);
  }
});

test("StreamingBubble 已认领但事件流静默 60 秒：可能卡住那支也带轮次", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 120_000),
    lastEventAt: NOW - TURN_STALL_THRESHOLD_MS,
  };

  assert.deepEqual(chatTurnStatus(stream, activeTurn(), NOW), {
    claimed: true,
    stalled: true,
    label: "agent 正在处理（第 1 轮，已跑 30 秒）",
    detail: "思考中…",
  });
});

test("StreamingBubble 用户已点中断：中断文案同样带轮次与耗时", () => {
  const stream = {
    ...createTurnState(BATCH_ID, NOW - 25_000),
    status: "cancelling" as const,
    lastEventAt: NOW - 1_000,
  };

  assert.equal(
    chatTurnStatus(stream, activeTurn({ turn_index: 3 }), NOW).label,
    "正在中断…（第 3 轮，已跑 30 秒）"
  );
});
