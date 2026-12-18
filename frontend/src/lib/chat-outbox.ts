/**
 * 对话待发队列（纯状态机 + 本机持久化，不依赖 React）。
 *
 * 现状边界（`docs/chat-ui.md`）：
 * - 服务端没有「暂停/恢复/插话」API；`human.directive` 只会在当前 listener 轮次结束后
 *   被认领。DM 的 listener 会把多条 pending 合并成下一轮（`prompt_claim.merged_payload`），
 *   群聊 payload 带 room_id 不合并（`listener/daemon.py::_merge_directives`）。
 * - 因此本机队列只是 **尚未投递 outbox**：逐条模式严格等上一轮结束、无服务端 pending
 *   才投下一条，避免被后端自动合并；合并模式在单聊里把待发消息投成同一批 pending，
 *   由 listener 合并成下一轮，并受 `MAX_CHAT_CHARS` 安全预算约束。
 * - 投递后的 waiting 状态属于服务端 pending，不在本机队列里假装能撤回/停止。
 * - 本机出站项用 `clientMessageId` 作为幂等键；刷新后 sending/sent 一律归一为 waiting，
 *   同 id 重发由服务端去重，不会重复下单/重复回复。
 */
import type { UploadedAttachment } from "./room-types.ts";
import { validateChatText } from "./chat-limits.ts";
import {
  DEFAULT_QUEUE_MODE,
  isQueueMode,
  type QueueMode,
} from "./chat-display.ts";

export const OUTBOX_VERSION = 1;
export const QUEUE_COLLAPSED_COUNT = 3;
export const QUEUE_EXPANDED_MAX = 10;
export const MERGED_SEPARATOR = "\n\n";
/** 服务端合并每条会前置 `[sent_at] `（时间戳约 25 字符 + 括号空格），预算按保守值预留。 */
export const MERGED_MESSAGE_OVERHEAD = 40;

export type OutboxStatus = "waiting" | "sending" | "failed" | "sent";
export type QueueItemStatus = OutboxStatus | "removed";
export type OutboxScope = "dm" | "room";

export interface OutboxItem {
  id: string;
  content: string;
  attachments: UploadedAttachment[];
  createdAt: number;
  status: OutboxStatus;
  error?: string;
  /** 群聊引用回复：入队时锁定，投递时原样带给服务端 */
  replyToId?: number;
}

/** 服务端已落库、但当前还没有 agent 回复的用户消息（只读，不可撤回）。 */
export interface ServerPendingItem {
  clientMessageId: string;
  content: string;
  createdAt: number;
}

export type ServerQueueStatus =
  | "queued"
  | "claimed"
  | "sent"
  | "failed"
  | "cancelled";

export interface ServerQueueAttachment {
  name?: string;
  kind?: string;
  size_bytes?: number;
  mime?: string;
}

export interface QueueDeliveryFact {
  /** 后端派发闸门判定：当前是否可派发（不代替实际 claim/send 结果）。 */
  deliverable: boolean;
  /** 不可派发原因：agent_paused / listener_offline / busy 等；可派发时为 null。 */
  blocked_reason: string | null;
}

/** `chat_queue_item` 的 `to_payload()`：服务端持久队列项（DM / 群聊）。 */
export interface ServerQueueItemFact {
  id: number;
  agent_id: string;
  scope: "dm" | "room";
  room_id: number | null;
  status: ServerQueueStatus;
  mode: "one-by-one" | "merged";
  content: string;
  client_message_id: string | null;
  chat_message_id: number | null;
  room_message_id: number | null;
  batch_id: string | null;
  dispatch_batch_id: string | null;
  event_id: number | null;
  origin: string;
  trace_id: string | null;
  attachments?: ServerQueueAttachment[];
  error?: { code?: string; message?: string } | null;
  attempts: number;
  created_at: string | null;
  updated_at: string | null;
  sent_at: string | null;
  cancelled_at: string | null;
  claimed_at: string | null;
  version?: number;
  priority_order?: number | null;
  is_priority?: boolean;
  can_cancel: boolean;
  can_retry: boolean;
  can_edit?: boolean;
  can_promote?: boolean;
  delivery?: QueueDeliveryFact | null;
}

