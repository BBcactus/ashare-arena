/**
 * 对话页的「会话」统一模型（`docs/chat-ui.md` §2）。
 *
 * DM 和群聊在同一张列表里，区别只在 id 前缀与详情区渲染：
 * - `dm:<agentId>` —— 与一个 agent 的一对一对话（复用 `/messages` + turn 事件流）；
 * - `room:<roomId>` —— 群聊房间（`/rooms/{id}/messages`）。
 */
import type { ChatRoom, InboxItem, RoomPreview } from "@/lib/room-types";
import type { MyAgent } from "@/lib/user-auth";

export interface ConversationPreview {
  messageId?: number;
  senderLabel: string;
  text: string;
  hasReply?: boolean;
  at: string;
}

export interface DmConversation {
  kind: "dm";
  /** 列表 key，也是 URL 态的选中标识 */
  id: string;
  agentId: number;
  title: string;
  role: string;
  engine: string | null;
  online: boolean;
  reach: "full" | "held";
  unread: number;
  preview: ConversationPreview | null;
  updatedAt: string;
}

export interface RoomConversation {
  kind: "room";
  id: string;
  roomId: number;
  title: string;
  memberCount: number;
  agentIds: number[];
  unread: number;
  preview: ConversationPreview | null;
  updatedAt: string;
  archived: boolean;
}

export type Conversation = DmConversation | RoomConversation;

export function dmId(agentId: number): string {
  return `dm:${agentId}`;
}

export function roomId(roomIdValue: number): string {
  return `room:${roomIdValue}`;
}

/** 会话草稿的 localStorage key（按会话隔离，切换不丢）。 */
export function draftKey(conversation: Conversation): string {
  return `chat:draft:${conversation.id}`;
}

function roomPreview(room: ChatRoom): ConversationPreview | null {
  const last: RoomPreview | null | undefined = room.last_message;
  if (!last) return null;
  const at = room.last_message_at ?? room.created_at ?? "";
  return {
    messageId: last.message_id,
    senderLabel: last.sender_label || (last.sender_type === "user" ? "我" : "agent"),
    text: last.recalled ? "该消息已撤回" : last.text,
    hasReply: last.has_reply,
    at,
  };
}

function dmPreview(item: InboxItem | undefined): ConversationPreview | null {
  const last = item?.last_message;
  if (!last) return null;
  return {
    messageId: last.id,
    senderLabel: last.role === "user" ? "我" : "agent",
    text: last.recalled ? "该消息已撤回" : last.content.slice(0, 80),
    at: last.created_at ?? "",
  };
}

export interface BuildConversationsInput {
  agents: MyAgent[];
  rooms: ChatRoom[];
  inbox: InboxItem[];
}

/**
 * 合成会话列表：置顶（P3 前恒为空）→ 最后消息时间倒序 → 无消息按创建时间倒序。
 * 规则见 `docs/chat-ui.md` §2.2。
 */
export function buildConversations({
  agents,
  rooms,
  inbox,
}: BuildConversationsInput): Conversation[] {
  const inboxByAgent = new Map(inbox.map((item) => [item.agent_id, item]));
  const dms: DmConversation[] = agents.map((agent) => {
    const item = inboxByAgent.get(agent.agent_id);
    return {
      kind: "dm",
      id: dmId(agent.agent_id),
      agentId: agent.agent_id,
      title: agent.name,
      role: agent.role,
      engine: agent.engine ?? null,
      online: Boolean(agent.online),
      reach: agent.auto_level === "L2" ? "full" : "held",
      unread: item?.unread ?? 0,
      preview: dmPreview(item),
      updatedAt: item?.last_message?.created_at ?? "",
    };
  });
  const groups: RoomConversation[] = rooms.map((room) => ({
    kind: "room",
    id: roomId(room.id),
    roomId: room.id,
    title: room.name,
    memberCount: room.agent_ids.length,
    agentIds: room.agent_ids,
    unread: room.unread ?? 0,
    preview: roomPreview(room),
    updatedAt: room.last_message_at ?? room.created_at ?? "",
    archived: Boolean(room.archived_at),
  }));
  return [...dms, ...groups].sort((a, b) => {
    const at = a.updatedAt || "";
    const bt = b.updatedAt || "";
    if (at === bt) return a.title.localeCompare(b.title, "zh-CN");
    return at < bt ? 1 : -1;
  });
}

/** 相对时间：今天显示 HH:mm，昨天「昨天」，更早显示 M月d日。 */
export function formatListTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (sameDay) {
    return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  }
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (
    date.getFullYear() === yesterday.getFullYear() &&
    date.getMonth() === yesterday.getMonth() &&
    date.getDate() === yesterday.getDate()
  ) {
    return "昨天";
  }
  if (date.getFullYear() === now.getFullYear()) {
    return `${date.getMonth() + 1}月${date.getDate()}日`;
  }
  return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`;
}

export function formatMessageTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}
