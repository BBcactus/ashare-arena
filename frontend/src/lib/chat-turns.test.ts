/**
 * 单聊乐观回合的 agent 归属测试（`node --test`，纯函数，不碰 React / fetch）。
 *
 * 现场事故（2026-11-24）：给 awu-beta 发完消息后切到 awu-alpha，界面把 beta 的
 * 回合当成 alpha 的——重复气泡 + 用 beta 的 batch 配 alpha 的身份订阅事件流，
 * 「思考中」常驻；点中断还会以 alpha 的身份取消 beta 的 batch。
 *
 * 这里锁的是派生口径：回合必须带发起时的 agentId，派生只看当前 agent。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { ChatMessage } from "./agent-types.ts";
import type { AgentScopedTurn, TurnLike } from "./chat-turns.ts";
import { deriveChatTurns } from "./chat-turns.ts";

function turn(
  clientMessageId: string,
  batchId: string,
  status: TurnLike["status"] = "sent"
): TurnLike {
  return { clientMessageId, batchId, status };
}

function message(
  role: ChatMessage["role"],
  extra: Partial<Pick<ChatMessage, "batch_id" | "client_message_id">> = {}
): Pick<ChatMessage, "role" | "batch_id" | "client_message_id"> {
  return { role, batch_id: null, client_message_id: null, ...extra };
}

test("切换 agent 后，上一轮的 turns 不再进 pending / activeBatchId", () => {
  const betaTurn = turn("c-beta", "turn-beta");
  const turns: AgentScopedTurn<TurnLike>[] = [{ agentId: 4, turn: betaTurn }];
  // 服务端给 alpha 的消息集里没有 beta 的 clientMessageId——老实现因此把 beta
  // 的回合当成 alpha 的「未落库」气泡，并把它的 batch 当 active
  const alphaItems = [message("agent", { batch_id: "turn-alpha-old" })];

  const derived = deriveChatTurns(turns, alphaItems, 3);

  assert.deepEqual(derived.pending, []);
  assert.equal(derived.activeBatchId, null);
});

test("回到原 agent 时，属于它的回合仍然可用", () => {
  const turns: AgentScopedTurn<TurnLike>[] = [
    { agentId: 4, turn: turn("c-beta", "turn-beta") },
    { agentId: 3, turn: turn("c-alpha", "turn-alpha", "sending") },
  ];

  const derived = deriveChatTurns(turns, [], 3);

  assert.deepEqual(
    derived.pending.map((item) => item.clientMessageId),
    ["c-alpha"]
  );
  // 还没 sent 的回合不能当 active（没有可信 batch）
  assert.equal(derived.activeBatchId, null);
});

test("当前 agent 已落库的回合让位给服务端消息，不再算 pending", () => {
  const turns: AgentScopedTurn<TurnLike>[] = [
    { agentId: 3, turn: turn("c-alpha", "turn-alpha") },
  ];
  const items = [
    message("user", { client_message_id: "c-alpha", batch_id: "turn-alpha" }),
    message("agent", { batch_id: "turn-alpha" }),
  ];

  const derived = deriveChatTurns(turns, items, 3);

  assert.deepEqual(derived.pending, []);
  // 已经回复过的那轮：服务端事实优先，流状态交给 useTurnStream 自己收尾
  assert.equal(derived.activeBatchId, "turn-alpha");
});

test("当前 agent 最后一条用户消息没被回复时接上它的 batch", () => {
  const items = [
    message("user", { client_message_id: "c-1", batch_id: "turn-1" }),
    message("user", { client_message_id: "c-2", batch_id: "turn-2" }),
  ];

  const derived = deriveChatTurns([], items, 3);

  assert.equal(derived.activeBatchId, "turn-2");
});