export interface QueueDisplayItem {
  id: string;
  clientMessageId: string;
  content: string;
  attachments: UploadedAttachment[];
  /** 服务端队列项的附件只有名字，没有本机 storage_key；展示计数用。 */
  attachmentNames?: string[];
  createdAt: number;
  source: "local" | "server";
  status: QueueItemStatus;
  label: string;
  error?: string;
  canRetry: boolean;
  canRemove: boolean;
  /** 服务端持久队列状态：区分「等待派发」「正在派发」「派发失败」。 */
  serverState?: "queued" | "claimed" | "failed";
  /** 并发编辑/提升用的服务端版本（本地项为 0）。 */
  version?: number;
  /** 已「立即发送」的优先顺序号；null/undefined 表示普通队列项。 */
  priorityOrder?: number | null;
  isPriority?: boolean;
  canEdit?: boolean;
  canPromote?: boolean;
  /** 服务端派发闸门原因；列表接口按真实 Agent 状态/监听端在线/忙碌返回。 */
  delivery?: QueueDeliveryFact | null;
}

export interface OutboxSnapshot {
  items: OutboxItem[];
  paused: boolean;
}

const STATUS_LABEL: Record<QueueItemStatus, string> = {
  waiting: "待发送",
  sending: "发送中",
  sent: "已发送",
  failed: "发送失败",
  removed: "已移除",
};

export function queueStatusLabel(
  status: QueueItemStatus,
  source: "local" | "server" = "local"
): string {
  if (source === "server" && status === "waiting") return "已排队";
  return STATUS_LABEL[status];
}

export function outboxStorageKey(
  scope: OutboxScope,
  conversationId: string | number
): string {
  return `ashare.chat.outbox.${scope}.${conversationId}`;
}

function numberOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function attachmentList(value: unknown): UploadedAttachment[] {
  if (!Array.isArray(value)) return [];
  const result: UploadedAttachment[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
    const item = raw as Record<string, unknown>;
    if (typeof item.storage_key !== "string" || !item.storage_key) continue;
    result.push({
      storage_key: item.storage_key,
      name: typeof item.name === "string" && item.name ? item.name : "附件",
      size_bytes: numberOr(item.size_bytes, 0),
      mime: typeof item.mime === "string" ? item.mime : "application/octet-stream",
      kind: item.kind === "image" ? "image" : "file",
    });
  }
  return result;
}

/** 序列化：只写本机 outbox 需要的字段。 */
export function serializeOutbox(snapshot: OutboxSnapshot): string {
  return JSON.stringify({
    version: OUTBOX_VERSION,
    paused: snapshot.paused,
    items: snapshot.items.map((item) => ({
      id: item.id,
      content: item.content,
      attachments: item.attachments,
      createdAt: item.createdAt,
      status: item.status,
      error: item.error,
      replyToId: item.replyToId,
    })),
  });
}

/**
 * 解析持久化 outbox。
 *
 * 刷新/重开后，上次停在 `sending`（请求可能已到服务端也可能没到）或 `sent`（还没被
 * 轮询对账收走）的项一律回到 `waiting`：先等 `/chat/messages` 对账；对不上再用同一
 * `client_message_id` 重发，由服务端幂等去重。坏数据逐项丢弃，不因一条脏记录清空队列。
 */
export function parseOutbox(
  raw: string | null | undefined,
  maxChars?: number
): OutboxSnapshot {
  if (!raw) return { items: [], paused: false };
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { items: [], paused: false };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { items: [], paused: false };
  }
  const record = parsed as Record<string, unknown>;
  const paused = record.paused === true;
  if (!Array.isArray(record.items)) return { items: [], paused };
  const seen = new Set<string>();
  const items: OutboxItem[] = [];
  record.items.forEach((value, index) => {
    if (!value || typeof value !== "object" || Array.isArray(value)) return;
    const rawItem = value as Record<string, unknown>;
    const id = typeof rawItem.id === "string" ? rawItem.id.trim() : "";
    if (!id || seen.has(id)) return;
    const content = typeof rawItem.content === "string" ? rawItem.content : "";
    const attachments = attachmentList(rawItem.attachments);
    if (!content.trim() && attachments.length === 0) return;
    seen.add(id);
    const rawStatus = rawItem.status;
    const status: OutboxStatus =
      rawStatus === "failed" ? "failed" : "waiting";
    const error =
      status === "failed"
        ? typeof rawItem.error === "string" && rawItem.error
          ? rawItem.error
          : "发送失败"
        : undefined;
    // 历史超限项不因升级/限额变化被静默删除：状态里直接显式失败，由用户移除/重试
    const lengthError = maxChars != null ? validateChatText(content, maxChars) : null;
    const replyToId =
      typeof rawItem.replyToId === "number" && Number.isFinite(rawItem.replyToId)
        ? rawItem.replyToId
        : undefined;
    items.push({
      id,
      content,
      attachments,
      createdAt: numberOr(rawItem.createdAt, index),
      status: lengthError ? "failed" : status,
      error: lengthError ?? error,
      ...(replyToId != null ? { replyToId } : {}),
    });
  });
  items.sort((a, b) => a.createdAt - b.createdAt);
  return { items, paused };
}

