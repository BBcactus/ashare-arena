/**
 * agent 领域接口类型（对话 / 自选 / 身份）。
 *
 * 后端 `app/agent/api/routes.py` 的读接口统一返回 `{fact,gap,evidence,as_of}`，
 * 数据在 `fact` 里；`/agent/me` 是身份自述，直接返回对象。
 */

import type { Quote, ToolResult } from "@/lib/types";

export type MessageRole = "user" | "agent" | "system";
export type WatchSource = "agent" | "user";

export interface ChatMessage {
  id: number;
  role: MessageRole;
  content: string;
  trace_id: string | null;
  /** 一轮对话的批次（`turn-{client_message_id}`），agent 气泡与事件流对齐用 */
  batch_id?: string | null;
  /** 前端幂等键：乐观消息与后端消息按它对齐 */
  client_message_id?: string | null;
  meta: Record<string, unknown>;
  created_at: string | null;
}

export interface ChatFact {
  items: ChatMessage[];
  count: number;
}

export interface WatchItem {
  id: number;
  code: string;
  name: string;
  source: WatchSource;
  note: string;
  created_at: string | null;
}

export interface WatchFact {
  items: WatchItem[];
  count: number;
}

export interface QuotesFact {
  items: Quote[];
  count: number;
  /** 拿不到行情的代码（缺数据不当 0）。 */
  missing: string[];
}

export interface Mandate {
  capital: number;
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

/** `GET /api/v1/agent/me`（开发模式未配 apikey 时后端退化为第一个 agent）。 */
export interface AgentMe {
  agent_id: number;
  principal_id: number;
  name: string;
  role: string;
  status: "active" | "paused" | "disabled";
  auto_level: "L0" | "L1" | "L2";
  can_write: boolean;
  autoexec_enabled: boolean;
  memory_namespace: string;
  mandate: Mandate;
  dev_mode: boolean;
}

export type ChatMessagesResult = ToolResult<ChatFact>;
export type WatchlistResult = ToolResult<WatchFact>;
export type QuotesResult = ToolResult<QuotesFact>;

export interface SendDirectiveResult {
  message: ChatMessage;
  event_id: number;
  woken_agents: number[];
}

export interface SendMessageResult {
  message: ChatMessage;
  event_id: number | null;
  woken_agents: number[];
  batch_id: string;
  /** 幂等命中：同一条 message 已存在，不会再唤醒 */
  deduped: boolean;
}

export type ActivityKind = "wake" | "note" | "plan" | "agenda" | "event";

/** 活动分类（后端 `ActivityCategory` 同一套取值） */
export type ActivityCategory =
  | "trade"
  | "market"
  | "risk"
  | "plan"
  | "memory"
  | "system";

/** payload 里能点开的关联对象（股票 / 订单 / 比赛 / 笔记…） */
export interface ActivityRelated {
  type: string;
  label: string;
  value: string;
}

export interface ActivityItem {
  kind: ActivityKind;
  category: ActivityCategory;
  /** ISO 时间（后端已转 +08:00） */
  at: string;
  title: string;
  detail: Record<string, unknown>;
  /** 源事件（唤醒items 也有），详情面板用它拉同 trace 链路 */
  event_id?: number | null;
  trace_id?: string | null;
  severity?: number | null;
  event_type?: string | null;
  subject?: { type: string; id: string } | null;
  related?: ActivityRelated[];
}

export interface ActivityFact {
  items: ActivityItem[];
  count: number;
  category: ActivityCategory | null;
  categories: ActivityCategory[];
}

export interface EventRecord {
  id: number;
  type: string;
  severity: number;
  subject_type: string;
  subject_id: string;
  payload: Record<string, unknown>;
  origin: string;
  trace_id: string;
  as_of: string;
  created_at: string;
}

export interface EventDetailFact {
  event: EventRecord;
  /** 同 trace 的上下游事件（按 id 升序） */
  chain: EventRecord[];
  agent_id: number;
}

