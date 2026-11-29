import type { AgentId } from "@/lib/identity-ids";
/**
 * 单聊乐观回合的 agent 归属（纯函数，`chat-turns.test.ts` 覆盖）。
 *
 * 乐观回合存在组件状态里，切会话时组件实例可能被复用（`DmView` 不带 key 的老写法），
 * 上一个 agent 的回合会留在状态里，于是：
 * - `pending` 按当前 agent 的服务端消息集算 `serverClientIds`，旧回合的
 *   `clientMessageId` 自然不在 → 同一个「我」气泡重复渲染；
 * - `activeBatchId` 取到旧 agent 的 batch → 拿 agent 4 的 batch 配 agent 3 的身份
 *   订阅事件流，永远等不到终态（2026-11-24 切会话串台）。
 *
 * 所以归属写在数据里（每条回合带发起时的 `agentId`），派生时按当前 agent 过滤，
 * 不依赖「切会话时组件一定重挂载」。
 */
import type { ChatMessage } from "./agent-types.ts";

/** 派生只需要回合的这几个字段（`OptimisticTurn` 结构兼容）。 */
export interface TurnLike {
  clientMessageId: string;
  batchId: string;
  status: "sending" | "failed" | "sent";
}

/** 一条乐观回合 + 它发给了谁。 */
export interface AgentScopedTurn<T extends TurnLike> {
  agentId: AgentId | null;
  turn: T;
}

export interface ChatTurnDerivation<T extends TurnLike> {
  /** 还没出现在当前 agent 服务端消息里的回合（渲染成乐观气泡） */
  pending: T[];
  /** 当前 agent 正在跑的那一轮；归属不明或不属于当前 agent 一律 `null` */
  activeBatchId: string | null;
}

export function deriveChatTurns<T extends TurnLike>(
  turns: AgentScopedTurn<T>[],
  items: Pick<ChatMessage, "role" | "batch_id" | "client_message_id">[],
  agentId: AgentId | null,
  /**
   * 服务端事实：该 agent 当前正在跑的一轮的 batch（`GET /chat/active-turn`）。
   * 规则唤醒没有用户消息，`items` 里派生不出 batch——这一轮的思考 / 工具调用
   * 要靠它订阅。跑完服务端回 null，历史轮次不重放。
   */
  activeTurnBatchId: string | null = null
): ChatTurnDerivation<T> {
  // 只认当前 agent 的回合：别的 agent 的回合既不渲染也不订阅
  const scoped = turns
    .filter((entry) => entry.agentId === agentId)
    .map((entry) => entry.turn);
  const serverClientIds = new Set(
    items
      .map((item) => item.client_message_id)
      .filter((value): value is string => Boolean(value))
  );
  const pending = scoped.filter(
    (turn) => !serverClientIds.has(turn.clientMessageId)
  );

  // 本轮的 batch：刚发出的那轮优先；刷新后若最后一轮还没落 agent 气泡，也接上。
  // 服务端消息按 agent 查询，`lastUser` 天然属于当前 agent。
  const lastSent = [...scoped].reverse().find((turn) => turn.status === "sent");
  const lastUser = [...items]
    .reverse()
    .find((item) => item.role === "user" && item.batch_id);
  const lastUserAnswered = lastUser
    ? items.some(
        (item) => item.role === "agent" && item.batch_id === lastUser.batch_id
      )
    : true;
  const userBatchId =
    lastSent?.batchId ?? (!lastUserAnswered ? lastUser?.batch_id : null) ?? null;
  // 用户轮优先（刚发的那轮 / 还没回复的那轮）；都没有时才信服务端的「正在跑」。
  // 规则唤醒就是这种情况：没有 user 消息，但平台 run 还在跑，事件流照订。
  const activeBatchId = userBatchId ?? activeTurnBatchId ?? null;

  return { pending, activeBatchId };
}