export function newOutboxItem(input: {
  id: string;
  content: string;
  attachments?: UploadedAttachment[];
  createdAt?: number;
  replyToId?: number;
}): OutboxItem {
  return {
    id: input.id,
    content: input.content,
    attachments: input.attachments ?? [],
    createdAt: input.createdAt ?? Date.now(),
    status: "waiting",
    ...(input.replyToId != null ? { replyToId: input.replyToId } : {}),
  };
}

export function addOutboxItem(
  items: readonly OutboxItem[],
  item: OutboxItem
): OutboxItem[] {
  if (items.some((existing) => existing.id === item.id)) return [...items];
  return [...items, item].sort((a, b) => a.createdAt - b.createdAt);
}

/** 幂等：只把 failed / waiting 置回 waiting；sending/sent 不重复入队。 */
export function retryOutboxItem(
  items: readonly OutboxItem[],
  id: string
): OutboxItem[] {
  return items.map((item) =>
    item.id === id && item.status === "failed"
      ? { ...item, status: "waiting", error: undefined }
      : item
  );
}

/** 移除：正在发送中的项不能移除（避免不知服务端是否已收）；其余直接从队列删除。 */
export function removeOutboxItem(
  items: readonly OutboxItem[],
  id: string
): OutboxItem[] {
  return items.filter((item) => !(item.id === id && item.status !== "sending"));
}

/** 对账：服务端已出现同 client_message_id 的消息，对应本机项让位。 */
export function reconcileOutbox(
  items: readonly OutboxItem[],
  serverClientMessageIds: ReadonlySet<string>
): OutboxItem[] {
  if (serverClientMessageIds.size === 0) return [...items];
  return items.filter((item) => !serverClientMessageIds.has(item.id));
}

export function markOutboxStatus(
  items: readonly OutboxItem[],
  id: string,
  patch: Partial<Pick<OutboxItem, "status" | "error">>
): OutboxItem[] {
  return items.map((item) =>
    item.id === id ? { ...item, ...patch } : item
  );
}

/** 队列展示模型：本机出站 + 服务端待答消息，按时间升序；同 client id 只留服务端真相。 */
export function buildQueueDisplay(
  local: readonly OutboxItem[],
  serverPending: readonly ServerPendingItem[]
): QueueDisplayItem[] {
  const serverIds = new Set(serverPending.map((item) => item.clientMessageId));
  const rows: QueueDisplayItem[] = [];
  for (const item of local) {
    if (serverIds.has(item.id)) continue;
    rows.push({
      id: `local:${item.id}`,
      clientMessageId: item.id,
      content: item.content,
      attachments: item.attachments,
      createdAt: item.createdAt,
      source: "local",
      status: item.status,
      label: queueStatusLabel(item.status, "local"),
      error: item.error,
      canRetry: item.status === "failed",
      canRemove: item.status !== "sending",
      version: 0,
      priorityOrder: null,
      isPriority: false,
      canEdit: item.status === "waiting",
      canPromote: false,
    });
  }
  for (const item of serverPending) {
    rows.push({
      id: `server:${item.clientMessageId}`,
      clientMessageId: item.clientMessageId,
      content: item.content,
      attachments: [],
      createdAt: item.createdAt,
      source: "server",
      status: "waiting",
      label: queueStatusLabel("waiting", "server"),
      canRetry: false,
      canRemove: false,
    });
  }
  rows.sort((a, b) => a.createdAt - b.createdAt);
  return rows;
}

