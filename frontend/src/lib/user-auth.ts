import type { AgentId, PrincipalId, UserId } from "@/lib/identity-ids";
/**
 * 用户登录态 API 层：JWT（+ 调用方显式声明的 agent 作用域）。
 *
 * 身份模型是 **user 1─n agent**：`/agent/*`、`/chat/*`、`/watchlist` 这类 agent 通道
 * 需要 `X-Arena-Agent: <agent_id>`，**由调用方按「这条数据属于哪个 agent」显式传**，
 * 不再有全局「当前选中的 agent」兜底；`/my/*` 只认 JWT。
 * 存储部分在 `lib/auth-storage.ts`（给 api.ts 复用，避免循环依赖）。
 */
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "@/lib/api";
import type { AgentMemoryGraph, MemoryStatus } from "@/lib/memory-graph";
import type { PaginationMeta } from "@/lib/types";

export { currentToken, useAuthStore } from "@/lib/auth-storage";

export interface UserMe {
  id: UserId;
  principal_id: PrincipalId;
  username: string;
  display_name: string;
  status: string;
  last_login_at: string | null;
  created_at: string | null;
  agent_count?: number;
}

export interface MyAgentMandate {
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

/** 执行端引擎（`agent.engine`）：决定 listener 用哪个 CLI 跑，答案里要能一眼看出来。 */
export type AgentEngine = "claude" | "codex" | "dsh" | "workbuddy" | "other";

export const AGENT_ENGINES: { value: AgentEngine; label: string; hint: string }[] = [
  { value: "claude", label: "Claude Code", hint: "claude CLI（本机已登录）" },
  { value: "codex", label: "Codex", hint: "codex exec" },
  { value: "dsh", label: "DSH", hint: "DSH CLI" },
  { value: "workbuddy", label: "WorkBuddy", hint: "WorkBuddy CLI" },
  { value: "other", label: "其他", hint: "其他兼容 CLI（listener --cli 自定）" },
];

export function engineLabel(engine?: string | null): string {
  if (!engine) return "未绑定";
  return AGENT_ENGINES.find((item) => item.value === engine)?.label ?? engine;
}

/**
 * 绑定/切换角色时后端按预设带出订阅后的回执（item 137）。
 *
 * `applied` 非空 = 当时订阅为空、已直接把这几条写进去；为空而 `suggested` 非空 =
 * 已有订阅没被覆盖，这几条只是「角色建议再订阅」。
 */
export interface AgentSubscriptionPreset {
  role: string;
  role_preset?: string[];
  playbook_preset?: string[];
  preset?: string[];
  applied: string[];
  suggested: string[];
}

/** listener 心跳上报的本机 `tools/` 自建工具（只读清单：名字/大小/时间；不含内容、不执行）。 */
export interface LocalToolInfo {
  name: string;
  size: number;
  updated_at: string | null;
}

export interface MyAgent {
  agent_id: AgentId;
  principal_id: PrincipalId;
  name: string;
  role: string;
  /** 主打法：prompt 拼装 / 预设订阅 / 风控只读这一个；编辑弹窗用它回显。 */
  playbook_id?: number | null;
  /** 附加打法（参考清单，不参与 prompt 与风控）；老后端没有这个键时按空处理。 */
  additional_playbook_ids?: number[] | null;
  status: string;
  auto_level: string;
  /** 自动执行总开关：false 时平台唤醒不代下单（owner 直接指令仍可执行）；撤单永远放行 */
  autoexec_enabled: boolean;
  owner_user_id: UserId | null;
  mandate: MyAgentMandate;
  /** 绑定的执行端；`null` = 还没配对（记忆仍在，换引擎不影响历史） */
  engine?: AgentEngine | null;
  engine_bound_at?: string | null;
  /** 在线状态来自 listener 心跳（30s 一次，90s 无心跳算离线） */
  online?: boolean;
  last_seen_at?: string | null;
  /**
   * 执行端四态（item 204）：`online` / `stale`（还没到失联阈值）/ `lost`（失联）/
   * `absent`（从没心跳过）。由后端 `presence.classify_listener` 判定，前端不自己算阈值。
   */
  listener_state?: "online" | "stale" | "lost" | "absent" | null;
  /** 最后一次心跳静默了多少秒；从没心跳过是 `null` */
  listener_silent_seconds?: number | null;
  /** 失联太久，看门狗自愈已经不指望，需要人上手 */
  listener_need_manual?: boolean;
  /** listener 自报的版本与能力——用户据此判断要不要更新 */
  listener_version?: string | null;
  capabilities?: string[] | null;
  latest_version?: string;
  outdated?: boolean;
  missing_capabilities?: string[];
  /** item 621：listener 心跳上报的本机只读状态（旧版 listener 不报 → 空列表 / null）。 */
  memory_conflicts?: string[];
  local_tools?: LocalToolInfo[];
  local_state_reported_at?: string | null;
  /** 近 1 小时检测到多个 listener 同时认领该 agent（只提示，不做互斥）。 */
  listener_conflict_at?: string | null;
  listener_conflict_peers?: string[];
  /** 软删水位：有历史的 agent 删除后行还在，列表里显示「已删除」并可看历史。 */
  deleted_at?: string | null;
  /** 只有 `PATCH /my/agents/{id}` 改了角色或打法时才有这个键。 */
  subscription_preset?: AgentSubscriptionPreset;
}

/**
 * `/my/agents` 的筛选口径：`active|paused|disabled` 是运营状态（只含未删除行），
 * `deleted` 是「已删除」维度，`all` 连已删除一起列——别把 deleted 并进 disabled。
 */
export type MyAgentFilter = "all" | "active" | "paused" | "disabled" | "deleted";

export interface LoginResult {
  access_token: string;
  token_type: string;
  expires_at: string;
  user: UserMe;
}

export function loginUser(username: string, password: string) {
  return apiPost<LoginResult>("/auth/login", { username, password });
}

export function registerUser(
  username: string,
  password: string,
  displayName = "",
  inviteCode = ""
) {
  const code = inviteCode.trim();
  return apiPost<UserMe>("/auth/register", {
    username,
    password,
    display_name: displayName,
    ...(code ? { invite_code: code } : {}),
  });
}

export function fetchMe() {
  return apiGet<UserMe>("/auth/me");
}

export interface AgentListFact {
  items: MyAgent[];
  count: number;
  /** 后端真实总数（`shared/kernel/pagination`），前端不自己数 */
  pagination: PaginationMeta;
}

export function fetchMyAgents(
  page = 1,
  pageSize = 20,
  status: MyAgentFilter | "" = ""
) {
  return apiGet<AgentListFact>("/my/agents", {
    page,
    page_size: pageSize,
    ...(status ? { status } : {}),
  });
}

/** 删除前预检：有没有历史决定这次是硬删还是软删（`mode` 由后端算）。 */
export interface AgentDeletePreview {
  has_history: boolean;
  counts: Record<string, number>;
}

export function fetchAgentDeletePreview(agentId: AgentId) {
  return apiGet<AgentDeletePreview>(`/my/agents/${agentId}/delete-preview`);
}

/** 详情：基础信息 + 在线状态 + 历史摘要（完整时间线走 `fetchAgentHistory`）。 */
export interface AgentPermissionModeOption {
  value: string;
  label: string;
  description: string;
  risk: string;
}

export interface AgentPermissionModeState {
  supported: boolean;
  provider: string;
  options: AgentPermissionModeOption[];
  default_mode?: string | null;
  status?: "supported" | "partial" | "unsupported" | "default" | "configured";
  reason: string;
  value: string | null;
  configured: boolean;
  source?: "agent" | "default" | "unsupported";
  enforced_by: string;
  enforcement?: string;
}

export type MyAgentDetail = MyAgent & {
  history_summary: AgentHistorySummary;
  /**
   * 联网开关（`agent.allow_web`，片 D 下放）。**这个 agent 自己的值**，缺配置行=开；
   * 写入口是 `setAgentWebAccess`（设置抽屉里的开关）。
   */
  allow_web?: boolean;
  /** 逐 agent ACP 权限档位（provider 原生模式；DSH 明确 supported=false）。 */
  permission_mode?: AgentPermissionModeState;
};

export function fetchMyAgent(agentId: AgentId) {
  return apiGet<MyAgentDetail>(`/my/agents/${agentId}`);
}

/** 平台能力升级记录（skill / listener 的真实版本变化，仅不含首次基线）。 */
export interface AgentCapabilityUpgrade {
  component: "skill" | "listener";
  component_label: string;
  from_version: string | null;
  to_version: string;
  observed_at: string;
  delivered_at: string | null;
  source: string | null;
  description: string;
}

export interface AgentCapabilityUpgradeFact {
  agent_id: AgentId;
  items: AgentCapabilityUpgrade[];
  count: number;
}

export function fetchMyAgentCapabilityUpgrades(agentId: AgentId) {
  return apiGet<AgentCapabilityUpgradeFact>(
    `/my/agents/${agentId}/capability-upgrades`
  );
}

/** 逐 agent 开/关联网；服务端下一轮唤醒即生效（listener 每轮拉 `/agent/me`）。 */
export function setAgentWebAccess(agentId: AgentId, allowWeb: boolean) {
  return apiPut<unknown>(`/my/agents/${agentId}/web-access`, {
    allow_web: allowWeb,
  });
}

/** 逐 agent ACP 权限档位（provider 原生 mode id；缺省=默认 full）；provider 不支持时后端 422。 */
export function setAgentPermissionMode(
  agentId: AgentId,
  mode: string | null,
) {
  return apiPut<unknown>(`/my/agents/${agentId}/permission-mode`, { mode });
}

// -- 渠道绑定（`/my/agents/{id}/channels`，S4） ----------------------------
//
// owner 只能改已有绑定，**没有建绑定接口**：原始 external_id 只由管理员代配，
// owner 的入口是配对码（S5）。外部 id 一律只回掩码（`ou_1…cdef`）。
// 前缀与其余 owner 接口一致都是 `my`（`/api/v1/my/agents/...`）。

export type MyAgentChannelReplyMode = "mirror" | "mention_only" | "off";

export interface MyAgentChannelBinding {
  id: number;
  provider: string;
  target_type: string;
  external_type: string;
  external_id_masked: string;
  external_name: string | null;
  target_kind: string;
  target_id: string;
  direction: string;
  reply_mode: string;
  notify: boolean;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface MyAgentChannelProvider {
  provider: string;
  label: string;
  state: string;
  configured: boolean;
  enabled: boolean;
  source: string;
  missing: string[];
  capabilities: string[];
}

export interface MyAgentChannelIdentity {
  provider: string;
  external_user_id_masked: string;
  display_name: string | null;
  trusted: boolean;
}

export interface MyAgentChannels {
  agent_id: string;
  bindings: MyAgentChannelBinding[];
  identities: MyAgentChannelIdentity[];
  providers: MyAgentChannelProvider[];
  reply_modes: MyAgentChannelReplyMode[];
  target_types: string[];
  as_of: string | null;
}

export interface MyAgentChannelBindingPatch {
  reply_mode?: MyAgentChannelReplyMode;
  notify?: boolean;
  enabled?: boolean;
}

export function fetchMyAgentChannels(agentId: AgentId) {
  return apiGet<MyAgentChannels>(`/my/agents/${agentId}/channels`);
}

export function updateMyAgentChannelBinding(
  agentId: AgentId,
  bindingId: number,
  patch: MyAgentChannelBindingPatch
) {
  return apiPatch<{ binding: MyAgentChannelBinding }>(
    `/my/agents/${agentId}/channels/bindings/${bindingId}`,
    patch
  );
}

export function deleteMyAgentChannelBinding(agentId: AgentId, bindingId: number) {
  return apiDelete<{ binding: MyAgentChannelBinding }>(
    `/my/agents/${agentId}/channels/bindings/${bindingId}`
  );
}

/** 配对码（S5）：短期 bearer secret，只在创建响应里回一次，列表永不回。 */
export type MyAgentChannelExternalType = "user" | "chat";

export interface MyAgentChannelLinkCode {
  code: string;
  provider: string;
  external_type: MyAgentChannelExternalType;
  expires_at: string | null;
  deep_link: string | null;
}

export function createMyAgentChannelLinkCode(
  agentId: AgentId,
  input: { provider: string; external_type: MyAgentChannelExternalType }
) {
  return apiPost<{ link_code: MyAgentChannelLinkCode }>(
    `/my/agents/${agentId}/channels/link-codes`,
    input
  );
}

export function deleteMyAgentChannelLinkCode(agentId: AgentId, code: string) {
  return apiDelete<{ revoked: boolean }>(
    `/my/agents/${agentId}/channels/link-codes/${encodeURIComponent(code)}`
  );
}

// -- 历史数据（`/my/agents/{id}/history`） ----------------------------------

/** `run` = 一轮唤醒/执行；`event` = 关于它的事件（下单、风控、比赛状态…）。 */
export type AgentHistoryKind = "run" | "event";

/** payload 里能点开的关联对象（股票 / 订单 / 比赛…）。 */
export interface AgentHistoryRelated {
  type: string;
  label: string;
  value: string;
}

export interface AgentHistoryItem {
  kind: AgentHistoryKind;
  category: string;
  at: string;
  title: string;
  detail: Record<string, unknown>;
  event_id: number | null;
  trace_id: string | null;
  severity: number | null;
  event_type: string | null;
  subject: { type: string; id: string };
  related: AgentHistoryRelated[];
}

export interface AgentHistoryFact {
  items: AgentHistoryItem[];
  count: number;
  pagination: PaginationMeta;
}

export interface AgentHistorySummary {
  total: number;
  latest_at: string | null;
}

export function fetchAgentHistory(agentId: AgentId, page = 1, pageSize = 20) {
  return apiGet<AgentHistoryFact>(`/my/agents/${agentId}/history`, {
    page,
    page_size: pageSize,
  });
}

// -- 事件 / 行动 / 日记 / 记忆（详情页后四个分区） ----------------------------
// 事件条目与 `AgentHistoryItem` 同构（都是 `event_item` 的输出），行动条目是 run 条目 + 产出。

export interface AgentEventFact {
  items: AgentHistoryItem[];
  count: number;
  pagination: PaginationMeta;
  category: string | null;
}

/** agent 分类（与后端 `activity.py` 的前缀映射一致；`system` 是兜底类）。 */
export const AGENT_EVENT_CATEGORIES = [
  { value: "trade", label: "交易" },
  { value: "market", label: "行情" },
  { value: "risk", label: "风控" },
  { value: "plan", label: "计划" },
  { value: "memory", label: "记忆" },
  { value: "system", label: "系统" },
] as const;

export function fetchAgentEvents(
  agentId: AgentId,
  page = 1,
  pageSize = 20,
  category?: string | null
) {
  return apiGet<AgentEventFact>(`/my/agents/${agentId}/events`, {
    page,
    page_size: pageSize,
    ...(category ? { category } : {}),
  });
}

/** 该轮落库的产出（笔记 / 计划 / 议程）——没有就是空数组，不补默认值。 */
export interface AgentActionOutput {
  kind: "note" | "plan" | "agenda";
  id: number | string;
  title: string;
  at: string;
}

export interface AgentActionItem extends AgentHistoryItem {
  outputs: AgentActionOutput[];
  output_count: number;
}

/**
 * 一条「被跳过、没叫醒」的事件（`subscription_skip`）。
 *
 * 只覆盖发布/重放时落了表的七种原因；「未订阅 / 定向排除 / 超出级别上限 /
 * 赛内收敛」当时不落表，这里不会出现，别把缺行读成没被拦。
 */
export interface AgentActionSkip {
  event_id: number;
  type: string;
  title: string;
  severity: number;
  subject: { type: string; id: string };
  as_of: string;
  reason: string;
}

export interface AgentActionFact {
  items: AgentActionItem[];
  count: number;
  pagination: PaginationMeta;
  /** 只在第一页给：最近 20 条被跳过的事件，翻页不重复带，所以是可选的。 */
  skips?: AgentActionSkip[];
}

export function fetchAgentActions(agentId: AgentId, page = 1, pageSize = 20) {
  return apiGet<AgentActionFact>(`/my/agents/${agentId}/actions`, {
    page,
    page_size: pageSize,
  });
}

/** 一条日记 = 一条 `note`（判断留痕），字段与 `ListNotes` 工具同形。 */
export interface AgentNoteItem {
  note_id: number;
  subject: string;
  claim: string;
  evidence: string;
  confidence: number;
  as_of: string;
  created_at: string;
}

export interface AgentNoteFact {
  items: AgentNoteItem[];
  count: number;
  pagination: PaginationMeta;
}

export function fetchAgentNotes(agentId: AgentId, page = 1, pageSize = 20) {
  return apiGet<AgentNoteFact>(`/my/agents/${agentId}/notes`, {
    page,
    page_size: pageSize,
  });
}

/** 议程收尾时挂上的结论 note（`result_note_id` 非空才有）。 */
export interface AgentAgendaResult {
  note_id: number;
  claim: string;
  created_at: string;
}

/** 状态变更发生时 agent 跑在哪一轮（后端按 `X-Arena-Session` 回查 run_record）。 */
export interface AgentPlanRun {
  session_id: string;
  state: string;
  outcome: string | null;
  origin: string;
  access: string;
  started_at: string;
  ended_at: string | null;
}

/** 计划状态历史的一条：`from` 为空表示创建；`reason` 是 agent 改状态时写的原因。 */
export interface AgentPlanHistoryEntry {
  from: string | null;
  to: string;
  at: string;
  reason: string | null;
  actor_type: string;
  actor_id: string | null;
  session_id: string | null;
  run: AgentPlanRun | null;
}

/** 记忆快照：立场 / 未收尾计划 / 议程（未结在前、最近收尾在后）/ 笔记数。 */
export interface AgentMemory {
  desk: {
    thesis: string;
    watchlist: string[];
    open_questions: string[];
    constraints: Record<string, unknown>;
    last_review: string | null;
    updated_at: string | null;
  };
  plans: {
    plan_id: string;
    thesis: string;
    status: string;
    expiry: string | null;
    triggers: unknown;
    evidence: string | string[];
    sizing: Record<string, unknown>;
    stop: Record<string, unknown>;
    invalidations: unknown[];
    history: AgentPlanHistoryEntry[];
  }[];
  agenda: {
    agenda_id: number;
    kind: string;
    question: string;
    due_at: string | null;
    status: string;
    result_note_id: number | null;
    result: AgentAgendaResult | null;
    completed_at: string | null;
  }[];
  /** 议程全量计数：列表按页截断，这两项是独立 count(*)，不要拿 `agenda.length` 当总数。 */
  agenda_totals: { open: number; closed: number };
  notes: { count: number };
}

export function fetchAgentMemory(agentId: AgentId) {
  return apiGet<AgentMemory>(`/my/agents/${agentId}/memory`);
}

export interface AgentMemoryFile {
  path: string;
  sha256: string;
  size: number;
  version: number | null;
  updated_at: string | null;
  source: "server" | "local";
  conflict?: boolean;
}

export interface AgentMemoryFiles {
  items: AgentMemoryFile[];
  count: number;
  total_size: number;
}

export interface AgentMemoryFileDetail extends AgentMemoryFile {
  content: string;
  source: "server";
}

export function fetchAgentMemoryFiles(agentId: AgentId) {
  return apiGet<AgentMemoryFiles>(`/my/agents/${agentId}/memory/files`);
}

export function fetchAgentMemoryFile(agentId: AgentId, path: string) {
  return apiGet<AgentMemoryFileDetail>(`/my/agents/${agentId}/memory/file`, { path });
}

export interface SessionSearchContext {
  message_id: number;
  role: "user" | "agent";
  created_at: string;
  snippet: string;
  recalled: boolean;
  redacted?: boolean;
}

export interface SessionSearchHit {
  message_id: number;
  role: "user" | "agent";
  created_at: string;
  snippet: string;
  line: string;
  conversation_id: string | null;
  room_id: number | null;
  recalled: boolean;
  redacted?: boolean;
  context_count: number;
  context?: SessionSearchContext[];
}

export interface SessionSearchResult {
  query: string;
  scope: "private" | "room";
  line: string;
  room_id: number | null;
  count: number;
  limit: number;
  offset: number;
  has_more: boolean;
  items: SessionSearchHit[];
  note: string;
}

/** 在「自己本来可见」的对话里按原话检索（片段，不返回全文）。 */
export function fetchAgentSessionSearch(
  agentId: AgentId,
  params: {
    q: string;
    scope?: "private" | "room";
    room_id?: number | null;
    role?: "user" | "agent" | null;
    limit?: number;
    offset?: number;
    context?: number;
  }
) {
  return apiGet<SessionSearchResult>(`/my/agents/${agentId}/session/search`, {
    q: params.q,
    scope: params.scope ?? "private",
    room_id: params.room_id ?? undefined,
    role: params.role ?? undefined,
    limit: params.limit ?? 20,
    offset: params.offset ?? 0,
    context: params.context ?? 1,
  });
}

/** 群房间原话检索：owner 只能查自己的房间（服务端 404 不泄露存在性）。 */
export function searchRoomMessages(
  roomId: number,
  params: { q: string; role?: "user" | "agent" | null; limit?: number; offset?: number; context?: number }
) {
  return apiGet<SessionSearchResult>(`/rooms/${roomId}/session/search`, {
    q: params.q,
    role: params.role ?? undefined,
    limit: params.limit ?? 20,
    offset: params.offset ?? 0,
    context: params.context ?? 1,
  });
}

export interface AgentSessionDigestState {
  agent_id: string;
  line: string;
  room_id: number | null;
  visibility: "private" | "room";
  state: string;
  last_seq: number;
  pending_to_seq: number | null;
  attempts: number;
  next_attempt_at: string | null;
  last_error: string | null;
  last_digest_path: string | null;
  last_digest_at: string | null;
  skipped_count: number;
  failure_count: number;
  superseded_count: number;
}

export interface AgentSessionDigestItem {
  path: string;
  line: string;
  room_id: number | null;
  visibility: "private" | "room";
  start_seq: number;
  end_seq: number;
  status: "active" | "superseded" | "outdated";
  generator: string;
  created_at: string;
}

export interface AgentSessionDigests {
  lines: AgentSessionDigestState[];
  items: AgentSessionDigestItem[];
  count: number;
}

export function fetchAgentSessionDigests(agentId: AgentId, line?: string | null) {
  return apiGet<AgentSessionDigests>(`/my/agents/${agentId}/memory/digests`, {
    line: line ?? undefined,
    limit: 20,
  });
}

/** 一份会话摘要的正文 + 来源区间（`digest` 为空表示这不是摘要文件）。 */
export function fetchAgentSessionDigest(agentId: AgentId, path: string) {
  return apiGet<
    AgentMemoryFileDetail & {
      digest: (Omit<AgentSessionDigestItem, "path"> & { path: string }) | null;
    }
  >(`/my/agents/${agentId}/memory/digest`, { path });
}

/** 记忆图谱（只读聚合）：节点 + 互引边 + 标签墙，`status` 由服务端过滤。 */
export function fetchAgentMemoryGraph(agentId: AgentId, status?: MemoryStatus) {
  return apiGet<AgentMemoryGraph>(`/my/agents/${agentId}/memory/graph`, { status });
}

/**
 * owner 兜底收尾议程：`result_claim` 现写一句结论（后端顺手落一条 note 并回填），
 * `result_note_id` 挂已有 note，都不给就直接置 done。重复调用幂等（`changed=false`）。
 */
export function closeMyAgentAgenda(
  agentId: AgentId,
  agendaId: number,
  input: { result_note_id?: number | null; result_claim?: string | null } = {}
) {
  return apiPost<{
    agenda_id: number;
    status: string;
    result_note_id: number | null;
    changed: boolean;
  }>(`/my/agents/${agentId}/agenda/${agendaId}/done`, {
    result_note_id: input.result_note_id ?? null,
    result_claim: input.result_claim ?? null,
  });
}

/** 启停用：`paused` = 不再被唤醒（唤醒事件留在队列，恢复后补送），不动持仓与凭据。 */
export function setMyAgentStatus(agentId: AgentId, status: "active" | "paused") {
  return apiPost<MyAgent>(`/my/agents/${agentId}/status`, { status });
}

export function createMyAgent(input: {
  name: string;
  role: string;
  playbook_id?: number | null;
  max_position_pct?: number;
  max_gross_pct?: number;
  max_daily_loss_pct?: number;
  max_trades_per_day?: number;
}) {
  return apiPost<MyAgent>("/my/agents", input);
}

// -- 接入配置（切片 Q） -------------------------------------------------------

export interface ConnectAgent {
  agent_id: AgentId;
  name: string;
  role: string;
  status: string;
  memory_namespace: string;
}

/** 接入客户端：listener = 本机常驻进程；mcp = 直接连 MCP 的编辑器/客户端。 */
export interface ClientInfo {
  slug: string;
  label: string;
  kind: "listener" | "mcp";
  engine: string | null;
  config_path: string;
  note: string;
  listener_supported: boolean;
  /** 该客户端的 MCP 配置；apikey 默认占位，签 key 后后端返回已填好的版本。 */
  mcp_config: Record<string, unknown>;
}

export interface ConnectInfo {
  base_url: string;
  agent: ConnectAgent;
  urls: {
    install_md: string;
    skill_md: string;
    /** 可解压安装的 Agent Skill 包（`~/.claude/skills/`）。 */
    skill_zip: string;
    stream: string;
    /** 按客户端拆的接入文档（claude-code / codex / qwen / dsh / opencode）。 */
    per_client?: Record<string, string>;
  };
  mcp_config: Record<string, unknown>;
  /** 每个客户端的 MCP 配置（字段名各不相同：Codex TOML / OpenCode mcp 段）。 */
  mcp_configs?: Record<string, Record<string, unknown>>;
  /** 客户端清单（含 Cursor / Cline / 通用 MCP JSON）。 */
  clients?: ClientInfo[];
  onboarding_prompt: string;
}

/** `GET /listener/status`：listener 心跳自报的版本与能力。 */
export interface ListenerStatus {
  agent_id: AgentId;
  agent_name: string;
  online: boolean;
  last_seen_at: string | null;
  online_ttl_seconds: number;
  listener_version: string | null;
  latest_version: string;
  outdated: boolean;
  capabilities: string[];
  missing_capabilities: string[];
  server_capabilities: string[];
  server: string;
}

export interface PairingCodeResult {
  code: string;
  agent_id: AgentId;
  expires_at: string;
  exchange_url: string;
  onboarding_prompt: string;
  mcp_config: Record<string, unknown>;
  note: string;
  client?: string;
  client_label?: string;
  listener_supported?: boolean;
  config_path?: string;
}

export interface IssuedKey {
  apikey: string;
  key_id: number;
  agent_id: AgentId;
  expires_at: string | null;
  note: string;
  /** 签 key 时选的客户端：后端已把 apikey 填进这份 MCP 配置。 */
  client?: string;
  client_label?: string;
  config_path?: string;
  mcp_config?: Record<string, unknown>;
}

export interface ApiKeyItem {
  key_id: number;
  name: string;
  status: string;
  created_at: string | null;
  expires_at: string | null;
  last_used_at: string | null;
}

export interface UpdateMyAgentInput {
  name?: string;
  role?: string;
  /** null = 清空主打法绑定；省略 = 不改。 */
  playbook_id?: number | null;
  /** 附加打法整组替换；null / [] = 清空，省略 = 不改。主不能同时出现在这里。 */
  additional_playbook_ids?: number[] | null;
  max_position_pct?: number;
  max_gross_pct?: number;
  max_daily_loss_pct?: number;
  max_trades_per_day?: number;
  /** 自动执行总开关；省略 = 不改 */
  autoexec_enabled?: boolean;
}

/** 局部改：只传要改的字段，mandate 未传项沿用原值。 */
export function updateMyAgent(agentId: AgentId, input: UpdateMyAgentInput) {
  return apiPatch<MyAgent>(`/my/agents/${agentId}`, input);
}

/** 解绑引擎：吊销全部凭据 + 清 engine；记忆 / 笔记 / 计划 / 交割单保留。 */
export function unbindMyAgent(agentId: AgentId) {
  return apiPost<MyAgent & { revoked_keys: number }>(
    `/my/agents/${agentId}/unbind`
  );
}

/** 删除：没有历史走后端硬删（名字可再用），有历史走软删（历史仍可查）。 */
export function deleteMyAgent(agentId: AgentId) {
  return apiDelete<MyAgent & { mode: "hard" | "soft" }>(`/my/agents/${agentId}`);
}

export function fetchConnect(agentId: AgentId) {
  return apiGet<ConnectInfo>(`/my/agents/${agentId}/connect`);
}

/** listener 在线/版本/能力。身份走登录态 + `X-Arena-Agent`（前端没有明文 apikey）。 */
export function fetchListenerStatus(agentId: AgentId) {
  return apiGet<ListenerStatus>("/listener/status", undefined, { agentId });
}

export function issuePairingCode(
  agentId: AgentId,
  ttlHours = 24,
  options?: { engine?: AgentEngine; client?: string }
) {
  return apiPost<PairingCodeResult>(`/my/agents/${agentId}/pairing-code`, {
    ttl_hours: ttlHours,
    ...(options?.engine ? { engine: options.engine } : {}),
    ...(options?.client ? { client: options.client } : {}),
  });
}

export function issueMyKey(
  agentId: AgentId,
  options?: { name?: string; client?: string }
) {
  return apiPost<IssuedKey>(`/my/agents/${agentId}/apikeys`, {
    name: options?.name ?? "default",
    ...(options?.client ? { client: options.client } : {}),
  });
}

export function fetchMyKeys(agentId: AgentId) {
  return apiGet<{ items: ApiKeyItem[]; count: number }>(
    `/my/agents/${agentId}/apikeys`
  );
}

export function revokeMyKey(keyId: number) {
  return apiPost<{ key_id: number; status: string }>(
    `/my/apikeys/${keyId}/revoke`
  );
}
