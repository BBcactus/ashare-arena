import { fixtureId } from "./test-identity.ts";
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
  const turns: AgentScopedTurn<TurnLike>[] = [{ agentId: fixtureId(4), turn: betaTurn }];
  // 服务端给 alpha 的消息集里没有 beta 的 clientMessageId——老实现因此把 beta
  // 的回合当成 alpha 的「未落库」气泡，并把它的 batch 当 active
  const alphaItems = [message("agent", { batch_id: "turn-alpha-old" })];

  const derived = deriveChatTurns(turns, alphaItems, fixtureId(3));

  assert.deepEqual(derived.pending, []);
  assert.equal(derived.activeBatchId, null);
});

test("回到原 agent 时，属于它的回合仍然可用", () => {
  const turns: AgentScopedTurn<TurnLike>[] = [
    { agentId: fixtureId(4), turn: turn("c-beta", "turn-beta") },
    { agentId: fixtureId(3), turn: turn("c-alpha", "turn-alpha", "sending") },
  ];

  const derived = deriveChatTurns(turns, [], fixtureId(3));

  assert.deepEqual(
    derived.pending.map((item) => item.clientMessageId),
    ["c-alpha"]
  );
  // 还没 sent 的回合不能当 active（没有可信 batch）
  assert.equal(derived.activeBatchId, null);
});

test("当前 agent 已落库的回合让位给服务端消息，不再算 pending", () => {
  const turns: AgentScopedTurn<TurnLike>[] = [
    { agentId: fixtureId(3), turn: turn("c-alpha", "turn-alpha") },
  ];
  const items = [
    message("user", { client_message_id: "c-alpha", batch_id: "turn-alpha" }),
    message("agent", { batch_id: "turn-alpha" }),
  ];

  const derived = deriveChatTurns(turns, items, fixtureId(3));

  assert.deepEqual(derived.pending, []);
  // 已经回复过的那轮：服务端事实优先，流状态交给 useTurnStream 自己收尾
  assert.equal(derived.activeBatchId, "turn-alpha");
});

test("当前 agent 最后一条用户消息没被回复时接上它的 batch", () => {
  const items = [
    message("user", { client_message_id: "c-1", batch_id: "turn-1" }),
    message("user", { client_message_id: "c-2", batch_id: "turn-2" }),
  ];

  const derived = deriveChatTurns([], items, fixtureId(3));

  assert.equal(derived.activeBatchId, "turn-2");
});

test("规则唤醒：没有用户消息，服务端说还在跑就订阅它的 batch", () => {
  // 平台规则唤醒的轮次没有 user 消息，chat_message 里只有上几轮的 agent 回复；
  // batch 只能来自服务端「这一轮还在跑」的事实（GET /chat/active-turn）
  const items = [
    message("agent", { batch_id: "turn-run-41" }),
    message("agent", { batch_id: "turn-run-42" }),
  ];

  const derived = deriveChatTurns([], items, fixtureId(4), "turn-run-43");

  assert.equal(derived.activeBatchId, "turn-run-43");
});

test("规则唤醒结束（服务端回 null）时不订阅，历史轮次不重放", () => {
  const items = [message("agent", { batch_id: "turn-run-42" })];

  const derived = deriveChatTurns([], items, fixtureId(4), null);

  // 最后一条 agent 消息虽带 batch_id，但那一轮已经结束——订阅只会重放旧流
  assert.equal(derived.activeBatchId, null);
});

test("用户轮优先于服务端的在跑轮次", () => {
  const items = [message("user", { client_message_id: "c-1", batch_id: "turn-1" })];
  const turns: AgentScopedTurn<TurnLike>[] = [
    { agentId: fixtureId(4), turn: turn("c-1", "turn-1") },
  ];

  const derived = deriveChatTurns(turns, items, fixtureId(4), "turn-run-99");

  assert.equal(derived.activeBatchId, "turn-1");
});