/**
 * 服务端持久队列 → 展示行。
 *
 * `sent` / `cancelled` 是终态，不出现在待发面板；`queued` 等当前轮/前序项完成，
 * `claimed` 正在写 `human.directive`（不可取消），`failed` 保留错误并可显式重试。
 * 服务端不做 pause/steer/resume：这些行只反映排队、取消、重试三种真实动作。
 */
export function buildServerQueueDisplay(
  queue: readonly ServerQueueItemFact[]
): QueueDisplayItem[] {
  const rows: QueueDisplayItem[] = [];
  for (const item of queue) {
    if (item.status === "sent" || item.status === "cancelled") continue;
    const failed = item.status === "failed";
    const claimed = item.status === "claimed";
    const attachmentNames = (item.attachments ?? []).map(
      (file) => (typeof file?.name === "string" && file.name) || "附件"
    );
    rows.push({
      id: `server:queue:${item.id}`,
      clientMessageId: item.client_message_id ?? `queue-item-${item.id}`,
      content: item.content,
      attachments: [],
      ...(attachmentNames.length > 0 ? { attachmentNames } : {}),
      createdAt: Date.parse(item.created_at ?? "") || item.id,
      source: "server",
      status: failed ? "failed" : "waiting",
      label: failed
        ? "发送失败"
        : claimed
          ? "派发中"
          : queueStatusLabel("waiting", "server"),
      ...(failed
        ? { error: item.error?.message || "发送失败" }
        : {}),
      canRetry: failed && item.can_retry,
      canRemove: item.can_cancel,
      serverState: failed ? "failed" : claimed ? "claimed" : "queued",
      version: item.version ?? 0,
      priorityOrder: item.priority_order ?? null,
      isPriority: item.priority_order != null,
      canEdit: item.can_edit ?? item.status === "queued",
      canPromote:
        item.can_promote ?? (item.status === "queued" && item.priority_order == null),
      ...(item.delivery !== undefined ? { delivery: item.delivery } : {}),
    });
  }
  return rows;
}

/**
 * 合并本机 outbox、服务端未答消息和持久队列行：同 client_message_id 以服务端队列为准，
 * 不让同一消息在面板里出现两次；服务端队列行带上真实的取消/重试能力。
 */
export function mergeServerQueueDisplay(
  base: readonly QueueDisplayItem[],
  serverQueue: readonly ServerQueueItemFact[]
): QueueDisplayItem[] {
  const serverRows = buildServerQueueDisplay(serverQueue);
  if (serverRows.length === 0) return [...base];
  const replaced = new Set(serverRows.map((row) => row.clientMessageId));
  // 服务端列表已按真实派发顺序返回（优先项按提升时间 FIFO 在前，普通项按入队 id 在后），
  // 前端不得再按 createdAt 重排；本机未入队项排在服务端队列之后。
  const rows = base.filter(
    (row) => row.source !== "server" && !replaced.has(row.clientMessageId)
  );
  return [...serverRows, ...rows];
}

export interface QueueSlice<T> {
  visible: T[];
  hidden: number;
  total: number;
}

/**
 * 折叠：默认只显示最新 3 条；展开最多 10 条，其余明确计数（不静默丢）。
 * 顺序保持时间升序（最新在最后），和对话流一致。
 */
export function sliceQueue<T>(
  items: readonly T[],
  expanded: boolean
): QueueSlice<T> {
  const total = items.length;
  const limit = expanded ? QUEUE_EXPANDED_MAX : QUEUE_COLLAPSED_COUNT;
  const visible = total > limit ? items.slice(total - limit) : [...items];
  return { visible, hidden: total - visible.length, total };
}

export function mergedBatchChars(contents: readonly string[]): number {
  return contents.reduce(
    (sum, content, index) =>
      sum +
      Array.from(content).length +
      MERGED_MESSAGE_OVERHEAD +
      (index > 0 ? MERGED_SEPARATOR.length : 0),
    0
  );
}

