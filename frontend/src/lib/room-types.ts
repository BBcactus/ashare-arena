import type { AgentId, UserId } from "@/lib/identity-ids";
/**
 * 对话页（`docs/chat-ui.md`）的类型：房间、消息、成员、引用快照。
 * 后端返回的 fact 信封在 `room-queries.ts` 里剥掉，这里只描述业务字段。
 */

export type RoomSender = "user" | "agent" | "system";

/** 房间唤醒口径：mention=仅显式 @；digest=免 @ 按档位合并成摘要。 */
export type RoomReplyMode = "mention" | "digest";

/** 消息 meta.kind：digest 投递聚合 / agent 显式跳过（活动行，不是聊天正文）。 */
export const ROOM_DIGEST_ACTIVITY = "room.digest";
export const ROOM_NOOP_ACTIVITY = "room.noop";

/** 引用快照：一条消息一次 join 取回，不在前端二次请求。 */
export interface ReplySnapshot {
  id: number;
  sender: RoomSender;
  sender_id: UserId | AgentId | null;
  sender_name: string;
  content: string;
  recalled: boolean;
}

/** 已发送的附件（服务端落库后回填，`url` 需带鉴权头下载）。 */
export interface RoomAttachment {
  id: number;
  message_id: number;
  kind: "image" | "file";
  name: string;
  size_bytes: number;
  mime: string;
  url: string;
  created_at: string | null;
}

/** 上传接口回执（未入库，带 `storage_key` 等发送时回传）。 */
export interface UploadedAttachment {
  storage_key: string;
  name: string;
  size_bytes: number;
  mime: string;
  kind: "image" | "file";
}

export interface RoomMessageItem {
  id: number;
  room_id: number;
  sender: RoomSender;
  sender_id: UserId | AgentId | null;
  content: string;
  batch_id: string | null;
  meta: Record<string, unknown>;
  created_at: string | null;
  reply_to_id: number | null;
  reply_to: ReplySnapshot | null;
  mentions: AgentId[];
  recalled_at: string | null;
  attachments?: RoomAttachment[];
}

/** 群头 / @ 选择器用的成员信息。 */
export interface RoomMember {
  agent_id: AgentId;
  name: string;
  engine: string | null;
  online: boolean;
  reach: "full" | "held";
}

export interface RoomPreview {
  message_id: number;
  sender_type: RoomSender;
  sender_id: UserId | AgentId | null;
  sender_label: string;
  text: string;
  has_reply: boolean;
  recalled: boolean;
}

export interface ChatRoom {
  id: number;
  owner_user_id: UserId;
  name: string;
  kind: string;
  agent_ids: AgentId[];
  reply_mode: RoomReplyMode;
  /** digest 档位秒数；mention 下也保留，切回 digest 不用重选 */
  digest_window_seconds: number;
  /** 服务端派生的档位名（digest:10m / digest:1h）；mention 下为 null */
  digest_tier: string | null;
  created_at: string | null;
  last_message_at: string | null;
  last_message_preview: string | null;
  owner_last_read_seq: number;
  archived_at: string | null;
  unread: number;
  last_message: RoomPreview | null;
  members?: RoomMember[];
}

export interface RoomListResult {
  items: ChatRoom[];
  count: number;
  total_unread: number;
}

export interface RoomMessagesResult {
  items: RoomMessageItem[];
  count: number;
  has_more: boolean;
  /** 进房时的已读游标快照，用来画「N 条新消息」分隔线 */
  last_read_seq: number;
  unread: number;
}

export interface SendRoomMessageResult {
  room: ChatRoom;
  message: RoomMessageItem;
  targets: AgentId[];
  woken_agents: AgentId[];
  deduped: boolean;
  /** 入队后的房间队列项（每个 @ 到的 agent 一条，逐条等待当前轮结束） */
  queue_items?: Array<Record<string, unknown>>;
  /** 本次发送后是否已派发（false = 仍在服务端队列等待） */
  dispatched?: boolean;
  dispatch_reason?: string;
}

/** DM 会话摘要（`GET /agent/inbox`）：每个 agent 最后一条对话 + 未读。 */
export interface InboxItem {
  agent_id: AgentId;
  last_message: {
    id: number;
    role: string;
    content: string;
    created_at: string | null;
    /** 已撤回：摘要显示占位文案，不显示正文 */
    recalled?: boolean;
  } | null;
  unread: number;
}

export interface InboxResult {
  items: InboxItem[];
  count: number;
  total_unread: number;
}
