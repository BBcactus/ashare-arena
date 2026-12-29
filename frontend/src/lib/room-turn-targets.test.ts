/**
 * 群聊 room 思考/工具流的目标推导（对应 owner 需求：群聊里 @ 出去的 agent
 * 正在思考/调工具时要实时显示，而不是只等最终回复）。
 *
 * 口径来自后端 `app/agent/application/rooms.py` 的 `room_batch_id`：
 * `room{room_id}-{client_message_id}-{agent_id}`。这里锁住三件事：
 * 1. 拼出来的 batch 与后端逐字一致（拼错就是一条永远等不到事件的流）；
 * 2. 只给显式 @ 到的 agent 拼——digest 唤醒的成员用的是另一套 batch；
 * 3. 交棒看数据：消息落库后占位气泡必须退场，避免思考块出现两次。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  historyDmTurnTargets,
  historyRoomTurnTargets,
  liveRoomTurnTargets,
  materializedBatchIds,
  mergeRoomTurnTargets,
  roomTurnBatchId,
  roomTurnPlaceholders,
  roomTurnSignature,
} from "./room-turn-targets.ts";
import { createTurnState } from "./turn-events.ts";

const ROOM = 42;
const CMID = "room-abc123";
const ALPHA = "11111111-1111-4111-8111-111111111111";
const BETA = "22222222-2222-4222-8222-222222222222";

test("batch_id 与后端 room_batch_id 同口径", () => {
  assert.equal(roomTurnBatchId(ROOM, CMID, ALPHA), `room42-${CMID}-${ALPHA}`);
});

test("live：每个被 @ 的 agent 一条流，去重保序", () => {
  const targets = liveRoomTurnTargets(ROOM, CMID, [ALPHA, BETA, ALPHA]);
  assert.deepEqual(targets, [
    { batchId: `room42-${CMID}-${ALPHA}`, agentId: ALPHA },
    { batchId: `room42-${CMID}-${BETA}`, agentId: BETA },
  ]);
});

test("live：没有 client_message_id 就不拼（老客户端 / 空串）", () => {
  assert.deepEqual(liveRoomTurnTargets(ROOM, null, [ALPHA]), []);
  assert.deepEqual(liveRoomTurnTargets(ROOM, "  ", [ALPHA]), []);
});

test("history：只取带 batch_id 的 agent 回复，最近 limit 条，按时间正序", () => {
  const messages = [
    { sender: "user" as const, sender_id: "u", batch_id: null },
    { sender: "agent" as const, sender_id: ALPHA, batch_id: "room42-a-" + ALPHA },
    { sender: "system" as const, sender_id: null, batch_id: "room42-sys-" + BETA },
    { sender: "agent" as const, sender_id: BETA, batch_id: "room42-b-" + BETA },
    { sender: "agent" as const, sender_id: ALPHA, batch_id: "room42-a-" + ALPHA },
    { sender: "agent" as const, sender_id: BETA, batch_id: null },
  ];
  const targets = historyRoomTurnTargets(messages, 2);
  assert.deepEqual(targets, [
    { batchId: "room42-b-" + BETA, agentId: BETA },
    { batchId: "room42-a-" + ALPHA, agentId: ALPHA },
  ]);
  assert.equal(historyRoomTurnTargets(messages, 10).length, 2, "同一个 batch 只回放一次");
});

test("merge：先出现的赢，同一个 batch 只挂一条流", () => {
  const merged = mergeRoomTurnTargets(
    [{ batchId: "b1", agentId: ALPHA }],
    [
      { batchId: "b1", agentId: BETA },
      { batchId: "b2", agentId: BETA },
    ],
  );
  assert.deepEqual(merged, [
    { batchId: "b1", agentId: ALPHA },
    { batchId: "b2", agentId: BETA },
  ]);
});

test("占位：没落库的轮次才渲染，落库后交棒给消息行", () => {
  const states = new Map([
    ["live", createTurnState("live", 1)],
    ["done", createTurnState("done", 1)],
  ]);
  const materialized = materializedBatchIds([
    { sender: "agent", batch_id: "done" },
    { sender: "user", batch_id: null },
  ]);
  assert.deepEqual([...materialized], ["done"]);
  const placeholders = roomTurnPlaceholders(states, materialized, new Map([["live", ALPHA]]));
  assert.equal(placeholders.length, 1);
  assert.equal(placeholders[0].batchId, "live");
  assert.equal(placeholders[0].agentId, ALPHA);
});

test("占位：查不到 agent 时退化成空串（渲染侧兜底成 agent#）", () => {
  const states = new Map([["live", createTurnState("live", 1)]]);
  const placeholders = roomTurnPlaceholders(states, new Set());
  assert.equal(placeholders[0].agentId, "");
});

test("滚动指纹跟着流内容变，不跟着状态对象身份变", () => {
  const states = new Map([["b1", createTurnState("b1", 1)]]);
  const before = roomTurnSignature(states);
  states.set("b1", { ...states.get("b1")!, text: "涨" });
  assert.notEqual(roomTurnSignature(states), before);
});

test("单聊历史回放目标：最近 limit 条 agent 回复 batch，排除当前 active，固定 agentId", () => {
  const messages = [
    { role: "user", batch_id: "u1" },
    { role: "agent", batch_id: "t1" },
    { role: "agent", batch_id: "t2" },
    { role: "user", batch_id: "u2" },
    { role: "agent", batch_id: "t3" },
    { role: "agent", batch_id: "t4" },
    { role: "agent", batch_id: "t2" },
  ];
  assert.deepEqual(
    historyDmTurnTargets(messages, ALPHA, ["t4"], 2),
    [
      { batchId: "t3", agentId: ALPHA },
      { batchId: "t2", agentId: ALPHA },
    ]
  );
  // 没有历史 agent 消息（或全被排除）时为空，不挂无用 SSE
  assert.deepEqual(historyDmTurnTargets([{ role: "user", batch_id: "u1" }], ALPHA), []);
  assert.deepEqual(historyDmTurnTargets([{ role: "agent", batch_id: "t1" }], ALPHA, ["t1"]), []);
});
