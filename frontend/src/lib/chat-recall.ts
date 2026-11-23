/** 撤回的判定口径，群聊与单聊共用（`docs/chat-ui.md` §4.4）。
 *
 * 前端只算「该不该显示入口」；最终裁决在后端（`room_message_recallable` /
 * `direct_message_recallable`）：别人的、别人名下 agent 的、超窗口的一律拒。
 */

/** 撤回窗口：发出去 2 分钟内（owner 定的口径，别放宽） */
export const RECALL_WINDOW_MS = 120_000;

export interface RecallScope {
  /** 当前登录用户 id（未登录时 null：此时只可能以 agent 视角看） */
  userId?: number | null;
  /** 自己名下的 agent id（owner 可以撤它们的消息） */
  ownAgentIds?: ReadonlySet<number> | readonly number[];
}

export interface RecallTarget {
  /** 消息作者类型：`docs/glossary.md` 的 user / agent / system */
  sender: string;
  senderId: number;
  createdAt: string | null;
  recalled: boolean;
}

function ownsAgent(scope: RecallScope, agentId: number): boolean {
  const ids = scope.ownAgentIds;
  if (!ids) return false;
  return typeof (ids as ReadonlySet<number>).has === "function"
    ? (ids as ReadonlySet<number>).has(agentId)
    : (ids as readonly number[]).includes(agentId);
}

/** 自己发的 + 自己名下 agent 发的，且未撤回、未超窗口。 */
export function canRecallMessage(
  message: RecallTarget,
  scope: RecallScope,
  now: number = Date.now()
): boolean {
  if (message.recalled) return false;
  const mine =
    (message.sender === "user" &&
      scope.userId != null &&
      message.senderId === scope.userId) ||
    (message.sender === "agent" && ownsAgent(scope, message.senderId));
  if (!mine) return false;
  const sentAt = message.createdAt
    ? new Date(message.createdAt).getTime()
    : now;
  return now - sentAt < RECALL_WINDOW_MS;
}
