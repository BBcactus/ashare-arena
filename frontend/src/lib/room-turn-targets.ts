/**
 * 群聊 room 的「轮次流」目标推导（纯函数，`room-turn-targets.test.ts` 覆盖）。
 *
 * 群聊里每条被 @ 的发言会给每个 agent 起一个独立 turn，batch_id 形如
 * `room{room_id}-{client_message_id}-{agent_id}`（后端
 * `app/agent/application/rooms.py` 的 `room_batch_id`）。前端没有「房间进行中 turn」
 * 的聚合端点，就按这个口径自己拼出来，再复用单聊的 turn 事件流（`/turns/{batch}/events`）：
 *
 * - **刚发出去的一轮**：响应里的 `targets`（显式 @ 到的 agent） + 本地生成的
 *   `client_message_id`。`woken_agents` 不能用来拼——digest 模式唤醒的成员用的是
 *   `room{id}-digest{window}-{agent}` 口径，拼出来是一条永远等不到事件的流。
 * - **已物化的历史回复**：消息自带的 `batch_id`（`RoomMessage.to_payload` 暴露）。
 *
 * 两路都喂给 `useRoomTurnStreams`，由它按 batch 去重。
 */
import type { AgentId } from "./identity-ids.ts";
import type { RoomMessageItem } from "./room-types.ts";
import type { TurnStreamState } from "./turn-events.ts";

export interface RoomTurnTarget {
  batchId: string;
  agentId: AgentId;
}

/**
 * 进房时回放的历史轮次上限。
 *
 * 每条历史回复都要开一条 SSE；开太多会挤占浏览器对同源的并发连接（HTTP/1.1 只有 6 条），
 * 把 3 秒一次的 `/rooms/{id}/messages` 轮询堵在后面。最近几条够用。
 */
export const ROOM_TURN_HISTORY_LIMIT = 8;

/** 群聊里一轮的 batch_id：与后端 `room_batch_id` 逐字同口径。 */
export function roomTurnBatchId(
  roomId: number,
  clientMessageId: string,
  agentId: AgentId,
): string {
  return `room${roomId}-${clientMessageId}-${agentId}`;
}

/** 刚发出的一轮：每个被显式 @ 的 agent 一条流（去重、保序）。 */
export function liveRoomTurnTargets(
  roomId: number,
  clientMessageId: string | null | undefined,
  agentIds: ReadonlyArray<AgentId>,
): RoomTurnTarget[] {
  const clientId = (clientMessageId ?? "").trim();
  if (!clientId) return [];
  const seen = new Set<string>();
  const targets: RoomTurnTarget[] = [];
  for (const agentId of agentIds) {
    const id = String(agentId ?? "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    targets.push({ batchId: roomTurnBatchId(roomId, clientId, id), agentId: id });
  }
  return targets;
}

/** 已物化的 agent 回复：取最近 `limit` 条带 batch_id 的，按时间正序。 */
export function historyRoomTurnTargets(
  messages: ReadonlyArray<Pick<RoomMessageItem, "sender" | "sender_id" | "batch_id">>,
  limit: number = ROOM_TURN_HISTORY_LIMIT,
): RoomTurnTarget[] {
  const seen = new Set<string>();
  const targets: RoomTurnTarget[] = [];
  for (let index = messages.length - 1; index >= 0 && targets.length < limit; index -= 1) {
    const message = messages[index];
    if (!message || message.sender !== "agent" || !message.sender_id) continue;
    const batchId = (message.batch_id ?? "").trim();
    if (!batchId || seen.has(batchId)) continue;
    seen.add(batchId);
    targets.push({ batchId, agentId: message.sender_id });
  }
  return targets.reverse();
}

/**
 * 单聊已物化的 agent 回复：最近 `limit` 条带 batch_id 的，按时间正序。
 * 和群聊走同一个 `/turns/{batch_id}/events` 回放，DM 历史也能看见工具调用 / Token 用量。
 * 当前 activeBatchId 由 `useTurnStream` 负责，这里不重复挂流。
 */
export function historyDmTurnTargets(
  messages: ReadonlyArray<{ role: string; batch_id?: string | null }>,
  agentId: AgentId,
  excludeBatchIds: ReadonlyArray<string | null | undefined> = [],
  limit: number = ROOM_TURN_HISTORY_LIMIT,
): RoomTurnTarget[] {
  const excluded = new Set(
    excludeBatchIds
      .map((id) => (id ?? "").trim())
      .filter((id) => id.length > 0),
  );
  const seen = new Set<string>();
  const targets: RoomTurnTarget[] = [];
  for (
    let index = messages.length - 1;
    index >= 0 && targets.length < limit;
    index -= 1
  ) {
    const message = messages[index];
    if (!message || message.role !== "agent") continue;
    const batchId = (message.batch_id ?? "").trim();
    if (!batchId || excluded.has(batchId) || seen.has(batchId)) continue;
    seen.add(batchId);
    targets.push({ batchId, agentId });
  }
  return targets.reverse();
}

/** 按 batch_id 去重合并（先出现的赢），保证同一个 batch 只挂一条流。 */
export function mergeRoomTurnTargets(
  ...groups: ReadonlyArray<ReadonlyArray<RoomTurnTarget>>
): RoomTurnTarget[] {
  const seen = new Set<string>();
  const merged: RoomTurnTarget[] = [];
  for (const group of groups) {
    for (const target of group) {
      if (!target.batchId || seen.has(target.batchId)) continue;
      seen.add(target.batchId);
      merged.push(target);
    }
  }
  return merged;
}

/** 当前已物化成消息的 batch（`RoomMessage.batch_id`）。 */
export function materializedBatchIds(
  messages: ReadonlyArray<Pick<RoomMessageItem, "sender" | "batch_id">>,
): Set<string> {
  const ids = new Set<string>();
  for (const message of messages) {
    if (message.sender === "agent" && message.batch_id) ids.add(message.batch_id);
  }
  return ids;
}

export interface RoomTurnPlaceholder {
  batchId: string;
  /** 这一轮属于哪个 agent（`turnAgents` 里查不到时为空串，渲染退化成 `agent#`） */
  agentId: AgentId;
  stream: TurnStreamState;
}

/**
 * 还没物化成消息的轮次——进行中 / 失败的流式占位气泡。
 *
 * 看数据不看状态：只要这一轮的 agent 回复还没落库，占位就一直顶着（`done` 也算，
 * 这时候正文只存在于流里）；落库那一刻退场，改由消息行渲染思考块，避免重复。
 */
export function roomTurnPlaceholders(
  states: ReadonlyMap<string, TurnStreamState>,
  materialized: ReadonlySet<string>,
  turnAgents: ReadonlyMap<string, AgentId> = new Map(),
): RoomTurnPlaceholder[] {
  const placeholders: RoomTurnPlaceholder[] = [];
  for (const [batchId, stream] of states) {
    if (materialized.has(batchId)) continue;
    placeholders.push({ batchId, agentId: turnAgents.get(batchId) ?? "", stream });
  }
  return placeholders;
}

/** 流内容的指纹：只在真的有变化时触发滚动，不跟着 3 秒轮询抖。 */
export function roomTurnSignature(
  states: ReadonlyMap<string, TurnStreamState>,
): string {
  const parts: string[] = [];
  for (const [batchId, stream] of states) {
    parts.push(
      `${batchId}:${stream.status}:${stream.text.length}:${stream.thinking.length}:${stream.tools.length}:${stream.unknown.length}`,
    );
  }
  return parts.join("|");
}
