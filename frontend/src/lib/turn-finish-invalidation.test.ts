/**
 * 轮次收尾后的 query 失效口径（item 561 前端）。
 *
 * 未知会话状态换新会话并恢复本地默认模型发生在轮次内部：done/error/end 时必须
 * 连带失效 `["agent","model-selection",agentId]`，否则聊天页头部模型按钮要等
 * 30s 轮询或重开对话才刷新。私聊 `useTurnStream` 与群聊 `useRoomTurnStreams`
 * 共用同一份 key 列表，并保留清除覆盖/刷新模型的既有恢复入口。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  invalidateTurnFinishedQueries,
  turnFinishedQueryKeys,
} from "./turn-finish-invalidation.ts";

test("轮次收尾失效消息、活动轮与模型选择（私聊/群聊同一个 agentId）", () => {
  assert.deepEqual(turnFinishedQueryKeys("agent-1"), [
    ["agent", "messages"],
    ["agent", "active-turn"],
    ["agent", "model-selection", "agent-1"],
  ]);
});

test("缺 agentId 时不失效全局模型选择前缀", () => {
  assert.deepEqual(turnFinishedQueryKeys(null), [
    ["agent", "messages"],
    ["agent", "active-turn"],
  ]);
  assert.deepEqual(turnFinishedQueryKeys(""), [
    ["agent", "messages"],
    ["agent", "active-turn"],
  ]);
});

test("invalidateTurnFinishedQueries 逐条 invalidate 精确 key", () => {
  const calls: unknown[][] = [];
  const qc = {
    invalidateQueries: (arg: { queryKey: unknown[] }) => {
      calls.push(arg.queryKey);
      return Promise.resolve();
    },
  } as unknown as Parameters<typeof invalidateTurnFinishedQueries>[0];
  invalidateTurnFinishedQueries(qc, "agent-1");
  assert.deepEqual(calls, [
    ["agent", "messages"],
    ["agent", "active-turn"],
    ["agent", "model-selection", "agent-1"],
  ]);
});

test("接线：私聊 useTurnStream、取消、群聊流都用共享失效，且保留清除/刷新恢复入口", () => {
  const root = resolve(import.meta.dirname, "..");
  const queries = readFileSync(resolve(root, "lib/agent-queries.ts"), "utf8");
  const roomStream = readFileSync(resolve(root, "lib/room-turn-stream.ts"), "utf8");
  assert.match(
    queries,
    /import \{ invalidateTurnFinishedQueries \} from "@\/lib\/turn-finish-invalidation";/,
  );
  assert.match(
    roomStream,
    /import \{ invalidateTurnFinishedQueries \} from "@\/lib\/turn-finish-invalidation";/,
  );
  assert.ok(
    (queries.match(/invalidateTurnFinishedQueries\(qc, agentId\)/g) ?? []).length >= 3,
    "useTurnStream done/error/catch 与 useCancelTurn 都要接共享失效",
  );
  assert.match(roomStream, /invalidateTurnFinishedQueries\(qc, agentId\)/);
  // 恢复入口保留：清除覆盖仍 setQueryData + invalidate，刷新模型仍可用。
  assert.match(
    queries,
    /export function useClearModelSelection\([\s\S]*?setQueryData\(key, data\)[\s\S]*?invalidateQueries\(\{ queryKey: key \}\)/,
  );
  assert.match(
    queries,
    /export function useClearAgentModelSelection\(\)[\s\S]*?setQueryData\(key, data\)[\s\S]*?invalidateQueries\(\{ queryKey: key \}\)/,
  );
  assert.match(
    queries,
    /export function useRefreshModelSelection\([\s\S]*?setQueryData\(key, data\)[\s\S]*?invalidateQueries\(\{ queryKey: key \}\)/,
  );
});
