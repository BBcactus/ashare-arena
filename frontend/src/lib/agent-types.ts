import type { AgentId, PrincipalId } from "@/lib/identity-ids";
/**
 * agent 领域接口类型（对话 / 自选 / 身份）。
 *
 * 后端 `app/agent/api/routes.py` 的读接口统一返回 `{fact,gap,evidence,as_of}`，
 * 数据在 `fact` 里；`/agent/me` 是身份自述，直接返回对象。
 */

import type { RoomAttachment, UploadedAttachment } from "@/lib/room-types";
import type { Quote, ToolResult } from "@/lib/types";

export type OutputKind = "diary" | "plan_review" | "daily_review" | "research" | "note";
export type OutputVisibility = "private" | "owner" | "room";

export interface AgentOutput {
  id: number;
  agent_id: AgentId;
  slug: string;
  kind: OutputKind;
  title: string;
  as_of: string;
  visibility: OutputVisibility;
  room_id: number | null;
  excerpt: string;
  source_path: string | null;
  content_path: string | null;
  version: number;
  size_bytes: number;
  content_sha256: string;
  trace_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface AgentOutputDetail extends AgentOutput {
  content_md: string;
}

export interface AgentOutputsFact {
  items: AgentOutput[];
  count: number;
  limit: number;
}

/** REST OutputWriteBody uses content/path; read results use content_md/source_path. */
export interface OutputWriteBody {
  kind: OutputKind;
  title: string;
  slug: string;
  content: string;
  path?: string | null;
  visibility?: OutputVisibility | null;
  room_id?: number | null;
  confirm_share?: boolean;
  as_of?: string;
}

export interface OutputWriteFact {
  id: number;
  slug: string;
  created: boolean;
  changed: boolean;
  visibility: OutputVisibility;
}

export type MessageRole = "user" | "agent" | "system";
export type WatchSource = "agent" | "user";

export interface ChatMessage {
  id: number;
  /** 这条对话属于哪个 agent（单聊归属判定用） */
  agent_id?: AgentId | null;
  role: MessageRole;
  content: string;
  trace_id: string | null;
  /** 一轮对话的批次（`turn-{client_message_id}`），agent 气泡与事件流对齐用 */
  batch_id?: string | null;
  /** 前端幂等键：乐观消息与后端消息按它对齐 */
  client_message_id?: string | null;
  meta: Record<string, unknown>;
  /** 单聊附件（与房间附件同构，下载走 `/chat/attachments/{id}`） */
  attachments?: ChatAttachment[];
  created_at: string | null;
  /** 撤回时间：非空即「已撤回」，正文仍在库里供审计（`docs/chat-ui.md` §4.4） */
  recalled_at?: string | null;
}

/** 单聊附件：字段与房间附件一致，只是下载路由不同。 */
export type ChatAttachment = RoomAttachment;
export type ChatUpload = UploadedAttachment;

/** 消息块：正文之外的结构化内容（`meta.blocks` / turn 事件流 `block`）。 */
export type MessageBlock = ThinkingBlock | TradeBlock | QuoteBlock;

export interface ThinkingBlock {
  type: "thinking";
  text: string;
}

/** 单笔委托/成交（MCP `order_place` / `order_cancel` 的结果）。 */
export interface TradeBlock {
  type: "trade";
  tool_use_id?: string;
  order_id?: number | null;
  code: string;
  name?: string;
  side: string;
  price: number | string | null;
  qty: number | null;
  filled_qty?: number | null;
  avg_fill_price?: number | string | null;
  status: string;
  reason?: string;
  as_of?: string | null;
}

/** 单只行情（MCP `quote_get` 的结果）。 */
export interface QuoteBlock {
  type: "quote";
  tool_use_id?: string;
  code: string;
  name?: string;
  price: number | string | null;
  change_pct?: number | string | null;
  prev_close?: number | string | null;
  limit_up?: number | string | null;
  limit_down?: number | string | null;
  as_of?: string | null;
  source?: string;
}

const BLOCK_TYPES = new Set(["thinking", "trade", "quote"]);

/** 把 `meta.blocks`（后端落库的 JSON）收窄成已知块；脏数据直接丢弃。 */
export function parseMessageBlocks(raw: unknown): MessageBlock[] {
  const list = Array.isArray(raw) ? raw : raw && typeof raw === "object" ? [raw] : [];
  return list.filter(
    (item): item is MessageBlock =>
      typeof item === "object" &&
      item !== null &&
      BLOCK_TYPES.has(String((item as { type?: unknown }).type))
  );
}

export interface ChatFact {
  items: ChatMessage[];
  count: number;
  /** 这个方向还有更早的消息（`before_id` 向上翻页用；老后端不返回时按 false） */
  has_more?: boolean;
}

/** `GET /api/v1/chat/active-turn`：该 agent 当前正在跑的一轮（没有就全 null）。 */
export interface ActiveTurnFact {
  batch_id: string | null;
  session_id: string | null;
  origin: string | null;
  started_at: string | null;
  /** 本轮在该 agent 当前对话里的序号（1 起算；失败/超时的轮也占号）。没有在跑的轮为 null。 */
  turn_index: number | null;
}

export type ActiveTurnResult = ToolResult<ActiveTurnFact>;

/** 自选阈值的指标（与后端 `app/agent/domain/watch.py` 的个股 `STOCK_METRICS` 对齐）。 */
export type WatchConditionMetric =
  | "price"
  | "change_pct"
  | "limit_up"
  | "limit_down"
  | "volume_ratio";

export type WatchConditionOp = ">=" | "<=" | ">" | "<";

/** 个股事件型条件（与后端 `WatchEvent` 对齐）：当日盘中事实成立即触发。 */
export type WatchEventName =
  | "first_seal"
  | "re_seal"
  | "broken_board"
  | "seal_ratio_drop";

/**
 * 一条阈值。`value` 是字符串化的 Decimal：涨跌幅是比例（0.05 = 5%），价格是元，
 * 量比是倍数（2 = 2 倍）。
 */
export interface WatchThresholdCondition {
  metric: WatchConditionMetric;
  op: WatchConditionOp;
  value: string;
}

/** 一条事件条件：当日首次封板 / 回封 / 单票炸板 / 封单比骤降（仅个股）。 */
export interface WatchEventCondition {
  event: WatchEventName;
}

/** 阈值条件之间 AND、事件条件之间 OR；混用须阈值全满足且至少一个事件成立。 */
export type WatchCondition = WatchThresholdCondition | WatchEventCondition;

/** 命中后：every 每天再报（同一方向每日一次），once 只报一次并自动到期。 */
export type WatchOnTrigger = "every" | "once";

export interface WatchItem {
  id: number;
  code: string;
  name: string;
  source: WatchSource;
  note: string;
  /** 到期时间（北京 ISO）；null = 不过期（历史数据） */
  expires_at: string | null;
  /** 阈值 AND / 事件 OR；空数组 = 按涨跌停提醒 */
  conditions: WatchCondition[];
  on_trigger: WatchOnTrigger;
  created_at: string | null;
  /** 加入时快照：现价（元），null = 创建时无有效行情 */
  add_price: string | null;
  /** 加入时当日涨跌幅（ratio，0.0512 = +5.12%），null = 无快照 */
  add_change_pct: string | null;
  /** 加入时行情 as_of（北京 ISO），null = 无快照 */
  add_quote_at: string | null;
}

export interface WatchFact {
  items: WatchItem[];
  count: number;
}

/** 用户视角的自选条目：多一个归属 agent（写操作要打给这个 agent）。 */
export interface MyWatchItem extends WatchItem {
  agent_id: AgentId | null;
  agent_name: string | null;
}

export interface MyWatchFact {
  items: MyWatchItem[];
  count: number;
}

export interface QuotesFact {
  items: Quote[];
  count: number;
  /** 拿不到行情的代码（缺数据不当 0）。 */
  missing: string[];
}

export interface Mandate {
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

/** `GET /api/v1/agent/me`（开发模式未配 apikey 时后端退化为第一个 agent）。 */
export interface AgentMe {
  agent_id: AgentId;
  principal_id: PrincipalId;
  name: string;
  role: string;
  status: "active" | "paused" | "disabled";
  auto_level: "L0" | "L1" | "L2";
  can_write: boolean;
  autoexec_enabled: boolean;
  memory_namespace: string;
  mandate: Mandate;
  dev_mode: boolean;
  /** 执行端（listener）是否在线：服务端 bridge_channel 心跳，TTL 90s。
   *  `status` 是身份状态，不是「执行端活着」——字段缺失（老后端）按离线处理。 */
  online?: boolean;
  last_seen_at?: string | null;
  /** 本机技能包版本（listener 心跳自报）；没装/老 listener 不报时为 null。 */
  skill_version?: string | null;
  /** 服务端比对结果：本机 skill 落后于当前包。老后端/老 listener 不返回，按 false。 */
  skill_outdated?: boolean;
  /** 服务端当前技能包版本，提示「落后到哪一版」用。 */
  latest_skill_version?: string;
}

export type ChatMessagesResult = ToolResult<ChatFact>;
export type WatchlistResult = ToolResult<WatchFact>;
export type MyWatchlistResult = ToolResult<MyWatchFact>;
export type QuotesResult = ToolResult<QuotesFact>;

export interface SendDirectiveResult {
  message: ChatMessage;
  event_id: number;
  woken_agents: AgentId[];
}

export interface SendMessageResult {
  message: ChatMessage;
  event_id: number | null;
  woken_agents: AgentId[];
  batch_id: string;
  /** 幂等命中：同一条 message 已存在，不会再唤醒 */
  deduped: boolean;
  /** 持久队列项（服务端落库的排队状态）；命中同 client_message_id 时复用原项 */
  queue?: import("./chat-outbox").ServerQueueItemFact | null;
  queued?: boolean;
  dispatched?: boolean;
  dispatch_reason?: string;
}

export type ActivityKind = "wake" | "note" | "plan" | "agenda" | "event";

/**
 * `/resume` 的一条历史会话。
 *
 * 服务端已把 JS(`acp:<cli>:history`) 里的记录折算成展示字段，前端不再二次解析——
 * 记录格式属于 listener 的契约（`app/agent/listener/acp/session_reuse.py`）。
 */
export interface AcpSessionItem {
  /** 1 起的序号，`/resume <序号>` 就按它选 */
  index: number;
  session_id: string;
  /** ISO 时间（带 +08:00），展示用 `formatBeijingTime` */
  ended_at: string;
  turns: number;
  total_tokens: number;
  context_tokens: number;
  /** 该会话第一条用户消息的前 60 字；没有就空串 */
  summary: string;
  /** 是不是当前正在用的那一段 */
  current: boolean;
}

export interface AcpSessionListResult {
  command: "resume";
  list: true;
  /** 当前执行端是否支持 ACP 复用（claude / codex） */
  supported: boolean;
  enabled: boolean;
  cli: string;
  limit: number;
  items: AcpSessionItem[];
  message: string;
}

/** `/chat/commands` 的结果：列表 / 成功 / 被拒共用一个形状，`applied` 区分。 */
export interface ChatCommandResult {
  command: "new" | "resume";
  applied?: boolean;
  /** 被拒原因（进行中轮次、序号越界、执行端不支持…） */
  reason?: string;
  message?: string;
  session_id?: string;
  turns?: number;
  archived?: boolean;
  list?: boolean;
  items?: AcpSessionItem[];
  supported?: boolean;
  enabled?: boolean;
  cli?: string;
  limit?: number;
}

/** ACP 会话复用开关。`ARENA_ACP_REUSE` 是 listener 本机覆盖，不在这里体现。 */
export interface AcpReuseResult {
  enabled: boolean;
  supported: boolean;
  cli: string;
  retention: number;
}

/** 会话策略的三档（与 listener `session_policy.py` 同口径）。 */
export type SessionMode = "continuous" | "daily" | "idle";

export interface SessionPolicySettings {
  mode: SessionMode;
  idle_minutes: number;
  rotate_tokens: number;
  handoff_turns: number;
}

/** listener 真正换会话后上报的短原因（不含私聊正文）。 */
export interface SessionSwitchInfo {
  /** epoch 秒 */
  at: number;
  reason: string;
  mode: string;
  transport: "acp" | "cli" | string;
  session_id: string;
  line: string;
}

export type CapabilitySupport = "supported" | "unsupported" | "unknown";

export interface SessionCapabilities {
  session_recovery: {
    supported: CapabilitySupport;
    enabled: "enabled" | "disabled" | "unknown";
    observed_transport: string;
    /** 实际传输层握手/调用声明的恢复方式（session/resume / session/load / cli --resume）。 */
    resume_method?: string;
    reason: string;
  };
  native_memory: {
    supported: CapabilitySupport;
    enabled: "enabled" | "disabled" | "unknown";
    reason: string;
  };
}

export interface SessionPolicyResult {
  policy: SessionPolicySettings;
  effective: SessionPolicySettings & {
    mode_label: string;
    reuse_enabled: boolean;
  };
  supported: boolean;
  cli: string;
  supported_reason: string;
  last_switch: SessionSwitchInfo | null;
  modes: { value: SessionMode; label: string }[];
  /** GET 带上；PUT 只回 policy/effective，不重复能力探测 */
  capabilities?: SessionCapabilities;
  message?: string;
}

/** ACP `configOptions` 里的模型项（value 是不透明串，DSH 为 JSON [provider, model]）。 */
export interface ModelChoice {
  value: string;
  name: string;
  description?: string;
  advertised?: boolean;
}

export interface ModelChoiceGroup {
  group: string;
  name: string;
  options: ModelChoice[];
}

export type ModelSelectionStatus = "supported" | "unsupported" | "unknown";

/** 模型选择模式：跟随本地默认（不向 ACP 传 model）或 owner 显式覆盖。 */
export type ModelSelectionMode = "follow_local" | "override";

export interface ModelOverrideError {
  code: string;
  message: string;
  action: string;
  selected_value: string;
  observed_current_value: string;
}

/** `GET/PUT/DELETE /agent/model-selection`：选择独立于会话映射/session id，下一轮生效。 */
export interface ModelSelectionResult {
  source: string;
  supported: boolean;
  status: ModelSelectionStatus;
  reason: string;
  /** 当前模式：follow_local = 跟随本地默认（selected_value=null）；override = 显式覆盖。 */
  mode: ModelSelectionMode;
  selected_value: string | null;
  selected: ModelChoice | null;
  observed_current: ModelChoice | null;
  effective: ModelChoice | null;
  pending: boolean;
  selection_valid: boolean;
  /** 覆盖已失效（本地模型改名/移除）时的可操作错误；未失效为 null。 */
  override_error: ModelOverrideError | null;
  groups: ModelChoiceGroup[];
  models: ModelChoice[];
  /** epoch 秒 */
  observed_at: number | null;
  observed_transport: string;
  observed_cli: string;
  /** 最近一次观测来源：对话握手 / 空闲预检 / 尚未观测（空串）。 */
  observed_source: ModelObservedSource;
  /** 认领方 listener 是否已上报「支持模型目录预检」能力位。 */
  preflight_supported: boolean;
  /** 已登记的手动刷新请求是否尚未被 listener 回执。 */
  refresh_pending: boolean;
  /** 最近一次刷新请求时间（epoch 秒）；从未请求为 null。 */
  refresh_requested_at: number | null;
  /** 仅 DELETE 清除响应：是否真的清掉了一个已有覆盖（幂等，false=本来就没覆盖）。 */
  cleared?: boolean;
  message?: string;
}

export type ModelObservedSource =
  | "turn_session"
  | "preflight_session_options"
  | "";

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
  agent_id: AgentId;
}