export type DispatchDecision =
  | { kind: "idle"; reason: "empty" | "paused" | "sending" | "active-turn" | "server-pending" | "failed-earlier" | "awaiting-reconcile" }
  | { kind: "dispatch"; item: OutboxItem }
  | { kind: "length-error"; item: OutboxItem; message: string }
  | { kind: "budget-blocked"; item: OutboxItem; pendingChars: number; wouldBeChars: number };

export interface DispatchContext {
  mode: QueueMode;
  paused: boolean;
  activeTurn: boolean;
  maxChars: number;
  serverPending: readonly ServerPendingItem[];
}

/**
 * 选出下一条可投递的 outbox 项。
 *
 * 逐条：
 * - 当前有 running turn / 服务端还有未回复 pending → 等，不投（否则后端会把两条并成一轮）；
 * - 本机只要有 sending/sent/failed（含失败在前）都先停下：严格按提交顺序，失败需重试/移除；
 * - 只投最早的 waiting。
 *
 * 合并（仅单聊；群聊调用方传 one-by-one）：
 * - 允许当前轮运行中继续把本批待发项投成 pending，等 listener 下一轮一起合并；
 * - 同一时刻只飞一个 POST；失败项仍挡在后面的项之前；
 * - 已排队（服务端 pending / 本机尚未对账的 sent）+ 候选的合并正文不能超过 `maxChars`，
 *   超了不截断、不丢弃，留在队列里并返回 `budget-blocked` 供界面提示。
 */
export function decideDispatch(
  items: readonly OutboxItem[],
  context: DispatchContext
): DispatchDecision {
  if (context.paused) return { kind: "idle", reason: "paused" };
  if (items.length === 0) return { kind: "idle", reason: "empty" };
  if (items.some((item) => item.status === "sending")) {
    return { kind: "idle", reason: "sending" };
  }
  const mode = isQueueMode(context.mode) ? context.mode : DEFAULT_QUEUE_MODE;

  if (mode === "one-by-one") {
    if (context.activeTurn) return { kind: "idle", reason: "active-turn" };
    if (context.serverPending.length > 0) {
      return { kind: "idle", reason: "server-pending" };
    }
    if (items.some((item) => item.status === "sent")) {
      return { kind: "idle", reason: "awaiting-reconcile" };
    }
    if (items.some((item) => item.status === "failed")) {
      return { kind: "idle", reason: "failed-earlier" };
    }
    const candidate = items.find((item) => item.status === "waiting");
    if (!candidate) return { kind: "idle", reason: "empty" };
    const lengthError = validateChatText(candidate.content, context.maxChars);
    if (lengthError) {
      return { kind: "length-error", item: candidate, message: lengthError };
    }
    return { kind: "dispatch", item: candidate };
  }

  // merged：先按顺序检查最早一个未决项
  let candidate: OutboxItem | null = null;
  for (const item of items) {
    if (item.status === "failed") {
      return { kind: "idle", reason: "failed-earlier" };
    }
    if (item.status === "sent") continue;
    if (item.status === "waiting") {
      candidate = item;
      break;
    }
  }
  if (!candidate) return { kind: "idle", reason: "empty" };
  const lengthError = validateChatText(candidate.content, context.maxChars);
  if (lengthError) {
    return { kind: "length-error", item: candidate, message: lengthError };
  }
  const seenIds = new Set<string>();
  const existingContents: string[] = [];
  for (const pending of context.serverPending) {
    if (seenIds.has(pending.clientMessageId)) continue;
    seenIds.add(pending.clientMessageId);
    existingContents.push(pending.content);
  }
  for (const item of items) {
    if (item.status !== "sent" || seenIds.has(item.id)) continue;
    seenIds.add(item.id);
    existingContents.push(item.content);
  }
  const pendingChars = mergedBatchChars(existingContents);
  const wouldBeChars = mergedBatchChars([
    ...existingContents,
    candidate.content,
  ]);
  if (existingContents.length > 0 && wouldBeChars > context.maxChars) {
    return {
      kind: "budget-blocked",
      item: candidate,
      pendingChars,
      wouldBeChars,
    };
  }
  return { kind: "dispatch", item: candidate };
}

/** 本地队列是否还有可以因「停止/中断」被暂停的待发项。 */
export function hasLocalPending(items: readonly OutboxItem[]): boolean {
  return items.some(
    (item) => item.status === "waiting" || item.status === "sending"
  );
}
