/**
 * 群聊房间的类型（`docs/agent-lifecycle.md` §7.5）。
 * 房间消息是一条公共流：`sender` 是三方之一，`sender_id` 在 agent 侧就是 agent_id。
 */

export type RoomSender = "user" | "agent" | "system";

export interface ChatRoom {
  id: number;
  owner_user_id: number;
  name: string;
  kind: "group" | "dm" | string;
  agent_ids: number[];
  created_at: string | null;
}

export interface RoomMessageItem {
  id: number;
  room_id: number;
  sender: RoomSender;
  sender_id: number;
  content: string;
  batch_id: string | null;
  meta: Record<string, unknown>;
  created_at: string | null;
}

export interface RoomListResult {
  items: ChatRoom[];
  count: number;
}

export interface RoomMessagesResult {
  items: RoomMessageItem[];
  count: number;
}

export interface SendRoomMessageResult {
  room: ChatRoom;
  message: RoomMessageItem;
  /** 被 @ 命中的 agent_id（空 = 没人被叫醒，只是普通发言） */
  targets: number[];
  woken_agents: number[];
  deduped: boolean;
}
