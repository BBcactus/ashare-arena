import type { AccountId, AgentId, PrincipalId, UserId } from "@/lib/identity-ids";
/** 管理后台 REST 客户端：Cookie 会话 + CSRF 头，与面向 agent 的 `lib/api.ts` 分开。 */
import { API_PREFIX } from "@/lib/api";
import {
  contextSessionSearch,
  type ContextSessionListParams,
} from "@/lib/context-audit";
import { promptListSearch, type AdminPromptListParams } from "@/lib/prompt-audit";
import type { AccountRules } from "@/lib/account-types";
import type { CommitmentListFact } from "@/lib/commitment-api";
import type { TradeRulesPayload } from "@/lib/trade-rule-format";
import type { DisciplinesPayload } from "@/lib/disciplines";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
  ContestStatus,
} from "@/lib/competition-types";
import type { AgentMemoryGraph, MemoryStatus } from "@/lib/memory-graph";
import type {
  AgentOutputDetail,
  AgentOutputsFact,
  OutputKind,
} from "@/lib/agent-types";
import type { SessionPolicyResult } from "@/lib/agent-types";
import type { AgentTaskItem } from "@/lib/user-queries";
import type {
  OrderItem,
  PaginationMeta,
  PositionItem,
  TradeItem,
  TriggerItem,
} from "@/lib/types";
import type { AgentCapabilityUpgrade, AgentMemoryFileDetail, AgentSessionDigests } from "@/lib/user-auth";
import type {
  JournalDetailFact,
  JournalListFact,
  JournalStatsFact,
} from "@/lib/journal-types";
import type {
  TrialBudgetDetailFact,
  TrialBudgetListFact,
  TrialBudgetListParams,
} from "@/lib/trial-budget-types";
import type {
  AccountSwitchListFact,
  PauseFact,
  ReplayGateFact,
  RetireFact,
  RuleStatsFact,
  ShadowFact,
  SignalDetailFact,
  SignalListFact,
  StrategyHealthFact,
  StrategyRuleDetailFact,
  StrategyRuleListFact,
} from "@/lib/strategy-rule-types";

export class AdminApiError extends Error {
  status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = "AdminApiError";
    this.status = status;
  }
}

export interface AdminUser {
  id: string;
  username: string;
  display_name: string | null;
  role: string;
  status: string;
  must_change_password: boolean;
  last_login_at: string | null;
  created_at: string | null;
}

export interface AdminRoleInfo {
  name: string;
  description: string | null;
}

export interface AdminPrincipal {
  admin: AdminUser;
  role: AdminRoleInfo;
  permissions: string[];
  session_id: string;
}

export interface AdminLoginResult extends AdminPrincipal {
  expires_at: string;
}

export interface AdminSessionInfo {
  id: string;
  ip: string | null;
  user_agent: string | null;
  expires_at: string;
  idle_expires_at: string;
  revoked_at: string | null;
  created_at: string | null;
  current: boolean;
}

interface Envelope<T> {
  code: number;
  message: string;
  data: T;
}

const CSRF_HEADERS = {
  Accept: "application/json",
  "X-Admin-Request": "1",
} as const;

async function adminRequest<T>(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  body?: unknown
): Promise<T> {
  const response = await fetch(`${API_PREFIX}${path}`, {
    method,
    credentials: "include",
    headers: {
      ...CSRF_HEADERS,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  const payload = (await response.json().catch(() => null)) as
    | Envelope<T>
    | null;

  if (!response.ok) {
    throw new AdminApiError(
      payload?.message || `请求失败：HTTP ${response.status}`,
      response.status
    );
  }
  if (payload === null) {
    throw new AdminApiError("响应不是合法 JSON", response.status);
  }
  if (payload.code !== 0) {
    throw new AdminApiError(
      payload.message || `请求失败：code ${payload.code}`,
      response.status
    );
  }
  return payload.data;
}

export function loginAdmin(username: string, password: string) {
  return adminRequest<AdminLoginResult>("POST", "/admin/auth/login", {
    username,
    password,
  });
}

export function logoutAdmin() {
  return adminRequest<{ logged_out: boolean }>("POST", "/admin/auth/logout");
}

export function fetchAdminMe() {
  return adminRequest<AdminPrincipal>("GET", "/admin/me");
}

export function changeAdminPassword(oldPassword: string, newPassword: string) {
  return adminRequest<{ relogin_required: boolean }>(
    "POST",
    "/admin/auth/password",
    { old_password: oldPassword, new_password: newPassword }
  );
}

export function listAdminSessions() {
  return adminRequest<{ sessions: AdminSessionInfo[] }>(
    "GET",
    "/admin/auth/sessions"
  );
}

export function revokeAdminSession(sessionId: string) {
  return adminRequest<{ session_id: string; revoked: boolean }>(
    "DELETE",
    `/admin/auth/sessions/${sessionId}`
  );
}

export interface HealthInfo {
  ok: boolean;
  app: string;
  env: string;
  time: string;
}

export function fetchHealth(): Promise<HealthInfo> {
  return adminRequest<HealthInfo>("GET", "/admin/health");
}

export const adminMeQueryOptions = {
  queryKey: ["admin", "me"] as const,
  queryFn: fetchAdminMe,
  retry: false,
  staleTime: 30_000,
};

/* ---------------- 账户管理（/admin/accounts） ---------------- */

export interface AdminAccount {
  account_id: AccountId;
  name: string;
  principal_id: PrincipalId;
  source: string;
  currency: string;
  initial_capital: number;
  cash: number;
  available_cash: number;
  archived: boolean;
  archived_at: string | null;
  bound_agent_ids: AgentId[];
  contest_id: number | null;
  owner_agent_id: AgentId | null;
  /** 账户硬约束（板块 / 仓位 / 打法 / 禁买），后端列表已返回。 */
  rules: AccountRules;
}

export interface AdminPrincipalOption {
  principal_id: PrincipalId;
  kind: string;
  display_name: string;
}

export function listAdminAccounts(includeArchived = true) {
  return adminRequest<{ items: AdminAccount[]; count: number }>(
    "GET",
    `/admin/accounts?include_archived=${includeArchived}`
  );
}

export function listAdminPrincipals() {
  return adminRequest<{ items: AdminPrincipalOption[] }>(
    "GET",
    "/admin/principals"
  );
}

export function createAdminAccount(input: {
  principal_id: PrincipalId;
  name?: string;
  initial_capital?: number;
}) {
  return adminRequest<AdminAccount>("POST", "/admin/accounts", input);
}

export function renameAdminAccount(accountId: AccountId, name: string) {
  return adminRequest<AdminAccount>("PATCH", `/admin/accounts/${accountId}`, {
    name,
  });
}

/** 账户硬约束的补丁：只传要改的字段，`[]` 是显式清空。 */
export interface AdminAccountRulesInput {
  max_position_pct?: number;
  max_gross_pct?: number;
  max_daily_loss_pct?: number;
  max_trades_per_day?: number;
  allowed_boards?: string[];
  allowed_playbooks?: string[];
  forbidden?: string[];
}

export function updateAdminAccountRules(
  accountId: AccountId,
  input: AdminAccountRulesInput
) {
  return adminRequest<AdminAccount>(
    "PATCH",
    `/admin/accounts/${accountId}/rules`,
    input
  );
}

/** agent 自设交易规则（后台只读）：后台解释「为什么被 agent 自己的纪律拒了」。 */
export function listAdminAgentRules(agentId: AgentId) {
  return adminRequest<TradeRulesPayload>("GET", `/admin/agents/${agentId}/rules`);
}

/** 纪律与习惯诊断（后台只读）：作用域、出处、引用规则与最近复核结果。 */
export function listAdminAgentDisciplines(agentId: AgentId) {
  return adminRequest<DisciplinesPayload>(
    "GET",
    `/admin/agents/${agentId}/disciplines`,
  );
}

export function archiveAdminAccount(accountId: AccountId) {
  return adminRequest<AdminAccount>(
    "POST",
    `/admin/accounts/${accountId}/archive`
  );
}

export function unarchiveAdminAccount(accountId: AccountId) {
  return adminRequest<AdminAccount>(
    "POST",
    `/admin/accounts/${accountId}/unarchive`
  );
}

export interface AdminAgentOption {
  agent_id: AgentId;
  name: string;
  status: string;
  principal_id: PrincipalId;
}

export function listAdminAgents() {
  return adminRequest<{ items: AdminAgentOption[] }>("GET", "/admin/agents");
}

export function bindAdminAccount(accountId: AccountId, agentId: AgentId) {
  return adminRequest<{
    account_id: AccountId;
    agent_id: AgentId;
    is_default: boolean;
    created: boolean;
  }>("POST", `/admin/accounts/${accountId}/bind`, { agent_id: agentId });
}

export function unbindAdminAccount(accountId: AccountId, agentId: AgentId) {
  return adminRequest<{ account_id: AccountId; agent_id: AgentId; unbound: boolean }>(
    "DELETE",
    `/admin/accounts/${accountId}/bind?agent_id=${agentId}`
  );
}

export function deleteAdminAccount(accountId: AccountId) {
  return adminRequest<{ account_id: AccountId; deleted: boolean }>(
    "DELETE",
    `/admin/accounts/${accountId}`
  );
}

/* ---------------- 账户交易明细（只读，/admin/accounts/{id}/*） ---------------- */

/** 读接口的统一四段外壳；`fact.items` 是列表，其余是账户回显。 */
export interface AdminTradeFact<T> {
  fact: {
    items: T[];
    count: number;
    account_id: AccountId;
    account_name: string;
    source?: string;
    contest_id?: number | null;
  };
  gap: string | null;
  evidence: string | null;
  as_of: string | null;
}

export interface AdminLedgerEntry {
  id: number;
  trade_date: string;
  type: string;
  delta_cash: string;
  delta_qty: number;
  balance_after: string;
  ref_id: number | null;
  note: string;
}

export function listAdminAccountPositions(accountId: AccountId) {
  return adminRequest<AdminTradeFact<PositionItem>>(
    "GET",
    `/admin/accounts/${accountId}/positions`
  );
}

export function listAdminAccountOrders(
  accountId: AccountId,
  options: { status?: string[]; limit?: number } = {}
) {
  const params = new URLSearchParams();
  for (const status of options.status ?? []) params.append("status", status);
  params.set("limit", String(options.limit ?? 100));
  return adminRequest<AdminTradeFact<OrderItem>>(
    "GET",
    `/admin/accounts/${accountId}/orders?${params.toString()}`
  );
}

/** 任一账户的条件单/保护单（只读；撤销走 agent 通道，后台不做代撤）。 */
export function listAdminAccountTriggers(
  accountId: AccountId,
  options: { status?: string[]; limit?: number } = {}
) {
  const params = new URLSearchParams();
  for (const status of options.status ?? []) params.append("status", status);
  params.set("limit", String(options.limit ?? 100));
  return adminRequest<AdminTradeFact<TriggerItem>>(
    "GET",
    `/admin/accounts/${accountId}/triggers?${params.toString()}`
  );
}

export function listAdminAccountTrades(accountId: AccountId, limit = 100) {
  return adminRequest<AdminTradeFact<TradeItem>>(
    "GET",
    `/admin/accounts/${accountId}/trades?limit=${limit}`
  );
}

export function listAdminAccountLedger(accountId: AccountId, limit = 100) {
  return adminRequest<{
    entries: AdminLedgerEntry[];
    account_id: AccountId;
    account_name: string;
  }>("GET", `/admin/accounts/${accountId}/ledger?limit=${limit}`);
}

/* ---------------- 用户本金池（/admin/capital） ---------------- */

export interface AdminCapitalRow {
  principal_id: PrincipalId;
  display_name: string;
  total_capital: number;
  available_capital: number;
  allocated_capital: number;
  active_accounts: number;
}

export function listAdminCapital(q = "") {
  const query = q ? `?q=${encodeURIComponent(q)}` : "";
  return adminRequest<{ items: AdminCapitalRow[]; count: number }>(
    "GET",
    `/admin/capital${query}`
  );
}

export function grantAdminCapital(input: {
  principal_id: PrincipalId;
  amount: number;
  note: string;
}) {
  return adminRequest<{
    principal_id: PrincipalId;
    total_capital: number;
    available_capital: number;
    transfer_id: number;
  }>("POST", `/admin/capital/${input.principal_id}/grant`, {
    amount: input.amount,
    note: input.note,
  });
}

/* ---------------- 用户管理（/admin/users） ---------------- */

/** 平台用户（注册/登录者），与后台管理员 `AdminUser` 不是一回事。 */
export interface PlatformUser {
  id: UserId;
  principal_id: PrincipalId;
  username: string;
  display_name: string;
  status: string;
  last_login_at: string | null;
  created_at: string | null;
  agent_count: number;
  account_count: number;
  /** 有成交/持仓/资金流水/比赛报名时 deletable=false，只能停用 */
  trades: number;
  positions: number;
  ledger: number;
  entries: number;
  deletable: boolean;
}

export function listPlatformUsers() {
  return adminRequest<{ items: PlatformUser[]; count: number }>(
    "GET",
    "/admin/users"
  );
}

export function createPlatformUser(input: {
  username: string;
  password?: string;
  display_name?: string;
}) {
  return adminRequest<{ user: PlatformUser; temporary_password: string | null }>(
    "POST",
    "/admin/users",
    input
  );
}

/** 不传 password 时后端生成临时口令，明文只在这次响应里出现。
 * `revokeAgentCredentials` 默认 true：该用户名下所有 apikey 与未兑换配对码一并失效；
 * 传 false 只让用户登录会话失效，agent 凭据继续可用。 */
export function resetPlatformUserPassword(
  userId: UserId,
  password?: string,
  revokeAgentCredentials = true
) {
  return adminRequest<{
    user: PlatformUser;
    password: string;
    generated: boolean;
    agent_credentials_revoked: boolean;
  }>("POST", `/admin/users/${userId}/password`, {
    password: password || null,
    revoke_agent_credentials: revokeAgentCredentials,
  });
}

export function updatePlatformUser(
  userId: UserId,
  input: { display_name?: string; status?: string }
) {
  return adminRequest<PlatformUser>("PATCH", `/admin/users/${userId}`, input);
}

/** 解除用户因连续登录失败触发的临时锁定（清账号维度登录节流，来源 IP 维度自然到期）。 */
export function unlockPlatformUser(userId: UserId) {
  return adminRequest<PlatformUser>("POST", `/admin/users/${userId}/unlock`);
}

/** 真删：连同名下 agent / 空账户 / 会话一起清掉，confirm 必须回传用户名。 */
export function deletePlatformUser(userId: UserId, confirm: string) {
  return adminRequest<{ id: UserId; username: string; deleted: boolean }>(
    "DELETE",
    `/admin/users/${userId}?confirm=${encodeURIComponent(confirm)}`
  );
}

/* ---------------- 比赛管理（/admin/contests） ---------------- */

export interface AdminContestInput {
  name: string;
  prompt_text?: string;
  params?: import("@/lib/competition-types").ContestParams;
  start_date: string;
  end_date?: string;
  duration: ContestDuration;
  entry_fee?: number;
  eligibility?: ContestEligibility;
  initial_capital?: number;
  prize_split?: number[];
}

export interface AdminContestEntry {
  id: number;
  agent_id: AgentId;
  account_id: AccountId | null;
  status: string;
  joined_at: string | null;
  eliminated_at: string | null;
  reason: string;
}

export function listAdminContests(status?: ContestStatus) {
  return adminRequest<{ items: Contest[]; count: number }>(
    "GET",
    `/admin/contests?limit=100${status ? `&status=${status}` : ""}`
  );
}

export interface AdminContestAccountRuleOptions {
  boards: { value: string; label: string }[];
  defaults: {
    mandate?: {
      max_position_pct?: number;
      max_gross_pct?: number;
      max_daily_loss_pct?: number;
      max_trades_per_day?: number;
    };
    allowed_boards?: string[];
    forbidden?: string[];
  };
  forbidden_presets: string[];
}

export function getAdminContestAccountRuleOptions() {
  return adminRequest<AdminContestAccountRuleOptions>(
    "GET",
    "/admin/contests/account-rule-options",
  );
}

export function createAdminContest(input: AdminContestInput) {
  return adminRequest<Contest>("POST", "/admin/contests", input);
}

export function updateAdminContest(
  contestId: number,
  input: Partial<AdminContestInput>
) {
  return adminRequest<Contest>("PATCH", `/admin/contests/${contestId}`, input);
}

export function listAdminContestEntries(contestId: number) {
  return adminRequest<{ contest_id: number; items: AdminContestEntry[]; count: number }>(
    "GET",
    `/admin/contests/${contestId}/entries`
  );
}

export function cancelAdminContest(contestId: number, reason: string) {
  return adminRequest<Contest & { refunded: number }>(
    "POST",
    `/admin/contests/${contestId}/cancel`,
    { reason }
  );
}

export function settleAdminContest(contestId: number) {
  return adminRequest<{
    contest_id: number;
    status: string;
    paid: unknown[];
    eliminated: unknown[];
    gaps: string[];
    settled_at: string;
    already_settled?: boolean;
  }>("POST", `/admin/contests/${contestId}/settle`);
}

export function approveAdminEntry(contestId: number, entryId: number) {
  return adminRequest<AdminContestEntry>(
    "POST",
    `/admin/contests/${contestId}/entries/${entryId}/approve`
  );
}

export function rejectAdminEntry(contestId: number, entryId: number, reason: string) {
  return adminRequest<AdminContestEntry>(
    "POST",
    `/admin/contests/${contestId}/entries/${entryId}/reject`,
    { reason }
  );
}

export function transitionAdminContest(
  contestId: number,
  status: ContestStatus,
  reason = ""
) {
  return adminRequest<Contest & { previous_status: string }>(
    "POST",
    `/admin/contests/${contestId}/transition`,
    { status, reason }
  );
}

// ---------------------------------------------------------------- Agent 管理（只读）

export interface AdminAgentAccount {
  account_id: AccountId;
  name: string;
  is_default: boolean;
  cash: number;
  market_value: number;
  equity: number;
  /** 权益 − 日初权益；日初未落库时为 null（不当 0）。 */
  day_pnl: number | null;
  day_start_date: string | null;
  /** 有持仓但 last_price<=0 的只数，>0 时权益不全。 */
  unpriced: number;
}

export interface AdminAgentContestRef {
  contest_id: number;
  name: string;
  status: string;
}

/** listener 心跳上报的本机 `tools/` 自建工具（只读清单，不含内容、不执行）。 */
export interface AdminLocalToolInfo {
  name: string;
  size: number;
  updated_at: string | null;
}

export interface AdminAgentRow {
  id: AgentId;
  agent_id: AgentId;
  principal_id: PrincipalId;
  name: string;
  role: string;
  /** 绑定的打法 id（`strategy.playbook.id`）；null 表示没绑。 */
  playbook_id: number | null;
  /** 生命周期：active / paused / disabled。 */
  status: string;
  /** 软删水位：非 null 表示已删除（行还在，供历史追溯），与 disabled 不是一回事。 */
  deleted_at: string | null;
  /** 存活推导：online / idle / offline。 */
  liveness: string;
  /** 最近一次 listener 心跳；为空时该 agent 没有 listener 通道记录。 */
  listener_last_seen_at?: string | null;
  /** item 621：listener 自报的本机只读状态（未上报 → 空/ null）。 */
  memory_conflicts?: string[];
  local_tools?: AdminLocalToolInfo[];
  local_state_reported_at?: string | null;
  /** 近 1 小时检测到多个 listener 同时认领该 agent（只提示，不做互斥）。 */
  listener_conflict_at?: string | null;
  listener_conflict_peers?: string[];
  auto_level: string;
  autoexec_enabled: boolean;
  engine: string | null;
  engine_bound_at: string | null;
  owner_user_id: UserId | null;
  owner_username: string | null;
  account: AdminAgentAccount | null;
  contest: AdminAgentContestRef | null;
  last_wake_at: string | null;
  pending_events: number;
  dead_events: number;
  created_at: string | null;
}

export interface AdminAgentPermissionMode {
  supported: boolean;
  provider: string;
  options: { value: string; label: string; description: string; risk: string }[];
  default_mode?: string | null;
  status?: "supported" | "partial" | "unsupported" | "default" | "configured";
  reason: string;
  value: string | null;
  configured: boolean;
  source?: "agent" | "default" | "unsupported";
  enforced_by: string;
  enforcement?: string;
}

export interface AdminAgentDetail extends AdminAgentRow {
  permission_mode?: AdminAgentPermissionMode;
  memory_namespace: string;
  mandate: AdminAgentMandate;
  wake_policy: {
    on: string[];
    where: Record<string, unknown>;
    priority: number | null;
    budget: Record<string, unknown>;
  };
  memory: {
    notes: number;
    open_agenda: number;
    open_plans: number;
    thesis: string;
    last_review: string | null;
  };
}

export interface AdminAgentRun {
  /**
   * 资讯批逐项回执聚合：acted/noop/blocked/partial 与 expired；
   * 未确认成员在唤醒仍在重试时是 pending，唤醒终态后是 unconfirmed。
   */
  batch_outcomes?: Record<string, number> | null;
  id: number;
  session_id: string;
  /** 由 wake:<id> 关联到的原始事件类型；手动/历史孤儿轮次可能为空。 */
  event_type?: string | null;
  state: string;
  outcome: string | null;
  failure_reason?: string | null;
  last_heartbeat_at?: string | null;
  token_live?: number;
  origin: string;
  access: string;
  /** 计入预算的 token（实测值；未计量轮次是估算值）。 */
  token_used: number;
  /** 本轮用量是否真的测到了（false = CLI 没报，token_* 明细全 0）。 */
  token_measured: boolean;
  token_input: number;
  token_output: number;
  token_cache_read: number;
  token_cache_write: number;
  token_billed: number;
  /** 口径来源标记：claude-result / codex-turn / cutoff:* / unmeasured。 */
  usage_source: string;
  /** ACP 实报的上下文窗口快照；null = 未提供（显示「未提供」，绝不补 0）。 */
  context_used?: number | null;
  context_size?: number | null;
  context_source?: string | null;
  context_updated_at?: string | null;
  /** 群聊唤醒所属房间；私聊与平台事件为 null。 */
  room_id: number | null;
  /** 静默期未读普通事件补看账：附带的事件 id 与结算时刻（成功收尾才标记已读）。 */
  quiet_backlog?: {
    event_ids?: number[];
    claimed_at?: string;
    settled_at?: string;
    marked_count?: number;
  } | null;
  started_at: string | null;
  ended_at: string | null;
}

/** 一个 agent 当日用量：实测与未计量估算分开给，避免「已用 0」的两种含义混淆。 */
export interface AdminAgentTokenBreakdown {
  token_input?: number;
  token_output?: number;
  token_cache_read?: number;
  token_cache_write?: number;
}

export interface AdminAgentCostToday extends AdminAgentTokenBreakdown {
  runs: number;
  measured_runs: number;
  measured_tokens: number;
  unmeasured_runs: number;
  unmeasured_tokens: number;
  total_tokens: number;
  /** 全部轮次都实测到了才是 true。 */
  measured: boolean;
  skipped_wakes: number;
}

export interface AdminAgentCostDay extends AdminAgentTokenBreakdown {
  date: string;
  runs: number;
  measured_runs: number;
  total_tokens: number;
}

export interface AdminAgentCost {
  agent_id: AgentId;
  agent_name: string;
  day: string;
  today: AdminAgentCostToday;
  limits: {
    max_run_tokens: number;
    max_agent_tokens_per_day: number;
    max_room_tokens_per_day: number;
    unmeasured_run_tokens: number;
    /** policy = 该 agent 的 wake_policy 覆盖过；default = 全局默认。 */
    agent_day_source: "policy" | "default";
  };
  remaining: { agent_day: number; run: number };
  days: AdminAgentCostDay[];
}

export interface AdminCostOverviewRow extends AdminAgentCostToday {
  agent_id: AgentId;
  agent_name: string;
  status: string;
  limit: number;
  remaining: number;
}

export interface AdminCostOverview {
  day: string;
  items: AdminCostOverviewRow[];
  count: number;
  pagination: PaginationMeta;
}

export interface AdminAgentMemory {
  desk: {
    thesis: string;
    watchlist: unknown[];
    open_questions: unknown[];
    constraints: Record<string, unknown>;
    last_review: string | null;
    updated_at: string | null;
  };
  agenda: {
    id: number;
    kind: string;
    question: string;
    due_at: string | null;
    priority: number;
    status: string;
  }[];
  notes: {
    id: number;
    subject: string;
    claim: string;
    evidence: string;
    confidence: number;
    as_of: string | null;
    created_at: string | null;
  }[];
  plans: {
    plan_id: string;
    thesis: string;
    evidence: string;
    triggers: Record<string, unknown>;
    sizing: Record<string, unknown>;
    stop: Record<string, unknown>;
    invalidations: unknown[];
    expiry: string | null;
    status: string;
    created_at: string | null;
  }[];
}

export interface AdminAuditRow {
  id: number;
  actor_type: string;
  actor_id: string;
  action: string;
  /** 动作中文名（后端 `AUDIT_ACTION_LABELS` 给）；未登记的 action 回落原始 code。 */
  action_label?: string;
  subject_type: string | null;
  subject_id: string | null;
  result: string;
  trace_id: string | null;
  detail: Record<string, unknown>;
  created_at: string | null;
  /** HTTP 请求来源；定时任务/事件重放/历史行为为 null。 */
  client_ip: string | null;
  user_agent: string | null;
}

export function listAdminAgentPage(params: {
  q?: string;
  status?: string;
  page?: number;
  page_size?: number;
}) {
  const search = new URLSearchParams();
  if (params.q) search.set("q", params.q);
  if (params.status) search.set("status", params.status);
  search.set("page", String(params.page ?? 1));
  search.set("page_size", String(params.page_size ?? 20));
  return adminRequest<{ items: AdminAgentRow[]; count: number; pagination: PaginationMeta }>(
    "GET",
    `/admin/agents?${search.toString()}`
  );
}

export function getAdminAgent(agentId: AgentId) {
  return adminRequest<AdminAgentDetail>("GET", `/admin/agents/${agentId}`);
}

/** 承诺与履约证据：和用户端同一份 domain verdict，后台只读。 */
export function listAdminAgentCommitments(agentId: AgentId, limit = 50) {
  return adminRequest<CommitmentListFact>(
    "GET",
    `/admin/agents/${agentId}/commitments?limit=${limit}`
  );
}

export function listAdminAgentRuns(agentId: AgentId, page = 1, pageSize = 20) {
  return adminRequest<{
    items: AdminAgentRun[];
    count: number;
    pagination: PaginationMeta;
  }>("GET", `/admin/agents/${agentId}/runs?page=${page}&page_size=${pageSize}`);
}

export function getAdminAgentCapabilityUpgrades(agentId: AgentId) {
  return adminRequest<{
    agent_id: AgentId;
    items: AgentCapabilityUpgrade[];
    count: number;
  }>("GET", `/admin/agents/${agentId}/capability-upgrades`);
}

export function getAdminAgentCost(agentId: AgentId, days = 7) {
  return adminRequest<AdminAgentCost>(
    "GET",
    `/admin/agents/${agentId}/cost?days=${days}`
  );
}

export function listAdminCostOverview(page = 1, pageSize = 50) {
  return adminRequest<AdminCostOverview>(
    "GET",
    `/admin/cost?page=${page}&page_size=${pageSize}`
  );
}

export function getAdminAgentMemory(agentId: AgentId) {
  return adminRequest<AdminAgentMemory>("GET", `/admin/agents/${agentId}/memory`);
}

/**
 * 记忆图谱（只读聚合）：`memory/**\/*.md` 的 frontmatter 与正文 `[[link]]` 由服务端
 * 解析成节点 + 互引边 + 标签聚合，前端不再重复解析 markdown。
 */
export function getAdminAgentMemoryGraph(agentId: AgentId, status?: MemoryStatus) {
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  return adminRequest<AgentMemoryGraph>(
    "GET",
    `/admin/agents/${agentId}/memory/graph${query}`,
  );
}

/** 单个记忆主题的正文：详情 tab 的渲染源，正文可能很大，不随图谱一次返回。 */
export function getAdminAgentMemoryFile(agentId: AgentId, path: string) {
  return adminRequest<AgentMemoryFileDetail>(
    "GET",
    `/admin/agents/${agentId}/memory/file?path=${encodeURIComponent(path)}`,
  );
}

/** 会话摘要任务健康：只回水位/状态/计数，**不含摘要正文与私聊消息**。 */
export function getAdminAgentSessionDigests(agentId: AgentId, line?: string | null) {
  const query = line ? `?line=${encodeURIComponent(line)}` : "";
  return adminRequest<AgentSessionDigests>(
    "GET",
    `/admin/agents/${agentId}/memory/digests${query}`,
  );
}

/** 手动重试一条会话线：清退避与租约，下一轮 worker 捡起来，不直接生成。 */
export function retryAdminAgentSessionDigest(agentId: AgentId, line: string) {
  return adminRequest<{ line: string; retried: boolean }>(
    "POST",
    `/admin/agents/${agentId}/memory/digests/retry`,
    { line },
  );
}

export function listAdminAgentAudit(agentId: AgentId, page = 1, pageSize = 20) {
  return adminRequest<{
    items: AdminAuditRow[];
    count: number;
    pagination: PaginationMeta;
  }>("GET", `/admin/agents/${agentId}/audit?page=${page}&page_size=${pageSize}`);
}

/**
 * 自主活动（agent 自己写下的东西）——记忆 / 计划 / 复盘 / 联网检索 / 协作 / 配置申请。
 *
 * 时间线由后端合并**两个已有信号源**（`audit_log` 的 agent 写操作 + 节律事件），
 * 前端不做二次归类：分类口径、摘要文案、禁用开关全在
 * `backend/app/agent/application/autonomy.py`，改口径只改一处。
 */
export type AdminAutonomyCategory =
  | "memory"
  | "plan"
  | "rule"
  | "review"
  | "web"
  | "task"
  | "config";

export interface AdminAutonomyItem {
  /** `audit:<id>` / `event:<id>`——两个源的 id 会撞，必须带前缀。 */
  id: string;
  source: "audit" | "event";
  at: string | null;
  category: AdminAutonomyCategory | "";
  action: string;
  action_label: string;
  summary: string;
  result: string;
  trace_id: string;
  detail: Record<string, unknown>;
}

/** 一个禁用开关。`enabled` 是**当前真正生效**的值（角色能力 + 覆盖合并后的）。 */
export interface AdminAutonomySwitch {
  key: "web_access" | "strategy_write";
  label: string;
  scope: string;
  description: string;
  /** 这个开关管住哪些分类——记忆/计划/协作共用一个能力位，要能看出来。 */
  categories: AdminAutonomyCategory[];
  enabled: boolean;
}

export interface AdminAutonomyPage {
  agent_id: AgentId;
  items: AdminAutonomyItem[];
  category: string | null;
  /** **全量**分类计数（不是本页）；筛选器角标用它。 */
  counts: Record<AdminAutonomyCategory, number>;
  categories: AdminAutonomyCategoryRow[];
  switches: AdminAutonomySwitch[];
  /** 这条时间线覆盖不到的自主活动——「没有」和「没记」要能分清。 */
  gaps: string[];
  pagination: PaginationMeta;
}

export interface AdminAutonomyCategoryRow {
  value: AdminAutonomyCategory;
  label: string;
  /** 这一类的禁用口径（怎么关、关不掉哪一半）。 */
  note: string;
  /** 管住它的开关；`null` = 没有可禁用项。 */
  switch_key: AdminAutonomySwitch["key"] | null;
  count: number;
}

export function getAdminAgentAutonomy(
  agentId: AgentId,
  params: { category?: string | null; page?: number; pageSize?: number } = {}
) {
  const search = new URLSearchParams();
  if (params.category) search.set("category", params.category);
  search.set("page", String(params.page ?? 1));
  search.set("page_size", String(params.pageSize ?? 20));
  return adminRequest<AdminAutonomyPage>(
    "GET",
    `/admin/agents/${agentId}/autonomy?${search.toString()}`
  );
}

export interface AdminAutonomySwitchResult {
  agent_id: AgentId;
  key: AdminAutonomySwitch["key"];
  enabled: boolean;
  capabilities_override: string[] | null;
  changed?: boolean;
  allow_web?: boolean;
}

/** 禁用 / 恢复一类自主活动（复用 `agent.allow_web` 与 `strategy.write`）。 */
export function setAdminAgentAutonomySwitch(
  agentId: AgentId,
  key: AdminAutonomySwitch["key"],
  enabled: boolean
) {
  return adminRequest<AdminAutonomySwitchResult>(
    "PATCH",
    `/admin/agents/${agentId}/autonomy/switch`,
    { key, enabled }
  );
}

/** 管理端开关逐 agent 出网（与 owner 端同一条配置 `agent.allow_web`）。 */
export function setAdminAgentWebAccess(agentId: AgentId, allowWeb: boolean) {
  return adminRequest<{ agent_id: AgentId; allow_web: boolean }>(
    "PUT",
    `/admin/agents/${agentId}/web-access`,
    { allow_web: allowWeb }
  );
}

/**
 * agent 的「角色 + 打法」绑定，字段都可选，只改传了的：
 * `role` 不传=不动（角色不能置空）；`playbook_id` 不传=不动，传 `null`=清空。
 */
export interface AdminAgentBindingInput {
  role?: string;
  playbook_id?: number | null;
}

export interface AdminAgentBindingResult {
  agent_id: AgentId;
  role: string;
  playbook_id: number | null;
}

export function updateAdminAgent(agentId: AgentId, input: AdminAgentBindingInput) {
  return adminRequest<AdminAgentBindingResult>(
    "PATCH",
    `/admin/agents/${agentId}`,
    input
  );
}

/* ---------------- Agent 写操作（冻结 / mandate / apikey） ---------------- */

export type AdminAgentStatus = "active" | "paused" | "disabled";

export interface AdminAgentStatusResult {
  agent_id: AgentId;
  status: AdminAgentStatus;
  changed: boolean;
}

/** 暂停 / 恢复 / 停用。停用是不可逆终态，后端再改会 409 `agent.status_terminal`。 */
export function updateAdminAgentStatus(agentId: AgentId, status: AdminAgentStatus) {
  return adminRequest<AdminAgentStatusResult>(
    "PATCH",
    `/admin/agents/${agentId}/status`,
    { status }
  );
}

/** 风控硬约束，比例口径 0~1（0.2 = 20%）：表单里乘 100 显示，提交时除回去。 */
export interface AdminAgentMandate {
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
  /** 自动执行总开关（item 136）：false 时平台唤醒不代下单；owner 指令/撤单不受影响 */
  autoexec_enabled?: boolean;
}

/** 4 个字段都可选，只改传了的。 */
export type AdminAgentMandateInput = Partial<AdminAgentMandate>;

export function updateAdminAgentMandate(
  agentId: AgentId,
  input: AdminAgentMandateInput
) {
  return adminRequest<AdminAgentMandate>(
    "PATCH",
    `/admin/agents/${agentId}/mandate`,
    input
  );
}

/** 凭据只给脱敏字段：库里是 sha256，没有明文可看。 */
export interface AdminAgentApiKey {
  id: number;
  name: string;
  status: string;
  expires_at: string | null;
  last_used_at: string | null;
  created_at: string | null;
  revoked_at: string | null;
}

export function listAdminAgentApiKeys(agentId: AgentId) {
  return adminRequest<{ items: AdminAgentApiKey[]; count: number }>(
    "GET",
    `/admin/agents/${agentId}/apikeys`
  );
}

export function revokeAdminAgentApiKey(agentId: AgentId, keyId: number) {
  return adminRequest<{ key_id: number; status: string; changed: boolean }>(
    "POST",
    `/admin/agents/${agentId}/apikeys/${keyId}/revoke`
  );
}

/* ---------------- Agent 能力可见性（工具 / 订阅） ---------------- */

/**
 * 工具项（工具全放开 · S5）：只有名称与说明。
 *
 * 后端 `tool_item` 仍回 `capability` 空串（兼容旧前端），但「工具 → 能力 → 可见性」
 * 这层映射已下线，本类型不再接它——所有工具都可见，别在前端重建分栏。
 */
export interface AdminAgentTool {
  name: string;
  description: string;
}

export interface AdminAgentTools {
  agent_id: AgentId;
  role: string;
  trading_enabled: boolean;
  role_capabilities: string[];
  /** 当前生效的能力集（agent 覆盖优先，否则角色）。 */
  capabilities: string[];
  capabilities_source: "agent" | "role";
  capabilities_override: string[] | null;
  counts: { registered: number };
  /** 全部已注册工具（`tools/list` 会返回的全量）。 */
  tools: AdminAgentTool[];
  /** item 621：listener 心跳上报的本机自建工具清单（只读，来自本机 `tools/`）。 */
  local_tools?: AdminLocalToolInfo[];
  local_tools_reported_at?: string | null;
}

export function getAdminAgentTools(agentId: AgentId) {
  return adminRequest<AdminAgentTools>("GET", `/admin/agents/${agentId}/tools`);
}

/** 整份能力集替换；`null` = 删除覆盖、回到跟随角色。 */
export interface AdminAgentCapabilitiesResult {
  agent_id: AgentId;
  capabilities_override: string[] | null;
  changed: boolean;
}

export function updateAdminAgentCapabilities(
  agentId: AgentId,
  capabilitiesOverride: string[] | null
) {
  return adminRequest<AdminAgentCapabilitiesResult>(
    "PATCH",
    `/admin/agents/${agentId}/capabilities`,
    { capabilities_override: capabilitiesOverride }
  );
}

export interface AdminAgentSubscriptionItem {
  pattern: string;
  /** 这条订阅从哪来：角色预设 / 打法预设 / 手动加。 */
  source: "role" | "playbook" | "manual";
  /** 平台创建 agent 时默认就订阅的（DEFAULT_SUBSCRIPTIONS）。 */
  default: boolean;
}

export interface AdminAgentSubscriptions {
  agent_id: AgentId;
  role: string;
  playbook_id: number | null;
  on: string[];
  where: Record<string, unknown>;
  priority: number | null;
  budget: Record<string, unknown>;
  items: AdminAgentSubscriptionItem[];
  default_subscriptions: string[];
  role_preset: string[];
  playbook_preset: string[];
  suggested_subscriptions: string[];
}

export function getAdminAgentSubscriptions(agentId: AgentId) {
  return adminRequest<AdminAgentSubscriptions>(
    "GET",
    `/admin/agents/${agentId}/subscriptions`
  );
}

/* ---------------- 风控闸门（/admin/risk） ---------------- */

export type RiskBreakerKind = "daily_loss" | "anomaly_pause";

export interface AdminKillSwitch {
  enabled: boolean;
  by: string;
  reason: string;
  since: string | null;
}

export interface AdminRiskBreaker {
  id: number;
  kind: RiskBreakerKind;
  status: "active" | "cleared";
  active: boolean;
  day: string;
  account_id: AccountId;
  principal_id: PrincipalId | null;
  agent_id: AgentId | null;
  loss_pct: string;
  limit_pct: string;
  triggered_at: string | null;
  cleared_at: string | null;
  cleared_by: string | null;
  note: string;
}

export interface AdminRiskThresholds {
  order_notional: string;
  orders_per_hour: number;
  orders_per_day: number;
}

export interface AdminRiskStatus {
  as_of: string;
  today: string;
  kill_switch: AdminKillSwitch;
  breakers: AdminRiskBreaker[];
  anomaly_thresholds: AdminRiskThresholds;
}

export function getAdminRiskStatus(status: "active" | "cleared" | "all" = "all") {
  return adminRequest<AdminRiskStatus>("GET", `/admin/risk/status?status=${status}`);
}

export function setAdminKillSwitch(enabled: boolean, reason: string) {
  return adminRequest<AdminKillSwitch & { changed: boolean }>(
    "POST",
    "/admin/risk/kill-switch",
    { enabled, reason }
  );
}

export function clearAdminRiskBreaker(breakerId: number, note: string) {
  return adminRequest<AdminRiskBreaker>(
    "POST",
    `/admin/risk/breakers/${breakerId}/clear`,
    { note }
  );
}

/** 运维自检（不是风控）：数据库 / 事件流 / 采集链路 / 撮合 / 调度器。 */
export type AdminSelfCheckStatus = "ok" | "warn" | "fail";

export interface AdminRiskCheck {
  /** 稳定英文标识，前端按它排图标。 */
  name: string;
  label: string;
  status: AdminSelfCheckStatus;
  detail: string;
  metrics: Record<string, unknown>;
  latency_ms: number | null;
}

export interface AdminRiskChecksReport {
  /** 全部检查项的最高严重度：fail > warn > ok。 */
  status: AdminSelfCheckStatus;
  checked_at: string;
  checks: AdminRiskCheck[];
}

export function runAdminRiskChecks() {
  return adminRequest<AdminRiskChecksReport>("GET", "/admin/risk/checks");
}

/* ---------------- 审计日志（/admin/audit） ---------------- */

export interface AdminAuditQuery {
  /** action 精确匹配（如 place_order / admin.risk.kill_switch）。 */
  action?: string;
  actor_type?: string;
  actor_id?: string;
  subject_type?: string;
  subject_id?: string;
  trace_id?: string;
  result?: string;
  /** ISO 时间；后端按 UTC 比较，前端传 `toISOString()` 即可。 */
  since?: string;
  until?: string;
  page?: number;
  page_size?: number;
}

/** 审计检索页：扁平分页字段（不是 `pagination` 对象），见 admin-console.md §四。 */
export interface AdminAuditPage {
  total: number;
  items: AdminAuditRow[];
  page: number;
  page_size: number;
  total_pages: number;
}

export function listAdminAudit(query: AdminAuditQuery = {}) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue;
    search.set(key, String(value));
  }
  return adminRequest<AdminAuditPage>("GET", `/admin/audit?${search.toString()}`);
}

/** trace 视图里的事件行：只保留复盘要看的字段（无 dedupe_key 这类内部键）。 */
export interface AdminAuditTraceEvent {
  id: number;
  type: string;
  /** 事件类型中文名（后端 `EVENT_LABELS`）。 */
  type_label?: string;
  severity: number;
  subject_type: string | null;
  subject_id: string | null;
  origin: string | null;
  payload: Record<string, unknown>;
  as_of: string | null;
  created_at: string | null;
}

export interface AdminAuditTraceSummary {
  audit_count: number;
  event_count: number;
  /** 按首次出现顺序去重，读起来就是这条链路的动作编排。 */
  actions: string[];
  first_at: string | null;
  last_at: string | null;
  duration_ms: number;
  /** 审计超 500 / 事件超 200 时为 true（只保留最早的一段）。 */
  truncated: boolean;
}

export interface AdminAuditTrace {
  trace_id: string;
  audit: AdminAuditRow[];
  events: AdminAuditTraceEvent[];
  summary: AdminAuditTraceSummary;
}

/** 一条业务链路：审计 + 事件都按 id 升序（业务先后）。审计为空才 404。 */
export function getAdminAuditTrace(traceId: string) {
  return adminRequest<AdminAuditTrace>(
    "GET",
    `/admin/audit/trace/${encodeURIComponent(traceId)}`
  );
}

export type AdminAuditExportFormat = "csv" | "jsonl";

/**
 * 按当前检索条件导出（流式下载，不经 JSON envelope）。
 *
 * 走 `fetch` 而不是 `window.open`：400（超 5 万行 / 参数不合法）也要能把后端的
 * 人话错误显示出来，直接开新窗口只会得到一页 JSON。
 */
export async function downloadAdminAudit(
  query: AdminAuditQuery,
  format: AdminAuditExportFormat
): Promise<{ blob: Blob; filename: string }> {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (key === "page" || key === "page_size") continue;
    if (value === undefined || value === null || value === "") continue;
    search.set(key, String(value));
  }
  search.set("format", format);

  const response = await fetch(
    `${API_PREFIX}/admin/audit/export?${search.toString()}`,
    {
      method: "GET",
      credentials: "include",
      headers: CSRF_HEADERS,
    }
  );
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as
      | Envelope<unknown>
      | null;
    throw new AdminApiError(
      payload?.message || `导出失败：HTTP ${response.status}`,
      response.status
    );
  }
  const disposition = response.headers.get("content-disposition") ?? "";
  const filename = /filename="?([^";]+)"?/.exec(disposition)?.[1];
  return {
    blob: await response.blob(),
    filename: filename ?? `audit.${format}`,
  };
}

/* ---------------- 配置中心（/admin/config） ---------------- */

/** 值的类型标签：后端按它校验，避免「数值写成字符串」这类静默错配。 */
export type ConfigValueType =
  | "int"
  | "float"
  | "bool"
  | "str"
  | "list"
  | "dict"
  | "json";

export interface AdminConfigEntry {
  key: string;
  scope: string;
  value: unknown;
  value_type: string;
  description: string | null;
  group: string;
  /** 保留键（如 `risk.kill_switch`）为 false，只读。 */
  editable: boolean;
  readonly_reason: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface AdminConfigVersion {
  version: number;
  key: string;
  scope: string;
  old_value: unknown;
  new_value: unknown;
  value_type: string | null;
  description: string | null;
  reason: string | null;
  actor_id: string;
  actor_type: string;
  created_at: string | null;
  rollback_from: number | null;
}

/** ②③类写死配置的只读说明（后台不提供编辑入口）。 */
export interface AdminHardcodedClass {
  category: string;
  examples: string[];
  note: string;
}

export interface AdminConfigList {
  items: AdminConfigEntry[];
  groups: string[];
  hardcoded: AdminHardcodedClass[];
  as_of: string;
}

export function listAdminConfig(group?: string) {
  const query = group ? `?group=${encodeURIComponent(group)}` : "";
  return adminRequest<AdminConfigList>("GET", `/admin/config${query}`);
}

export interface AdminConfigUpdateInput {
  value: unknown;
  value_type: string;
  /** 编辑者看到的旧值（`null` = 当时不存在），后端做乐观锁，冲突回 409。 */
  old_value: unknown;
  scope?: string;
  description?: string;
  reason?: string;
}

export function updateAdminConfig(key: string, input: AdminConfigUpdateInput) {
  return adminRequest<AdminConfigEntry>(
    "PUT",
    `/admin/config/${encodeURIComponent(key)}`,
    input
  );
}

export function listAdminConfigHistory(
  key: string,
  scope = "global",
  limit = 50
) {
  const query = new URLSearchParams({ scope, limit: String(limit) });
  return adminRequest<{
    key: string;
    scope: string;
    items: AdminConfigVersion[];
  }>("GET", `/admin/config/${encodeURIComponent(key)}/history?${query}`);
}

export interface AdminConfigRollbackInput {
  version: number;
  old_value: unknown;
  scope?: string;
  /** 危险操作必填，留痕。 */
  reason: string;
}

export function rollbackAdminConfig(
  key: string,
  input: AdminConfigRollbackInput
) {
  return adminRequest<AdminConfigEntry>(
    "POST",
    `/admin/config/${encodeURIComponent(key)}/rollback`,
    input
  );
}

/* ---------------- 数据接口（/admin/datasources） ---------------- */

/** 端点的健康快照：只有最近一次，不含成功率/P95（那是后续切片的事）。 */
export interface AdminDatasourceHealth {
  /** `ok` / `error` / `running` / `never` / `on_demand` / `unavailable`。 */
  state: string;
  job: string | null;
  jobs: string[];
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  /** 采集结果的 JSON 预览（可能被后端截断成字符串）。 */
  result: unknown;
  error: string | null;
  last_success_at: string | null;
}

/** 可调参数名，与服务端 `collection.<id>.<param>` 的末段一一对应。 */
export type DatasourceParam =
  | "enabled"
  | "interval_seconds"
  | "at"
  | "timeout_ms"
  | "max_retries"
  | "degradation";

export interface DatasourceParamLimit {
  min?: number;
  max?: number;
  options?: string[];
  reason?: string;
}

/** 时点边界与数值参数不同，用 `HH:MM` 字符串（直接喂 `input[type=time]`）。 */
export interface DatasourceAtLimit {
  min?: string;
  max?: string;
}

export interface AdminDatasourceItem {
  id: string;
  source: string;
  source_label: string;
  kind: string;
  description: string;
  /** 上游主请求地址，只读展示；派生端点（如 emotion）没有独立上游时为 null。 */
  url: string | null;
  /** `daily` / `interval` / `on_demand`。 */
  schedule: string;
  schedule_label: string;
  /** 每周成功一次即可（本周未成功时按交易日补跑）。 */
  weekly: boolean;
  at: string | null;
  job_names: string[];
  /** 配置表里的覆盖值，未覆盖为 null。 */
  stored: Record<string, unknown>;
  effective: Record<string, unknown>;
  defaults: Record<string, unknown>;
  editable: DatasourceParam[];
  limits: Partial<Record<Exclude<DatasourceParam, "at">, DatasourceParamLimit>> & {
    at?: DatasourceAtLimit;
  };
  config_keys: Record<string, string>;
  note: string | null;
  health: AdminDatasourceHealth;
}

export interface AdminDatasourceList {
  items: AdminDatasourceItem[];
  sources: { id: string; label: string }[];
  schedules: { id: string; label: string }[];
  health_baseline: string;
  as_of: string;
}

export interface AdminDatasourceUpdateInput {
  params: Record<string, unknown>;
  /** 页面看到的覆盖值（未覆盖为 null），逐参数做乐观锁。 */
  old?: Record<string, unknown>;
  reason?: string;
}

export interface AdminDatasourceProbeResult {
  id: string;
  kind: string;
  source: string;
  source_label: string;
  ok: boolean;
  latency_ms: number;
  timeout_ms: number;
  sample: string | null;
  error: string | null;
  /** 恒为 false：探活不写库。 */
  persisted: boolean;
  as_of: string;
}

export interface AdminDatasourceRunResult {
  id: string;
  kind: string;
  job: string;
  ok: boolean;
  duration_ms: number | null;
  result: unknown;
  error: string | null;
  health: AdminDatasourceHealth;
  as_of: string;
}

export interface AdminDatasourceHealthBoard {
  items: {
    id: string;
    kind: string;
    source: string;
    source_label: string;
    schedule: string;
    at: string | null;
    interval_seconds: number | null;
    health: AdminDatasourceHealth;
  }[];
  scheduler: {
    enabled: boolean;
    force_session: boolean;
    interval_seconds: number;
    running: string[];
    done: Record<string, string>;
    server_time: string;
  } | null;
  health_baseline: string;
  as_of: string;
}

export function listAdminDatasources() {
  return adminRequest<AdminDatasourceList>("GET", "/admin/datasources");
}

export function updateAdminDatasource(
  id: string,
  input: AdminDatasourceUpdateInput
) {
  return adminRequest<AdminDatasourceItem & { changed: string[] }>(
    "PUT",
    `/admin/datasources/${encodeURIComponent(id)}`,
    input
  );
}

export function getAdminDatasourceHealth() {
  return adminRequest<AdminDatasourceHealthBoard>(
    "GET",
    "/admin/datasources/health"
  );
}

export function probeAdminDatasource(id: string) {
  return adminRequest<AdminDatasourceProbeResult>(
    "POST",
    `/admin/datasources/${encodeURIComponent(id)}/probe`
  );
}

/* ---------------- 数据源路由（切换源 / 自动转移） ---------------- */

export type AdminRoutingMode = "legacy" | "routed";

export interface AdminRoutingInfo {
  mode: AdminRoutingMode;
  stored_mode: AdminRoutingMode | null;
  router_ready: boolean;
  capabilities: string[];
  modes: AdminRoutingMode[];
  note: string;
}

export interface AdminSourceCapabilityView {
  capability: string;
  enabled: boolean;
  priority: number;
  equivalence: string;
  limitations: string[];
  min_rows: number | null;
  allow_empty: boolean;
}

export interface AdminSourceHealthRow {
  capability: string;
  status: string;
  consecutive_failures: number;
  consecutive_successes: number;
  latency_ms_ewma: number | null;
  last_ok_at: string | null;
  last_error_at: string | null;
  last_error_kind: string | null;
  cooldown_until: string | null;
  switches_24h: number;
}

export interface AdminSourceItem {
  name: string;
  label: string;
  enabled: boolean;
  priority: number;
  capabilities: AdminSourceCapabilityView[];
  health: AdminSourceHealthRow[] | null;
  health_note: string;
}

export interface AdminSourceRoute {
  capability: string;
  sources: string[];
  enabled_sources: string[];
}

export interface AdminSourceList {
  items: AdminSourceItem[];
  routes: AdminSourceRoute[];
  as_of: string;
  health_baseline: string;
}

export function getAdminRouting() {
  return adminRequest<AdminRoutingInfo>("GET", "/admin/datasources/routing");
}

export function setAdminRouting(mode: AdminRoutingMode, reason?: string) {
  return adminRequest<{ mode: AdminRoutingMode; capabilities: string[]; as_of: string }>(
    "PUT",
    "/admin/datasources/routing",
    { mode, ...(reason ? { reason } : {}) }
  );
}

export function listAdminSources() {
  return adminRequest<AdminSourceList>("GET", "/admin/datasources/sources");
}

export function updateAdminSource(
  source: string,
  input: { enabled?: boolean; notes?: string | null }
) {
  return adminRequest<AdminSourceItem>(
    "PATCH",
    `/admin/datasources/sources/${encodeURIComponent(source)}`,
    input
  );
}

export function updateAdminSourceCapability(
  source: string,
  capability: string,
  input: { enabled?: boolean; priority?: number }
) {
  return adminRequest<AdminSourceCapabilityView>(
    "PATCH",
    `/admin/datasources/sources/${encodeURIComponent(source)}/capabilities/${encodeURIComponent(capability)}`,
    input
  );
}

export function runAdminDatasource(id: string) {
  return adminRequest<AdminDatasourceRunResult>(
    "POST",
    `/admin/datasources/${encodeURIComponent(id)}/run`
  );
}

/* ---------------- 事件管理（/admin/events，admin-console.md §3.6） ---------------- */

/** 投递分布：pending=queued/claimed/running、delivered=done/coalesced（已收尾）、skipped=认领时被预算拦下、failed=dead。 */
export interface AdminEventDelivery {
  pending: number;
  delivered: number;
  skipped: number;
  failed: number;
  /** 被人工丢弃的死信（dead → discarded），不计入 failed。 */
  discarded: number;
  /** 后端没见过的状态——出现非 0 说明状态机加了新态而前端还没跟上。 */
  unknown: number;
  total: number;
}

export interface AdminEventRow {
  id: number;
  type: string;
  /** 事件类型中文名（后端 `EVENT_LABELS`）；原始 `type` 保留给小字 / title。 */
  type_label?: string;
  /** 一句话说明「什么情况下触发」。 */
  type_description?: string;
  severity: number;
  subject_type: string;
  subject_id: string;
  dedupe_key: string;
  origin: string;
  trace_id: string;
  as_of: string;
  created_at: string;
  delivery: AdminEventDelivery;
  /** 仅详情端点返回；列表不返回，避免整页 payload。 */
  payload?: Record<string, unknown>;
}

/** 一条事件的唤醒项（`wake_queue` 行）。 */
export interface AdminWake {
  id: number;
  agent_id: AgentId;
  event_id: number;
  priority: number;
  status: string;
  attempts: number;
  run_after: string | null;
  claimed_at: string | null;
  created_at: string;
}

export interface AdminEventDetail {
  event: AdminEventRow;
  wakes: AdminWake[];
  delivery: AdminEventDelivery;
}

/** 闭环矩阵的一行：这条事件对某个 agent 的「命中 → 闸门 → 投递 → 处理」。 */
export interface AdminEventDeliveryRow {
  agent: {
    id: AgentId;
    /** 目录里查不到时为空（孤儿 policy 或 agent 已删）。 */
    name: string | null;
    status: string | null;
    owner_username: string | null;
  };
  matched: {
    covered: boolean;
    /** 命中的订阅 pattern，例如 `market.*`；未命中为 null。 */
    pattern: string | null;
    /** P0 只有一种口径：按**当前**订阅重算，不是发布当时的历史真相。 */
    source: "current_policy";
  };
  gate: {
    reason: string | null;
    detail: Record<string, unknown> | null;
  };
  delivery: {
    /** 唤醒项被合并掉后仍可能有账本行，此时按账本的 `wake_id` 展示。 */
    wake_id: number | null;
    /** 唤醒状态词汇（`done` / `dead` / `skipped` …），账本行已换算成同一套。 */
    status: string;
    queued_at: string | null;
    claimed_at: string | null;
    attempts: number;
    /** `subscription` = 有唤醒项（执行真相）；`ledger` = 只剩投递账本行。 */
    via: "subscription" | "ledger";
    /** 仅 `via="ledger"`：账本原值（`delivered` / `acked` …）。 */
    ledger_status?: string;
    /** 仅 `via="ledger"`：agent 回执时刻。 */
    acknowledged_at?: string | null;
  } | null;
  run: {
    run_id: number;
    state: string;
    outcome: string | null;
    started_at: string;
    ended_at: string | null;
    duration_ms: number | null;
    token_used: number;
    /** 这一轮时间窗内落库的 note / plan / agenda（近似归属）。 */
    outputs: { kind: string; id: string; title: string; at: string }[];
  } | null;
  /** 事件级回执，仅资讯批成员有（`news_batch_event`）。 */
  receipt: { outcome: string; summary: string } | null;
}

export interface AdminEventDeliveryDetail {
  event: AdminEventRow;
  rows: AdminEventDeliveryRow[];
  summary: {
    candidates: number;
    delivered: number;
    skipped: number;
    failed: number;
    /** 当前订阅命中、却既没有唤醒项也没有闸门记录的历史缺口。 */
    no_wake: number;
  };
}

export interface AdminEventPage {
  total: number;
  items: AdminEventRow[];
  page: number;
  page_size: number;
  total_pages: number;
}

export interface AdminEventQuery {
  types?: string[];
  severities?: number[];
  agent?: AgentId;
  trace_id?: string;
  dedupe_key?: string;
  /** ISO 时间；不带时区按上海墙上时间解析（后端 `to_utc` 口径）。 */
  from?: string;
  to?: string;
  page?: number;
  page_size?: number;
}

export function listAdminEvents(query: AdminEventQuery = {}) {
  const search = new URLSearchParams();
  // type / severity 是可多选维度：URLSearchParams.set 会覆盖，必须 append
  for (const type of query.types ?? []) search.append("type", type);
  for (const severity of query.severities ?? []) {
    search.append("severity", String(severity));
  }
  if (query.agent) search.set("agent", String(query.agent));
  if (query.trace_id) search.set("trace_id", query.trace_id);
  if (query.dedupe_key) search.set("dedupe_key", query.dedupe_key);
  if (query.from) search.set("from", query.from);
  if (query.to) search.set("to", query.to);
  if (query.page) search.set("page", String(query.page));
  if (query.page_size) search.set("page_size", String(query.page_size));
  return adminRequest<AdminEventPage>("GET", `/admin/events?${search.toString()}`);
}

export function getAdminEvent(id: number) {
  return adminRequest<AdminEventDetail>("GET", `/admin/events/${id}`);
}

/** 事件闭环矩阵：这条事件投给了谁、谁被叫醒、醒来干了啥、为什么没投。 */
export function getAdminEventDelivery(id: number, limit = 50) {
  return adminRequest<AdminEventDeliveryDetail>(
    "GET",
    `/admin/events/${id}/delivery?limit=${limit}`
  );
}

export interface AdminReplayResult {
  event_id: number;
  /** 本次新建唤醒项的 agent。 */
  enqueued: number[];
  /** 既有唤醒项被复位为 queued 的 agent（含此前 done / dead / discarded）。 */
  reset: number[];
  skipped: { agent_id: AgentId; reason: string }[];
}

export function replayAdminEvent(id: number) {
  return adminRequest<AdminReplayResult>(
    "POST",
    `/admin/events/${id}/replay`
  );
}

/** 死信行：唤醒项 + 关联事件摘要（列表只看摘要，点开走事件详情）。 */
export interface AdminDeadLetterRow extends AdminWake {
  event: {
    type: string;
    /** 事件类型中文名与一句话说明（后端 `_event_summary` 带出）。 */
    type_label?: string;
    type_description?: string;
    subject_type: string;
    subject_id: string;
    severity: number;
    origin: string;
    trace_id: string;
    created_at: string;
  };
}

export interface AdminDeadLetterPage {
  total: number;
  items: AdminDeadLetterRow[];
  page: number;
  page_size: number;
  total_pages: number;
}

export function listAdminDeadLetters(page = 1, pageSize = 50) {
  const search = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  });
  return adminRequest<AdminDeadLetterPage>(
    "GET",
    `/admin/events/dead-letters?${search.toString()}`
  );
}

export function requeueAdminDeadLetter(wakeId: number) {
  return adminRequest<AdminWake>(
    "POST",
    `/admin/events/dead-letters/${wakeId}/requeue`
  );
}

export function discardAdminDeadLetter(wakeId: number, reason: string) {
  return adminRequest<AdminWake & { reason: string }>(
    "POST",
    `/admin/events/dead-letters/${wakeId}/discard`,
    { reason }
  );
}

export interface AdminPublishEventInput {
  type: string;
  subject_type: string;
  subject_id: string;
  payload?: Record<string, unknown>;
  dedupe_key?: string;
  /** 只接受 0（P0）/ 1（P1）：P2 是合并级噪音，后端直接拒。 */
  severity: number;
  trace_id?: string;
}

export interface AdminPublishEventResult {
  event: AdminEventRow;
  created: boolean;
  woken_agents: AgentId[];
  skipped_agents: AgentId[];
}

export function publishAdminEvent(input: AdminPublishEventInput) {
  return adminRequest<AdminPublishEventResult>(
    "POST",
    "/admin/events/publish",
    input
  );
}

// ---- 订阅查看（跨 agent 反查「谁订阅了 X」） ----

/** 一条 `wake_policy`（一个 agent 一行）在后台的展示形态。 */
export interface AdminEventSubscriptionRow {
  agent_id: AgentId;
  /** `agent` 行已不存在（软删残留）时为 null——不拿 id 冒充名字。 */
  agent_name: string | null;
  agent_status: string | null;
  /** 订阅的事件类型，可能含 `market.*` 这样的通配。 */
  on: string[];
  priority: number;
  budget: Record<string, unknown>;
  where: Record<string, unknown>;
  /** 三态：`true` 已按事件类型过滤、`null` 没传类型。不给 `false`。 */
  subscribed_to_event_type: boolean | null;
}

export interface AdminEventSubscriptionPage {
  total: number;
  items: AdminEventSubscriptionRow[];
  /** 被默认排除的孤儿订阅条数（`agent` 行已不存在）；隐藏但告知。 */
  orphan_count: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface AdminEventSubscriptionQuery {
  /** 只返回会命中该类型的订阅（通配 `market.*` 同样命中）。 */
  event_type?: string;
  /** 只看配了注意力预算的订阅。 */
  has_budget?: boolean;
  /** 连 `agent` 行已不存在的订阅一起返回（排查残留用）；默认排除。 */
  include_orphans?: boolean;
  page?: number;
  page_size?: number;
}

export interface AdminEventSubscriptionDetail
  extends Omit<AdminEventSubscriptionRow, "subscribed_to_event_type"> {
  /** `on` 里的通配展开成注册表里真实存在的类型。 */
  matched_event_types: string[];
  /** 该 agent 最近 10 条唤醒项，按 id 倒序。 */
  recent_wakes: AdminWake[];
}

export function listAdminEventSubscriptions(
  query: AdminEventSubscriptionQuery = {}
) {
  const search = new URLSearchParams();
  if (query.event_type) search.set("event_type", query.event_type);
  if (query.has_budget !== undefined) {
    search.set("has_budget", String(query.has_budget));
  }
  if (query.include_orphans) {
    search.set("include_orphans", "true");
  }
  if (query.page) search.set("page", String(query.page));
  if (query.page_size) search.set("page_size", String(query.page_size));
  return adminRequest<AdminEventSubscriptionPage>(
    "GET",
    `/admin/events/subscriptions?${search.toString()}`
  );
}

export function getAdminEventSubscription(agentId: AgentId) {
  return adminRequest<AdminEventSubscriptionDetail>(
    "GET",
    `/admin/events/subscriptions/${agentId}`
  );
}

// ---- 任务管理（docs/admin-console.md §3.8 前半） ----

export type AdminTaskKind = "daily" | "interval" | "matcher";

/** 最近一次执行（来自调度器/撮合的进程内存 health，重启归零）。 */
export interface AdminTaskLastRun {
  state: "running" | "ok" | "error" | "never";
  trigger?: "schedule" | "manual" | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  result?: unknown;
  error?: string | null;
  last_success_at?: string | null;
}

export interface AdminTask {
  name: string;
  kind: AdminTaskKind;
  /** daily=HH:MM；interval/matcher=every Ns */
  schedule: string;
  enabled: boolean;
  running: boolean;
  next_run: string | null;
  /** 周更任务：启动恢复完成前为 false（attempts/next_run 不可信）；非周更任务为 null。 */
  weekly_history_ready?: boolean | null;
  /** false = 不跟 A 股交易日历（外盘）；next_run 已按它算好，不要再按 A 股日历推。 */
  trading_day_only?: boolean;
  last: AdminTaskLastRun | null;
}

export interface AdminTaskList {
  items: AdminTask[];
  server_time: string;
}

export interface AdminTaskRunResult {
  name: string;
  kind: AdminTaskKind;
  ok: boolean;
  duration_ms: number | null;
  result: unknown;
  error: string | null;
}

export interface AdminTaskToggleResult {
  name: string;
  kind: AdminTaskKind;
  enabled: boolean;
  config_key: string;
}

/** 一行 task_run（append-only 执行历史）。 */
export interface AdminTaskRunRow {
  id: number;
  task_name: string;
  status: "running" | "ok" | "error";
  trigger: "schedule" | "manual";
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
  result: unknown;
  error: string | null;
}

export interface AdminTaskHistoryPage {
  name: string | null;
  items: AdminTaskRunRow[];
  pagination: PaginationMeta;
}

export function listAdminTasks() {
  return adminRequest<AdminTaskList>("GET", "/admin/tasks");
}

export function runAdminTask(name: string) {
  return adminRequest<AdminTaskRunResult>(
    "POST",
    `/admin/tasks/${encodeURIComponent(name)}/run`
  );
}

export function pauseAdminTask(name: string, reason?: string) {
  return adminRequest<AdminTaskToggleResult>(
    "POST",
    `/admin/tasks/${encodeURIComponent(name)}/pause`,
    { reason }
  );
}

export function resumeAdminTask(name: string, reason?: string) {
  return adminRequest<AdminTaskToggleResult>(
    "POST",
    `/admin/tasks/${encodeURIComponent(name)}/resume`,
    { reason }
  );
}

export function listAdminTaskHistory(params: {
  name?: string;
  page?: number;
  pageSize?: number;
} = {}) {
  const search = new URLSearchParams({
    page: String(params.page ?? 1),
    page_size: String(params.pageSize ?? 50),
  });
  if (params.name) search.set("name", params.name);
  return adminRequest<AdminTaskHistoryPage>(
    "GET",
    `/admin/tasks/history?${search.toString()}`
  );
}

/* ---------------- 管理员账号（/admin/admins，仅 super_admin） ---------------- */

/** 后台管理员账号（能登录 /admin 的人），与平台用户 `PlatformUser` 不是一回事。 */
export interface ManagedAdmin {
  id: string;
  username: string;
  display_name: string | null;
  role: string;
  role_description: string | null;
  role_permissions: string[];
  status: string;
  must_change_password: boolean;
  locked_until: string | null;
  last_login_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AdminRoleOption {
  name: string;
  description: string | null;
  permissions: string[];
}

export interface AdminListResult {
  items: ManagedAdmin[];
  count: number;
  roles: AdminRoleOption[];
}

export function listManagedAdmins() {
  return adminRequest<AdminListResult>("GET", "/admin/admins");
}

export function createManagedAdmin(input: {
  username: string;
  password?: string;
  display_name?: string;
  role: string;
}) {
  return adminRequest<{
    admin: ManagedAdmin;
    temporary_password: string | null;
  }>("POST", "/admin/admins", input);
}

export function updateManagedAdmin(
  adminId: string,
  input: { display_name?: string; role?: string; status?: string }
) {
  return adminRequest<ManagedAdmin>("PUT", `/admin/admins/${adminId}`, input);
}

export function deleteManagedAdmin(adminId: string) {
  return adminRequest<{ id: string; username: string; deleted: boolean }>(
    "DELETE",
    `/admin/admins/${adminId}`
  );
}

/** 重置成一次性临时口令：明文只在这一响应里出现，旧会话同时失效。 */
export function resetManagedAdminPassword(adminId: string) {
  return adminRequest<{
    admin: ManagedAdmin;
    temporary_password: string;
  }>("POST", `/admin/admins/${adminId}/password`);
}

export function forceLogoutManagedAdmin(adminId: string) {
  return adminRequest<{ id: string; revoked_sessions: number }>(
    "POST",
    `/admin/admins/${adminId}/logout`
  );
}

/* ---------------- 策略（Role / Playbook，/strategy/*，普通 admin 可写） ---------------- */

export type StrategySource = "preset" | "user" | "agent";
export type StrategyStatus = "active" | "draft";

/** 长文本说明的固定 5 区块（后端 `BRIEF_SECTIONS`）；缺省或空串表示未填。 */
export interface StrategyBrief {
  /** 人设：角色设定、说话/决策风格。 */
  persona?: string;
  /** 买入逻辑。 */
  buy_logic?: string;
  /** 卖出逻辑（止盈/止损/离场）。 */
  sell_logic?: string;
  /** 风控纪律：不可逾越的红线。 */
  risk_discipline?: string;
  /** 注意事项。 */
  notes?: string;
}

/** 角色 mandate：风险硬约束（比例基数按账户权益算），由交易风控执行，本页只做编辑入口。 */
export interface StrategyMandate {
  /** 单票上限，0–1 比例（0.2 = 20%）。 */
  max_position_pct: number;
  /** 总仓位上限，0–1 比例。 */
  max_gross_pct: number;
  /** 日内止损线，0–1 比例。 */
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

export interface StrategyRole {
  id: number | null;
  name: string;
  mandate: StrategyMandate;
  allowed_playbooks: string[];
  forbidden: string[];
  /** 展示用分类标签（游资 / 基金经理 / 短线…），不参与风控判定。 */
  tags: string[];
  style: string | null;
  horizon: string | null;
  brief: StrategyBrief | null;
  source: StrategySource;
  agent_id: AgentId | null;
  status: StrategyStatus;
  seed_files?: Record<string, string>;
  seed_version?: number;
  mentor_benchmark?: Record<string, unknown>;
  evaluation_contract?: Record<string, unknown>;
  template_key?: string | null;
  evaluation_status?: "incubating" | "evaluable";
  created_at: string | null;
  updated_at: string | null;
}

/** 列表行：不含 template，模板走 `/strategy/playbooks/{key}` 详情。 */
export interface StrategyPlaybookSummary {
  id: number | null;
  key: string;
  name: string;
  version: number;
  description: string | null;
  source: StrategySource;
  status: StrategyStatus;
}

export interface StrategyPlaybook extends StrategyPlaybookSummary {
  template: Record<string, unknown>;
  agent_id: AgentId | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface StrategyRoleCreateInput {
  name: string;
  mandate: StrategyMandate;
  allowed_playbooks?: string[];
  forbidden?: string[];
  tags?: string[];
  style?: string | null;
  horizon?: string | null;
  brief?: StrategyBrief | null;
  source?: StrategySource;
  status?: StrategyStatus;
  template_key?: string | null;
  evaluation_contract?: Record<string, unknown>;
}

export type StrategyRoleUpdateInput = Partial<
  Omit<StrategyRoleCreateInput, "source">
>;

export interface StrategyPlaybookCreateInput {
  key: string;
  name: string;
  template: Record<string, unknown>;
  description?: string | null;
  source?: StrategySource;
  status?: StrategyStatus;
}

export interface StrategyPlaybookUpdateInput {
  template?: Record<string, unknown>;
  description?: string | null;
  name?: string;
  status?: StrategyStatus;
}

/** strategy 路由同样走 `{fact,gap,evidence,as_of}` 四段（缺数据是 gap 不是错误）。 */
export interface StrategyEnvelope<T> {
  fact: T | null;
  gap: string | null;
  evidence: string | null;
  as_of: string | null;
}

interface StrategyListFact<T> {
  items: T[];
  count: number;
  as_of: string | null;
}

export function listAdminRoles() {
  return adminRequest<StrategyEnvelope<StrategyListFact<StrategyRole>>>(
    "GET",
    "/strategy/roles"
  );
}

export function createAdminRole(input: StrategyRoleCreateInput) {
  return adminRequest<
    StrategyEnvelope<{ role: StrategyRole; warnings: string[] }>
  >("POST", "/strategy/roles", input);
}

export function updateAdminRole(
  name: string,
  input: StrategyRoleUpdateInput
) {
  return adminRequest<
    StrategyEnvelope<{ role: StrategyRole; warnings: string[] }>
  >("PUT", `/strategy/roles/${encodeURIComponent(name)}`, input);
}

export function deleteAdminRole(name: string) {
  return adminRequest<StrategyEnvelope<{ deleted: string }>>(
    "DELETE",
    `/strategy/roles/${encodeURIComponent(name)}`
  );
}

export function listAdminPlaybooks() {
  return adminRequest<
    StrategyEnvelope<StrategyListFact<StrategyPlaybookSummary>>
  >("GET", "/strategy/playbooks");
}

/** 编辑 template 前取全量；列表接口不带 template。 */
export function getAdminPlaybook(key: string) {
  return adminRequest<StrategyEnvelope<{ playbook: StrategyPlaybook }>>(
    "GET",
    `/strategy/playbooks/${encodeURIComponent(key)}`
  );
}

export function createAdminPlaybook(input: StrategyPlaybookCreateInput) {
  return adminRequest<StrategyEnvelope<{ playbook: StrategyPlaybook }>>(
    "POST",
    "/strategy/playbooks",
    input
  );
}

export function updateAdminPlaybook(
  key: string,
  input: StrategyPlaybookUpdateInput
) {
  return adminRequest<StrategyEnvelope<{ playbook: StrategyPlaybook }>>(
    "PUT",
    `/strategy/playbooks/${encodeURIComponent(key)}`,
    input
  );
}

/* ---------------- 交易日志（只读，docs/trade-journal.md） ---------------- */

export interface AdminJournalListParams {
  agent_id?: string;
  decision?: string;
  code?: string;
  playbook_key?: string;
  setup?: string;
  limit?: number;
  offset?: number;
}

export function listAdminJournals(params?: AdminJournalListParams) {
  const search = new URLSearchParams();
  if (params?.agent_id) search.set("agent_id", params.agent_id);
  if (params?.decision) search.set("decision", params.decision);
  if (params?.code) search.set("code", params.code);
  if (params?.playbook_key) search.set("playbook_key", params.playbook_key);
  if (params?.setup) search.set("setup", params.setup);
  if (params?.limit != null) search.set("limit", String(params.limit));
  if (params?.offset != null) search.set("offset", String(params.offset));
  const query = search.toString();
  return adminRequest<StrategyEnvelope<JournalListFact>>(
    "GET",
    `/strategy/journal${query ? `?${query}` : ""}`
  );
}

export function getAdminJournal(journalId: number) {
  return adminRequest<StrategyEnvelope<JournalDetailFact>>(
    "GET",
    `/strategy/journal/${journalId}`
  );
}

export function getAdminJournalStats(params?: {
  by?: string;
  min_sample?: number;
  agent_id?: string;
  code?: string;
  playbook_key?: string;
}) {
  const search = new URLSearchParams();
  if (params?.by) search.set("by", params.by);
  if (params?.min_sample != null) {
    search.set("min_sample", String(params.min_sample));
  }
  if (params?.agent_id) search.set("agent_id", params.agent_id);
  if (params?.code) search.set("code", params.code);
  if (params?.playbook_key) search.set("playbook_key", params.playbook_key);
  const query = search.toString();
  return adminRequest<StrategyEnvelope<JournalStatsFact>>(
    "GET",
    `/strategy/journal/stats${query ? `?${query}` : ""}`
  );
}

/* ---------------- 策略试验预算（只读，docs/trial-budget.md） ---------------- */

export function listAdminTrialBudgets(params?: TrialBudgetListParams) {
  const search = new URLSearchParams();
  if (params?.account_id) search.set("account_id", params.account_id);
  if (params?.agent_id) search.set("agent_id", params.agent_id);
  if (params?.playbook_key) search.set("playbook_key", params.playbook_key);
  if (params?.status) search.set("status", params.status);
  if (params?.limit != null) search.set("limit", String(params.limit));
  if (params?.offset != null) search.set("offset", String(params.offset));
  const query = search.toString();
  return adminRequest<StrategyEnvelope<TrialBudgetListFact>>(
    "GET",
    `/strategy/trial-budgets${query ? `?${query}` : ""}`
  );
}

export function getAdminTrialBudget(budgetId: number) {
  return adminRequest<StrategyEnvelope<TrialBudgetDetailFact>>(
    "GET",
    `/strategy/trial-budgets/${budgetId}`
  );
}

/* ---------------- 声明式盘中策略规则（S4 只读 + 紧急操作，REST #1–#20） ---------------- */

function queryString(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  const query = search.toString();
  return query ? `?${query}` : "";
}

export function listAdminStrategyRules(params?: {
  account_id?: string;
  status?: string;
  limit?: number;
  offset?: number;
}) {
  return adminRequest<StrategyEnvelope<StrategyRuleListFact>>(
    "GET",
    `/strategy/rules${queryString({ ...params })}`
  );
}

export function getAdminStrategyRule(ruleId: number) {
  return adminRequest<StrategyEnvelope<StrategyRuleDetailFact>>(
    "GET",
    `/strategy/rules/${ruleId}`
  );
}

export function getAdminStrategyHealth() {
  return adminRequest<StrategyEnvelope<StrategyHealthFact>>(
    "GET",
    "/strategy/strategy-health"
  );
}

export function listAdminStrategyAccountSwitches() {
  return adminRequest<StrategyEnvelope<AccountSwitchListFact>>(
    "GET",
    "/strategy/account-switches"
  );
}

export function setAdminStrategyAccountSwitch(
  accountId: string,
  input: { enabled: boolean; reason?: string }
) {
  return adminRequest<
    StrategyEnvelope<{ account_switch: unknown; changed: boolean; cancelled_orders?: unknown }>
  >("PUT", `/strategy/account-switches/${accountId}`, input);
}

export function pauseAdminStrategyRule(
  ruleId: number,
  version: number,
  input: { cancel_open_buys?: boolean; reason?: string }
) {
  return adminRequest<StrategyEnvelope<PauseFact>>(
    "POST",
    `/strategy/rules/${ruleId}/versions/${version}/pause`,
    input
  );
}

export function retireAdminStrategyRule(
  ruleId: number,
  input: { version?: number; confirm: boolean; reason?: string }
) {
  return adminRequest<StrategyEnvelope<RetireFact>>(
    "POST",
    `/strategy/rules/${ruleId}/retire`,
    input
  );
}

export function getAdminStrategyRuleGate(ruleId: number, version: number) {
  return adminRequest<StrategyEnvelope<ReplayGateFact>>(
    "GET",
    `/strategy/rules/${ruleId}/versions/${version}/replay-gate`
  );
}

export function getAdminStrategyRuleShadow(ruleId: number, version: number) {
  return adminRequest<StrategyEnvelope<ShadowFact>>(
    "GET",
    `/strategy/rules/${ruleId}/versions/${version}/shadow`
  );
}

export function listAdminStrategyRuleSignals(
  ruleId: number,
  version: number,
  params?: {
    status?: string;
    mode?: string;
    code?: string;
    trade_date?: string;
    limit?: number;
    offset?: number;
  }
) {
  return adminRequest<StrategyEnvelope<SignalListFact>>(
    "GET",
    `/strategy/rules/${ruleId}/versions/${version}/signals${queryString({ ...params })}`
  );
}

export function getAdminStrategyRuleSignal(
  ruleId: number,
  version: number,
  signalId: number
) {
  return adminRequest<StrategyEnvelope<SignalDetailFact>>(
    "GET",
    `/strategy/rules/${ruleId}/versions/${version}/signals/${signalId}`
  );
}

export function getAdminStrategyRuleStats(
  ruleId: number,
  version: number,
  params?: { start_date?: string; end_date?: string }
) {
  return adminRequest<StrategyEnvelope<RuleStatsFact>>(
    "GET",
    `/strategy/rules/${ruleId}/versions/${version}/stats${queryString({ ...params })}`
  );
}

/* ---------------- 通知通道（/admin/notifications，见 docs/admin-console.md §3.4） ---------------- */

export type AdminNotificationKind =
  | "risk_alert"
  | "bust"
  | "contest"
  | "anomaly"
  | "test";

/** 全站一条通知；`recipient_username` 后端按 `user_account.id` 投影，查不到为 null。 */
export interface AdminNotification {
  id: number;
  recipient_user_id: UserId;
  recipient_username: string | null;
  kind: AdminNotificationKind;
  /** kind 中文名（后端 `NOTIFICATION_KIND_LABELS`）。 */
  kind_label: string;
  severity: number;
  severity_label: string;
  channel: string;
  title: string;
  body: string;
  payload: Record<string, unknown>;
  event_id: number | null;
  read_at: string | null;
  created_at: string | null;
}

export interface AdminNotificationQuery {
  recipient_user_id?: UserId;
  kind?: string;
  severity?: number;
  read?: boolean;
  channel?: string;
  /** ISO / datetime-local；裸时间后端按北京时间理解。 */
  since?: string;
  until?: string;
  page?: number;
  page_size?: number;
}

export interface AdminNotificationPage {
  items: AdminNotification[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface AdminNotificationStats {
  total: number;
  unread: number;
  by_kind: Record<string, number>;
  by_severity: Record<string, number>;
  by_channel: Record<string, number>;
  /** 全部 kind 的中文名，页面拿它渲染筛选项（不在前端抄第二份 kind 清单）。 */
  kind_labels: Record<string, string>;
}

export interface AdminNotificationChannel {
  name: string;
  enabled: boolean;
  description: string;
  configured: boolean;
}

function notificationQueryString(query: AdminNotificationQuery): string {
  const search = new URLSearchParams();
  if (query.recipient_user_id !== undefined) {
    search.set("recipient_user_id", String(query.recipient_user_id));
  }
  if (query.kind) search.set("kind", query.kind);
  if (query.severity !== undefined) search.set("severity", String(query.severity));
  if (query.read !== undefined) search.set("read", String(query.read));
  if (query.channel) search.set("channel", query.channel);
  if (query.since) search.set("since", query.since);
  if (query.until) search.set("until", query.until);
  if (query.page !== undefined) search.set("page", String(query.page));
  if (query.page_size !== undefined) search.set("page_size", String(query.page_size));
  const text = search.toString();
  return text ? `?${text}` : "";
}

export function listAdminNotifications(query: AdminNotificationQuery = {}) {
  return adminRequest<AdminNotificationPage>(
    "GET",
    `/admin/notifications${notificationQueryString(query)}`
  );
}

export function fetchAdminNotificationStats(query: { since?: string; until?: string } = {}) {
  const search = new URLSearchParams();
  if (query.since) search.set("since", query.since);
  if (query.until) search.set("until", query.until);
  const text = search.toString();
  return adminRequest<AdminNotificationStats>(
    "GET",
    `/admin/notifications/stats${text ? `?${text}` : ""}`
  );
}

export function fetchAdminNotificationChannels() {
  return adminRequest<{ channels: AdminNotificationChannel[] }>(
    "GET",
    "/admin/notifications/channels"
  );
}

export interface AdminTestNotificationInput {
  /** 不传 = 发给当前管理员（后端按 admin_user.username 匹配 user_account）。 */
  recipient_user_id?: UserId;
  severity?: number;
}

export interface AdminTestNotificationResult {
  id: number;
  recipient_user_id: UserId;
  kind: AdminNotificationKind;
  severity: number;
  channel: string;
  title: string;
}

export function sendAdminTestNotification(input: AdminTestNotificationInput = {}) {
  return adminRequest<AdminTestNotificationResult>(
    "POST",
    "/admin/notifications/test",
    { kind: "test", ...input }
  );
}

/* ---------------- 数据健康看板（/admin/data-health） ---------------- */

/** `system/domain/data_health.py` 的 `DataHealthStatus`。 */
export type AdminDataHealthStatus =
  | "ok"
  | "stale"
  | "empty"
  | "dirty"
  | "incomplete"
  /** 上游今天还没到发布时点（龙虎榜 18:00），不算异常。 */
  | "waiting";
export type AdminDataHealthSeverity = "ok" | "warn" | "fail";

/** `system/domain/data_health.py` 的 `RepairKind`。 */
export type AdminRepairKind = "sync" | "kline" | "recompute" | "manual" | "none";

/** 一张表的可修性判定：能修时给出 `kind/what/description`，不能修时为 null。 */
export interface AdminRepairSpec {
  kind: AdminRepairKind;
  /** 传给采集入口的 `--what`；`recompute` / `manual` / `none` 为空串。 */
  what: string;
  /** 该 what 是否支持指定交易日（不支持只能整体重刷）。 */
  supports_date: boolean;
  description: string;
}

export interface AdminDataHealthTable {
  table: string;
  /** 表的中文说明（来自后端 `TABLE_LABELS`，与 docs/data-model.md 对齐）。 */
  label: string | null;
  date_column: string;
  /** 该表总行数（不是最新一天的行数）。 */
  rows: number;
  /** 业务日期列的 MAX；ISO `YYYY-MM-DD`，空表为 null。 */
  latest: string | null;
  /** 最近交易日，ISO `YYYY-MM-DD`。 */
  expected: string | null;
  /** 落后几个交易日（不是自然日）。 */
  lag_days: number | null;
  status: AdminDataHealthStatus;
  /** 能自动修时的计划；与 `unrepairable_reason` 互斥且必有一个非空。 */
  repair: AdminRepairSpec | null;
  /** 不能修时的中文原因（竞价快照这类过了时点就没了）。 */
  unrepairable_reason: string | null;
  /** 上游发布时点 `HH:MM`；只有龙虎榜这类「当天晚些才有」的表有。 */
  publish_after: string | null;
}

/** 异常能不能修：能自动修 / 需要人决定 / 只能知道。 */
export type AdminRepairMode = "auto" | "manual" | "none";

export interface AdminRepairAdvice {
  mode: AdminRepairMode;
  /** 人话：下一步该点什么。 */
  action: string;
  /** 为什么不能自动修；`auto` 时为 null。 */
  reason: string | null;
}

export interface AdminDataHealthAnomaly {
  severity: AdminDataHealthSeverity;
  message: string;
  repair: AdminRepairAdvice;
  /** 表级异常带表名，能直接定位到修复按钮。 */
  table: string | null;
  /** 行级异常（孤儿账户）带主体，能定位到具体那条记录。 */
  subject: { type: string; id: number | string } | null;
}

export interface AdminDataHealthReport {
  as_of: string;
  latest_trade_date: string;
  /** 按表统计：23 张表里多少张正常 / 告警 / 异常。 */
  summary: Record<AdminDataHealthSeverity, number>;
  tables: AdminDataHealthTable[];
  /** 五条孤儿检查的计数。 */
  orphans: Record<string, number>;
  /** 人话异常，后端已按 fail > warn 排好序。 */
  anomalies: AdminDataHealthAnomaly[];
}

/** 一张表的修复结果（`system/application/data_repair.py` 的 `RepairOutcome`）。 */
export interface AdminRepairOutcome {
  table: string;
  kind: AdminRepairKind;
  ok: boolean;
  /** 中文：成功说补了多少，失败说卡在哪。 */
  detail: string;
  /** 补了哪些交易日（整体重刷或不可修时为空）。 */
  missing_dates: string[];
}

export interface AdminRepairResult {
  outcomes: AdminRepairOutcome[];
  mode: "dry_run" | "apply";
}

/** 一键修复时被跳过的异常：不静默丢弃，列成「需要你决定」。 */
export interface AdminSkippedRepair {
  anomaly: string;
  severity: AdminDataHealthSeverity;
  repair: { mode: AdminRepairMode; reason: string };
  reason: string;
  table: string | null;
}

export interface AdminRepairAllResult {
  outcomes: AdminRepairOutcome[];
  skipped: AdminSkippedRepair[];
  mode: "dry_run" | "apply";
}

/** 孤儿账户归档预览：`dry_run` 与 `apply` 返回同一结构，只有 `applied` 不同。 */
export interface AdminArchivePreview {
  account_id: AccountId;
  principal_id: PrincipalId | null;
  name: string;
  cash: string;
  frozen_cash: string;
  open_positions: { code: string; qty_total: string | null }[];
  /** 恒为 false：这个动作只写 `archived_at`，绝不删行。 */
  deletes_rows: boolean;
  would_archive_rows: number;
  active_accounts_before: number;
  active_accounts_after: number;
}

export interface AdminArchiveResult {
  applied: boolean;
  dry_run: boolean;
  allowed: boolean;
  /** 守卫拒绝时的中文原因（还有持仓 / 有冻结资金 / 不是孤儿）。 */
  refusal: string | null;
  preview: AdminArchivePreview;
}

export function getAdminDataHealth() {
  return adminRequest<AdminDataHealthReport>("GET", "/admin/data-health");
}

/** 只要表数组（目前前端用整份报告，保留给只刷表格的场景）。 */
export function getAdminDataHealthTables() {
  return adminRequest<AdminDataHealthTable[]>("GET", "/admin/data-health/tables");
}

/** 补采 / 重算一批表。`dry_run` 只算计划不动数据，`apply` 才真正跑。 */
export function repairDataHealth(
  tables: string[],
  mode: "dry_run" | "apply" = "dry_run"
) {
  return adminRequest<AdminRepairResult>("POST", "/admin/data-health/repair", {
    tables,
    mode,
  });
}

/** 一键修复：服务端重新体检，只修「能自动修」的，其余进 `skipped`。 */
export function repairAllDataHealth(mode: "dry_run" | "apply" = "dry_run") {
  return adminRequest<AdminRepairAllResult>(
    "POST",
    "/admin/data-health/repair-all",
    { mode }
  );
}

/** 归档一个孤儿账户：`dry_run` 只回预览，`apply` 才写 `archived_at`（不删行）。 */
export function archiveOrphanAccount(accountId: AccountId, dryRun = true) {
  return adminRequest<AdminArchiveResult>(
    "POST",
    `/admin/data-health/orphan-accounts/${accountId}/archive`,
    { dry_run: dryRun }
  );
}

/* ---------------- Prompt 审计（/admin/agents/{id}/prompts） ---------------- */

export type AdminPromptVariant = "full" | "resume";

/**
 * 静态段（你是谁 / 工具 / 收尾）走的通道（item 227）。
 * `inline` = 静态段还在用户消息里（老行为）；其余三条 = 进了 system 提示词。
 */
export type AdminPromptSystemChannel =
  | "inline"
  | "acp_session_new"
  | "reused"
  | "cli_flag";

/** 正文里的一段（`docs/prompt-management.md` §5 / §9.3）。区间是半开 `[start, end)`。 */
export interface AdminPromptSection {
  key: string;
  title: string;
  /** 段来源枚举，中文名走 `@/lib/labels` 的 `PROMPT_SECTION_SOURCE_LABEL`。 */
  source: string;
  /**
   * 静态段（system_prompt）还是动态段（用户 prompt）。prompt 详情接口不一定带，
   * 上下文分段转过来时透传，供 `buildPromptBlocks` 分组。
   */
  segment?: "static" | "dynamic";
  start: number;
  end: number;
  /** 正文超上限时该段被截断（正文尾部没了）。 */
  truncated?: boolean;
  /** 详情接口才带：该段实际文本。列表接口为 undefined。 */
  text?: string;
}

/**
 * 会话事实（§8）。`verdict` / `rotate_reason` 是 listener 给的判定原文，
 * 页面不翻译，避免把「为什么复用」改写成另一套口径。
 *
 * 字段全可选：老 listener 不上报 session 事实时后端给 `{}`（`session_info or {}`），
 * 不能假设每个键都在。
 */
export interface AdminPromptSession {
  reuse_hit?: boolean;
  verdict?: string;
  key?: string;
  /** session id 前缀；空 = 新会话。 */
  prefix?: string;
  turns?: number;
  total_tokens?: number;
  workdir_changed?: boolean;
  rotated?: boolean;
  rotate_reason?: string;
  rotate_requested_at?: number;
}

/**
 * listener 状态（列表接口顶层 `listener`）：区分「老 listener 没上报」与「上报失败」。
 * 只有 `can_report_prompts=false` 才能说「listener 旧」；能力位是 `prompt_audit`。
 */
export interface AdminPromptListener {
  version: string;
  capabilities: string[];
  can_report_prompts: boolean;
}

/** 列表行：**不含正文**，只给元信息 + 分段数（正文只在详情里按次读、按次审计）。 */
export interface AdminPromptRun {
  id: number;
  agent_id: AgentId;
  run_id: number | null;
  session_id: string;
  batch_id: string;
  variant: AdminPromptVariant;
  attempt: number;
  /** 这一轮实际用了这条 prompt（没被选中时 false）。 */
  used: boolean;
  /** 想续用但没接上，退回了全量。 */
  fallback: boolean;
  rotated: boolean;
  transport: "cli" | "acp" | string;
  cli: string;
  listener_version: string;
  origin: string;
  access: string;
  trigger_event_id: number | null;
  content_chars: number;
  content_sha256: string;
  truncated: boolean;
  /** 分段数（列表不返回分段区间本身）。 */
  section_count: number;
  /** 有没有分段：false 时详情页显示「无分段」，正文按段落切块。 */
  has_sections: boolean;
  /**
   * 静态段（你是谁 / 工具 / 收尾）走的通道（item 227）。
   * `null` = 老 listener 没上报这个字段，**不等于 inline**——别把「没记录」显示成「退回用户消息」。
   */
  system_channel: AdminPromptSystemChannel | null;
  /** 进 system 段的字数；`null` = 未上报。 */
  system_chars: number | null;
  session: AdminPromptSession;
  reported_at: string | null;
  ingested_at: string | null;
}

/** 详情：列表行 + 正文 + 分段切片（每段带 `text`）。 */
export interface AdminPromptDetail extends AdminPromptRun {
  content: string;
  sections: AdminPromptSection[];
  /** 上报时有没有分段：空数组有两种来源（没报分段 / 分段非法被丢），只有它能区分。 */
  sections_reported: boolean;
}

export interface AdminPromptDiffSide {
  id: number;
  session_id: string;
  variant: AdminPromptVariant;
  content_chars: number;
}

/** 段级 diff（`prompt_audit.diff_sections` 按 `key` 对齐，只给 key 与字数变化）。 */
export interface AdminPromptDiffSection {
  key: string;
  /** `missing` = 有一侧没有这段。 */
  status: "same" | "changed" | "missing";
  /** 右轮字数 − 左轮字数。 */
  chars_delta: number;
}

export interface AdminPromptDiff {
  left: AdminPromptDiffSide;
  right: AdminPromptDiffSide;
  sections: AdminPromptDiffSection[];
  /** `difflib.unified_diff` 文本；超 200KB 时后端截断并置 `truncated`。 */
  diff: string;
  truncated: boolean;
}

export function listAdminAgentPrompts(
  agentId: AgentId,
  params: AdminPromptListParams = {}
) {
  return adminRequest<{
    items: AdminPromptRun[];
    count: number;
    pagination: PaginationMeta;
    /** 该 agent 的 listener 上报能力：空态据此区分「老 listener」与「本轮没跑」。 */
    listener: AdminPromptListener;
  }>("GET", `/admin/agents/${agentId}/prompts?${promptListSearch(params)}`);
}

export function getAdminPrompt(promptId: number) {
  return adminRequest<AdminPromptDetail>("GET", `/admin/prompts/${promptId}`);
}

export function getAdminPromptDiff(left: number, right: number) {
  return adminRequest<AdminPromptDiff>(
    "GET",
    `/admin/prompts/diff?left=${left}&right=${right}`
  );
}

/* ---------------- 上下文管理（按 CLI 会话，/admin/agents/{id}/context-sessions） ---------------- */

/**
 * 会话头的 token 汇总（`context_audit.session_item`）。
 *
 * `total` / `delta` 是**最新一轮**的上下文总量与本会话增量，不是求和；`samples` 是
 * 有多少轮报了 token。任何一项为 `null` 都表示没上报，页面显示 `—` 而不是 0。
 */
/** 实测 Token 分项；input 不含缓存，未上报显示空值。 */
export interface ContextTokenUsage {
  input?: number | null;
  output?: number | null;
  cache_read?: number | null;
  cache_write?: number | null;
  measured?: boolean | null;
  measured_runs?: number;
}

export interface AdminContextTokenSummary {
  total: number | null;
  delta: number | null;
  samples: number;
}

/** 每个列表行对应一个已上报的 CLI 会话。 */
export interface AdminContextSessionItem {
  context_session_id: string | null;
  /** 游标与详情路由使用完整会话键。 */
  session_key: string;
  /** listener 是否已上报 CLI 会话 id。 */
  reported: boolean;
  cli: string;
  transport: string;
  listener_version: string;
  turns: number;
  prompt_rows: number;
  /** 注入计数：真正新开的会话轮数（`used && variant === "full"`）。 */
  full_used: number;
  /** 注入计数：续用接上的轮数（`used && variant === "resume"`）。 */
  resume_used: number;
  /** 生成了全量但没被选中的轮数，**不算进注入次数**。 */
  unused_full: number;
  first_at: string | null;
  last_at: string | null;
  duration_seconds: number | null;
  tokens: AdminContextTokenSummary;
  usage?: ContextTokenUsage;
  /** 唤醒来源 → 轮数（键是原始 `origin`）。 */
  origins: Record<string, number>;
  load_failed: number;
  /** 最近一次「新会话」的判定原文；本会话全是续用时为 `null`。 */
  last_verdict: string | null;
  /** 最近一轮实际会话动作：`new` / `resumed`；旧记录未上报为 `null`。 */
  last_session_action?: "new" | "resumed" | null;
  /** 最近一轮传输层握手声明的恢复能力；未上报为 `null`（未知）。 */
  resume_supported?: boolean | null;
  /** 最近一轮实际恢复方式；未知为空串/`null`。 */
  resume_method?: string | null;
}

export interface AdminContextSessionPage {
  items: AdminContextSessionItem[];
  next_cursor: string | null;
  has_more: boolean;
  total: number;
  limit: number;
}

/** 一轮里某条 prompt 的摘要（`context_audit._variant_brief`）。 */
export interface AdminContextVariantBrief {
  prompt_id: number | null;
  variant: AdminPromptVariant | string;
  attempt: number;
  used: boolean;
  content_chars: number;
  truncated: boolean;
  system_channel: AdminPromptSystemChannel | null;
  system_chars: number | null;
}

/** 会话详情里的一轮（最近一轮在前）。 */
export interface AdminRepeatedTool {
  name: string;
  count: number;
}

export interface AdminContextTurn {
  run_id: number | null;
  session_id: string;
  batch_id: string;
  at: string | null;
  origin: string;
  access: string;
  state: string | null;
  outcome: string | null;
  failure_reason: string | null;
  started_at: string | null;
  ended_at: string | null;
  /** 这一轮**实际发送**的那条；`null` = 尚无发送记录。 */
  used: AdminContextVariantBrief | null;
  /** 本轮生成过的全部变体（含未发送的备选）。 */
  variants: AdminContextVariantBrief[];
  unused_full: number;
  verdict: string | null;
  total_tokens: number | null;
  usage?: ContextTokenUsage | null;
  load_failed: boolean;
  /** 本轮软配置指纹（brief/style/订阅等变一次换一个版本，不触发重建）。 */
  config_version?: string;
  /** 本轮续用/重建判定：reason 非空 = 换会话原因；rotate_reason = 轮换原因。 */
  session_decision?: { reason?: string; rotate_reason?: string; reuse_hit?: boolean };
  /** 本轮实际会话动作（new/resumed）；未上报为 `null`。 */
  session_action?: "new" | "resumed" | null;
  /** 本轮传输层握手声明的恢复能力与方式；未上报为 `null`/空串。 */
  resume_supported?: boolean | null;
  resume_method?: string | null;
  tool_calls: number | null;
  /** 同轮同名工具调用 > 1 次的项（按次数降序）。 */
  repeated_tools?: AdminRepeatedTool[];
}

export interface AdminContextSessionDetail {
  session: AdminContextSessionItem;
  /** 有效会话策略与最近一次换会话原因（listener 上报，不含私聊正文）。 */
  session_policy?: SessionPolicyResult | null;
  turns: AdminContextTurn[];
  turns_total: number;
}

/**
 * 正文里的一段（`context_audit.prompt_context`）。区间是半开 `[start, end)`。
 *
 * 不拉正文时只有 `key/title/source/chars/segment`，`start`/`end` 为 `null`——
 * 页面在拿到正文前不要用它做切片。
 */
export interface AdminContextSection {
  key: string;
  title: string;
  source: string;
  start: number | null;
  end: number | null;
  chars: number;
  truncated: boolean;
  /** 静态段（你是谁 / 工具 / 收尾）还是动态段。 */
  segment: "static" | "dynamic";
  /** 去重后的短锚点段（配置未变/清单未变），不是完整内容。 */
  anchor?: boolean;
  text?: string;
}

export interface AdminContextSegmentTotals {
  static_chars: number;
  dynamic_chars: number;
  static_sections: number;
  dynamic_sections: number;
}

/**
 * 单轮上下文里的一条 prompt。
 *
 * 与 `AdminPromptRun` 的差别：多了 `sent`（= 行上的 `used`）、`sections`、`segment_totals`，
 * 且 `content` 只在 `include=content` 时有。列表里的 `content_chars` 是**上报时的字数**。
 */
export interface AdminContextPrompt extends AdminPromptRun {
  sent: boolean;
  sections: AdminContextSection[];
  segment_totals: AdminContextSegmentTotals;
  content?: string;
  content_truncated?: boolean;
}

/** 一条消息（user / assistant）。`content` 是预览，`truncated` 表示超了预览上限。 */
export interface AdminContextMessage {
  id: number | null;
  role: string;
  chars: number;
  content: string;
  truncated: boolean;
  created_at: string | null;
  recalled: boolean;
  recalled_reason: string | null;
  meta?: Record<string, unknown>;
  meta_keys?: string[];
}

export interface AdminContextToolResult {
  status: string;
  chars: number;
  content: string;
  truncated: boolean;
  bytes: number | null;
  /** 有调用没结果：`true` 时不要显示「空结果」。 */
  unreported: boolean;
}

/** 一次工具调用 + 结果（按 `call_id` 配对；缺一半也保留）。 */
export interface AdminContextToolPair {
  call_id: string;
  name: string;
  title: string;
  provider: string;
  status: string;
  input: unknown;
  input_truncated: boolean;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  result: AdminContextToolResult | null;
  events: number;
}

export interface AdminContextRunInfo {
  id: number | null;
  agent_id: AgentId | null;
  session_id: string;
  state: string | null;
  outcome: string | null;
  failure_reason: string | null;
  origin: string | null;
  access: string | null;
  started_at: string | null;
  ended_at: string | null;
  tokens: ContextTokenUsage & Record<string, number | string | boolean | null>;
}

export interface AdminContextRunContext {
  run: AdminContextRunInfo | null;
  batch_ids: string[];
  /** 实际发送的 prompt（`used=true`）。正常情况下只有一条。 */
  sent: AdminContextPrompt[];
  /** 未发送的备选（`used=false`）。页面必须明确标「未发送」。 */
  alternates: AdminContextPrompt[];
  messages: { user: AdminContextMessage[]; assistant: AdminContextMessage[] };
  tools: {
    items: AdminContextToolPair[];
    pagination: PaginationMeta;
    count: number;
    truncated: boolean;
    complete: boolean;
    page_note: string;
  };
  events: { count: number; by_kind: Record<string, number> };
  /** 同轮同名工具调用 > 1 次的项（按次数降序）。 */
  repeated_tools?: AdminRepeatedTool[];
  include_content: boolean;
  /** 「这轮为什么没东西看」的后端原文（无 used / 无分段 / 无 user 消息）。 */
  gap: string | null;
}

/** 原始事件（`context_audit.event_item`）。`content` 只在 `include=content` 时非空。 */
export interface AdminContextEvent {
  id: number | null;
  batch_id: string | null;
  sequence: number | null;
  kind: string;
  at: string | null;
  call_id: string | null;
  name: string | null;
  title: string | null;
  status: string | null;
  chars: number;
  content: string;
  content_truncated: boolean;
  payload: Record<string, unknown>;
}

export interface AdminContextEventPage {
  items: AdminContextEvent[];
  next_cursor: number | null;
  has_more: boolean;
  total: number;
  limit: number;
}

/** 会话列表：游标分页（`cursor` + `limit`），不是 `page`/`page_size`。 */
export function listAdminContextSessions(
  agentId: AgentId,
  params: ContextSessionListParams = {}
) {
  return adminRequest<AdminContextSessionPage>(
    "GET",
    `/admin/agents/${agentId}/context-sessions?${contextSessionSearch(params)}`
  );
}

export function getAdminContextSession(agentId: AgentId, sessionKey: string) {
  return adminRequest<AdminContextSessionDetail>(
    "GET",
    `/admin/agents/${agentId}/context-sessions/${encodeURIComponent(sessionKey)}`
  );
}

/**
 * 单轮上下文。**默认不拉正文**（`content` / `sections[].text` / 工具结果正文都为空），
 * 只有用户点开正文时才传 `include: "content"`——一份 prompt 可能几十 KB。
 */
export function getAdminRunContext(
  runId: number,
  params: { include?: "content"; tool_page?: number; tool_page_size?: number } = {}
) {
  const search = new URLSearchParams();
  if (params.include) search.set("include", params.include);
  if (params.tool_page != null) search.set("tool_page", String(params.tool_page));
  if (params.tool_page_size != null) {
    search.set("tool_page_size", String(params.tool_page_size));
  }
  const query = search.toString();
  return adminRequest<AdminContextRunContext>(
    "GET",
    `/admin/runs/${runId}/context${query ? `?${query}` : ""}`
  );
}

export function listAdminRunEvents(
  runId: number,
  params: {
    kind?: string;
    cursor?: number;
    limit?: number;
    include?: "content";
  } = {}
) {
  const search = new URLSearchParams();
  if (params.kind) search.set("kind", params.kind);
  if (params.cursor != null) search.set("cursor", String(params.cursor));
  if (params.limit != null) search.set("limit", String(params.limit));
  if (params.include) search.set("include", params.include);
  const query = search.toString();
  return adminRequest<AdminContextEventPage>(
    "GET",
    `/admin/runs/${runId}/events${query ? `?${query}` : ""}`
  );
}

export function getAdminContextSection(runId: number, promptId: number, sectionIndex: number) {
  return adminRequest<AdminContextSection>("GET", `/admin/runs/${runId}/prompts/${promptId}/sections/${sectionIndex}`);
}

/* ---------------- 渠道连接（/admin/channels，见 docs/design/channel-config-surface.md §9 S1） ---------------- */

export type ChannelAppSource = "env" | "database" | "none";
export type ChannelAppState = "unconfigured" | "configured" | "enabled";

export interface ChannelCredentialField {
  name: string;
  label: string;
  secret: boolean;
  required: boolean;
  present: boolean;
}

/**
 * 一个 provider 的应用状态。**没有明文凭据**：`app_id` 已掩码，`secret_hint`
 * 只是末 4 位；`has_*` 是后端按 credential_fields 生成的布尔位。
 */
export interface AdminChannelApp {
  provider: string;
  label: string;
  app_id: string | null;
  secret_hint: string | null;
  source: ChannelAppSource;
  state: ChannelAppState;
  enabled: boolean;
  configured: boolean;
  missing: string[];
  callback_path: string;
  callback_url: string;
  /** true = 当前 base URL 是内网地址，填到 IM 后台回调永远不来。 */
  callback_url_is_internal: boolean;
  capabilities: string[];
  credential_fields: ChannelCredentialField[];
  [presenceKey: `has_${string}`]: boolean;
}

export interface AdminChannelAppList {
  items: AdminChannelApp[];
  count: number;
  callback_base: string;
  callback_base_is_internal: boolean;
}

/**
 * `PUT /admin/channels/apps/{provider}` 的写体（设计 §4.2）。只传要改的字段：
 * 非密文字段缺省=保留、空串=清空；密文字段缺省或空串=保留旧密文，清空走 `clear_secrets`。
 */
export interface AdminChannelAppWriteBody {
  app_id?: string;
  corp_id?: string;
  agent_id?: string;
  app_secret?: string;
  secret?: string;
  verification_token?: string;
  encrypt_key?: string;
  encoding_aes_key?: string;
  token?: string;
  enabled?: boolean;
  callback_override?: string;
  clear_secrets?: string[];
}

/** `POST /admin/channels/apps/{provider}/test` 的结果：只换 token，不写库。 */
export interface AdminChannelAppTestResult {
  provider: string;
  ok: boolean;
  error_code: string | null;
  message: string;
  latency_ms: number | null;
}

export interface AdminChannelBinding {
  id: number;
  provider: string;
  owner_user_id: string;
  owner_username: string | null;
  external_type: string;
  external_id: string;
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

export interface AdminChannelIdentity {
  id: number;
  provider: string;
  external_user_id: string;
  external_name: string | null;
  user_id: string;
  username: string | null;
  trusted: boolean;
  source: string;
  created_at: string | null;
}

export interface AdminChannelBindingQuery {
  provider?: string;
  target_kind?: string;
  target_id?: string;
  user_id?: string;
  enabled?: boolean;
  page?: number;
  page_size?: number;
}

export interface AdminChannelIdentityQuery {
  provider?: string;
  user_id?: string;
  trusted?: boolean;
  page?: number;
  page_size?: number;
}

interface ChannelPage<T> {
  items: T[];
  pagination: { page: number; page_size: number; total: number; total_pages: number };
  count: number;
  truncated: boolean;
}

export interface AdminChannelStatus {
  providers: AdminChannelApp[];
  dispatch: {
    consumer: string;
    mounted: boolean;
    interval_seconds: number;
    batch_size: number;
  };
  counts: { bindings: number; identities: number };
  last_inbound_at: string | null;
  last_delivery_at: string | null;
  gap: string;
  as_of: string | null;
}

export function fetchAdminChannelApps() {
  return adminRequest<AdminChannelAppList>("GET", "/admin/channels/apps");
}

/** 写凭据 / 启停（只传改动字段；secret 留空=保留，不回显明文）。 */
export function updateAdminChannelApp(provider: string, body: AdminChannelAppWriteBody) {
  return adminRequest<AdminChannelApp>("PUT", `/admin/channels/apps/${provider}`, body);
}

/** 把 .env 里的凭据一次性加密入库（幂等）；之后以库为准。 */
export function importAdminChannelAppEnv(provider: string) {
  return adminRequest<AdminChannelApp>("POST", `/admin/channels/apps/${provider}/import-env`);
}

/** 拿凭据去换一次 token，验证配置是否可用（不写库）。 */
export function testAdminChannelApp(provider: string) {
  return adminRequest<AdminChannelAppTestResult>(
    "POST",
    `/admin/channels/apps/${provider}/test`
  );
}

export function fetchAdminChannelBindings(query: AdminChannelBindingQuery = {}) {
  const search = new URLSearchParams();
  if (query.provider) search.set("provider", query.provider);
  if (query.target_kind) search.set("target_kind", query.target_kind);
  if (query.target_id) search.set("target_id", query.target_id);
  if (query.user_id) search.set("user_id", query.user_id);
  if (query.enabled !== undefined) search.set("enabled", String(query.enabled));
  if (query.page != null) search.set("page", String(query.page));
  if (query.page_size != null) search.set("page_size", String(query.page_size));
  const suffix = search.toString();
  return adminRequest<ChannelPage<AdminChannelBinding>>(
    "GET",
    `/admin/channels/bindings${suffix ? `?${suffix}` : ""}`
  );
}

export function fetchAdminChannelIdentities(query: AdminChannelIdentityQuery = {}) {
  const search = new URLSearchParams();
  if (query.provider) search.set("provider", query.provider);
  if (query.user_id) search.set("user_id", query.user_id);
  if (query.trusted !== undefined) search.set("trusted", String(query.trusted));
  if (query.page != null) search.set("page", String(query.page));
  if (query.page_size != null) search.set("page_size", String(query.page_size));
  const suffix = search.toString();
  return adminRequest<ChannelPage<AdminChannelIdentity>>(
    "GET",
    `/admin/channels/identities${suffix ? `?${suffix}` : ""}`
  );
}

export function fetchAdminChannelStatus() {
  return adminRequest<AdminChannelStatus>("GET", "/admin/channels/status");
}

/** 身份写回显（后端 S5 `identity_write_item`）：外部 id 只有掩码。 */
export interface AdminChannelIdentityWrite {
  id: number;
  provider: string;
  external_user_id_masked: string;
  display_name: string | null;
  trusted: boolean;
  source: string;
  user_id: string;
  username: string | null;
  created_at: string | null;
}

export function updateAdminChannelIdentity(
  id: number,
  patch: { trusted?: boolean; display_name?: string | null }
) {
  return adminRequest<{ identity: AdminChannelIdentityWrite }>(
    "PATCH",
    `/admin/channels/identities/${id}`,
    patch
  );
}

export function deleteAdminChannelIdentity(id: number) {
  return adminRequest<{ deleted: number }>("DELETE", `/admin/channels/identities/${id}`);
}

// -- 投递账本（S6a）--------------------------------------------------------

export type ChannelDeliveryStatus =
  | "produced"
  | "delivered"
  | "claimed"
  | "consumed"
  | "acked"
  | "skipped"
  | "failed";

/**
 * `event_delivery` 一行。`consumer_id` 对飞书是掩码后的 open_id/chat_id，
 * 平台内部消费者（user/room/notification）原样返回。`payload` 不下发。
 */
export interface AdminChannelDelivery {
  id: number;
  event_id: number;
  event_type: string | null;
  subject_type: string | null;
  subject_id: string | null;
  provider: string;
  consumer_kind: string;
  consumer_id: string;
  mode: string;
  status: ChannelDeliveryStatus;
  gate: string | null;
  outcome: string | null;
  attempts: number;
  max_attempts: number;
  next_attempt_at: string | null;
  external_ref: string | null;
  last_error: string | null;
  delivered_at: string | null;
  claimed_at: string | null;
  consumed_at: string | null;
  acked_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** 只有 failed / skipped 可重投。 */
  retryable: boolean;
}

export interface AdminChannelDeliveryQuery {
  provider?: string;
  status?: string;
  event_id?: number;
  page?: number;
  page_size?: number;
}

export function fetchAdminChannelDeliveries(query: AdminChannelDeliveryQuery = {}) {
  const search = new URLSearchParams();
  if (query.provider) search.set("provider", query.provider);
  if (query.status) search.set("status", query.status);
  if (query.event_id != null) search.set("event_id", String(query.event_id));
  if (query.page != null) search.set("page", String(query.page));
  if (query.page_size != null) search.set("page_size", String(query.page_size));
  const suffix = search.toString();
  return adminRequest<ChannelPage<AdminChannelDelivery>>(
    "GET",
    `/admin/channels/deliveries${suffix ? `?${suffix}` : ""}`
  );
}

/** 重投回显：只重置账本行，实际发送由 dispatcher 下一轮捡起。 */
export interface AdminChannelDeliveryRetry {
  id: number;
  event_id: number;
  provider: string;
  status: ChannelDeliveryStatus;
  attempts: number;
  retryable: boolean;
}

export function retryAdminChannelDelivery(id: number) {
  return adminRequest<AdminChannelDeliveryRetry>(
    "POST",
    `/admin/channels/deliveries/${id}/retry`
  );
}

/* ---------------- agent 渠道绑定写面（/admin/agents/{id}/channels，S3） ---------------- */

export type ChannelTargetType = "user" | "group";
export type ChannelReplyMode = "mirror" | "mention_only" | "off";

/**
 * per-agent 绑定。**外部 id 只有掩码**（`ou_1…cdef`）：后端 detail/列表都不回原文，
 * 页面不需要整段 open_id 也能确认绑的是谁。
 */
export interface AdminAgentChannelBinding {
  id: number;
  provider: string;
  target_type: ChannelTargetType;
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

export interface AdminAgentChannelProvider {
  provider: string;
  label: string;
  state: ChannelAppState;
  configured: boolean;
  enabled: boolean;
  source: ChannelAppSource;
  missing: string[];
  capabilities: string[];
}

export interface AdminAgentChannelIdentity {
  provider: string;
  external_user_id_masked: string;
  display_name: string | null;
  trusted: boolean;
}

export interface AdminAgentChannels {
  agent_id: string;
  bindings: AdminAgentChannelBinding[];
  /** S4 起与 owner 面同源（只读；写入口在配对码 S5）。 */
  identities: AdminAgentChannelIdentity[];
  providers: AdminAgentChannelProvider[];
  reply_modes: ChannelReplyMode[];
  target_types: ChannelTargetType[];
  as_of: string | null;
}

export interface AdminAgentChannelBindingInput {
  provider: string;
  target_type: ChannelTargetType;
  target_id: string;
  reply_mode: ChannelReplyMode;
  enabled: boolean;
  external_name?: string | null;
}

export interface AdminAgentChannelBindingPatch {
  reply_mode?: ChannelReplyMode;
  notify?: boolean;
  enabled?: boolean;
  external_name?: string | null;
}

export function fetchAdminAgentChannels(agentId: string) {
  return adminRequest<AdminAgentChannels>("GET", `/admin/agents/${agentId}/channels`);
}

export function createAdminAgentChannelBinding(
  agentId: string,
  input: AdminAgentChannelBindingInput
) {
  return adminRequest<{ binding: AdminAgentChannelBinding; deactivated_bindings: number }>(
    "POST",
    `/admin/agents/${agentId}/channels/bindings`,
    input
  );
}

export function updateAdminAgentChannelBinding(
  agentId: string,
  bindingId: number,
  patch: AdminAgentChannelBindingPatch
) {
  return adminRequest<{ binding: AdminAgentChannelBinding }>(
    "PATCH",
    `/admin/agents/${agentId}/channels/bindings/${bindingId}`,
    patch
  );
}

export function deleteAdminAgentChannelBinding(agentId: string, bindingId: number) {
  return adminRequest<{ binding: AdminAgentChannelBinding }>(
    "DELETE",
    `/admin/agents/${agentId}/channels/bindings/${bindingId}`
  );
}

// ------------------------------------------------------------ agent 产出 / 任务板（只读）
//
// 后台这两个视角是「看别人干了什么」，不做归属校验、不带写入口；数据源与用户侧
// 同一套用例，只是换了 admin 鉴权与 `/admin` 前缀。类型直接复用领域 payload，
// 避免 admin 再维护一份会漂移的影子接口。

/** 任一 agent 的产出索引（不含正文，带 160 字摘要）。 */
export function fetchAdminAgentOutputs(
  agentId: string,
  query: { kind?: OutputKind; q?: string; limit?: number } = {}
) {
  const search = new URLSearchParams();
  if (query.kind) search.set("kind", query.kind);
  if (query.q) search.set("q", query.q);
  if (query.limit != null) search.set("limit", String(query.limit));
  const suffix = search.toString();
  return adminRequest<{ fact: AgentOutputsFact | null; gap: string | null }>(
    "GET",
    `/admin/agents/${agentId}/outputs${suffix ? `?${suffix}` : ""}`
  );
}

/** 产出详情（带正文）。纯数字 slug 由后端按 id 取。 */
export function fetchAdminAgentOutput(agentId: string, slug: string) {
  return adminRequest<{ fact: AgentOutputDetail | null; gap: string | null }>(
    "GET",
    `/admin/agents/${agentId}/outputs/${encodeURIComponent(slug)}`
  );
}

export interface AdminAgentTaskBoard {
  items: AgentTaskItem[];
  count: number;
  total: number;
  status: string | null;
  pagination?: PaginationMeta;
}

/** 跨 agent 派活与回执（全平台一张板，按创建时间倒序）。 */
export function listAdminAgentTasks(query: {
  status?: string;
  q?: string;
  page?: number;
  page_size?: number;
} = {}) {
  const search = new URLSearchParams();
  if (query.status) search.set("status", query.status);
  if (query.q) search.set("q", query.q);
  if (query.page != null) search.set("page", String(query.page));
  if (query.page_size != null) search.set("page_size", String(query.page_size));
  const suffix = search.toString();
  return adminRequest<{ fact: AdminAgentTaskBoard | null; gap: string | null }>(
    "GET",
    `/admin/agent-tasks${suffix ? `?${suffix}` : ""}`
  );
}

/* ---------------- 采集缺口（/admin/datasources/gaps） ---------------- */

/**
 * 一条未解决的采集缺口（`market_data_gap` 一行）。
 * 时间字段后端已转北京时间 ISO；`source` 为空表示所有候选源都失败。
 */
export interface AdminSourceGap {
  trade_date: string;
  data_point: string;
  code: string;
  source: string;
  error_type: string;
  attempts: number;
  first_seen_at: string;
  last_seen_at: string;
}

export interface AdminSourceGapReport {
  /** 统计窗口的截止日（今天）。 */
  trade_date: string;
  count: number;
  as_of: string;
  gaps: AdminSourceGap[];
}

/** 近 7 个自然日内未解决的采集缺口；成功采集后由后端 resolve，这里自然消失。 */
export function getAdminDatasourceGaps(dataPoint?: string) {
  const suffix = dataPoint
    ? `?data_point=${encodeURIComponent(dataPoint)}`
    : "";
  return adminRequest<AdminSourceGapReport>(
    "GET",
    `/admin/datasources/gaps${suffix}`
  );
}

/* ---------------- 提示词注入（按会话，/admin/agents/{id}/prompt-sessions） ---------------- */

/** 这一轮上报的快照事实；`reported=false` 表示老 listener 没上报，不是「没发提示词」。 */
export interface AdminPromptSessionPrompt {
  reported: boolean;
  count: number;
  variants: string[];
  /** 没有快照时后端给空串（不是 null）。 */
  used_variant: string;
  prompt_id: number | null;
  has_sections: boolean;
  truncated: boolean;
  listener_version: string;
}

/** 会话期间的 `/new` `/resume` 记录（来自审计，command 是原始命令行）。 */
export interface AdminPromptSessionCommand {
  action: string;
  command: string;
  arg: string;
  at: string;
}

/** 一行 = 一次 CLI 唤起（run），不是一轮对话。 */
export interface AdminPromptSessionRow {
  run_id: number;
  session_id: string;
  origin: string;
  access: string;
  state: string;
  outcome: string | null;
  failure_reason: string | null;
  started_at: string;
  ended_at: string | null;
  prompt: AdminPromptSessionPrompt;
  /** 老 listener 没上报会话前缀时为 null，不猜。 */
  reuse_hit: boolean | null;
  new_session: boolean | null;
  commands: AdminPromptSessionCommand[];
}

export interface AdminPromptSessionListParams {
  page?: number;
  page_size?: number;
  from?: string;
  to?: string;
}

export function listAdminPromptSessions(
  agentId: AgentId,
  params: AdminPromptSessionListParams = {}
) {
  const search = new URLSearchParams();
  search.set("page", String(params.page ?? 1));
  search.set("page_size", String(params.page_size ?? 20));
  if (params.from) search.set("from", params.from);
  if (params.to) search.set("to", params.to);
  return adminRequest<{
    items: AdminPromptSessionRow[];
    listener: AdminPromptListener;
    pagination: PaginationMeta;
  }>("GET", `/admin/agents/${agentId}/prompt-sessions?${search.toString()}`);
}

// ---------------------------------------------------------------------------
// 风格评估（自主成长 Phase 3，只读；不指导下单）
// ---------------------------------------------------------------------------

export interface AdminStyleDeclared {
  declared?: boolean;
  labels?: string[];
  keywords?: string[];
  raw_labels?: string[];
  source?: string | null;
}

export interface AdminStyleMentorProfile {
  id: number;
  seat_code: string | null;
  seat_name: string | null;
  mentor_alias: string | null;
  style_tags: string[];
  source: string;
  confidence: number;
  coverage_start: string | null;
  coverage_end: string | null;
  version: number;
  notes: string | null;
}

export interface AdminStyleMentor {
  alias: string | null;
  similarity: number | null;
  status: string;
  note: string | null;
  profile: AdminStyleMentorProfile | null;
  identifiers?: unknown;
}

export interface AdminStyleHistoryRow {
  trade_date: string;
  window_days: number;
  sample_size: number;
  confidence: number;
  evaluation_status: string;
  self_consistency: number | null;
  stability: number | null;
  differentiation: number | null;
  mentor_similarity: number | null;
  similarity_status: string;
  computed_at: string | null;
}

export interface AdminAgentStyleReport {
  id?: number;
  agent_id: string;
  agent_name?: string;
  role?: string;
  mode: string;
  mode_source?: string | null;
  declared_style: AdminStyleDeclared;
  evaluation_status: string;
  sample_size: number;
  confidence: number;
  window_days: number | null;
  trade_date: string | null;
  window_start: string | null;
  window_end: string | null;
  metrics: Record<string, unknown>;
  self_consistency: number | null;
  stability: number | null;
  differentiation: number | null;
  mentor: AdminStyleMentor;
  mentor_benchmark?: Record<string, unknown>;
  notes: string[];
  computed_at: string | null;
  history: AdminStyleHistoryRow[];
}

export interface AdminStyleOverview {
  trade_date: string | null;
  total: number;
  items: {
    agent_id: string;
    agent_name: string | null;
    mode: string;
    evaluation_status: string;
    sample_size: number;
    confidence: number;
    similarity_status: string;
    mentor_similarity: number | null;
    mentor_alias: string | null;
  }[];
  distributions: Record<string, unknown>;
}

export function getAdminAgentStyleReport(agentId: AgentId, historyLimit = 10) {
  return adminRequest<AdminAgentStyleReport>(
    "GET",
    `/admin/agents/${agentId}/style-report?history_limit=${historyLimit}`
  );
}

export function getAdminStyleEvaluationOverview(tradeDate?: string) {
  const query = tradeDate ? `?trade_date=${encodeURIComponent(tradeDate)}` : "";
  return adminRequest<AdminStyleOverview>(
    "GET",
    `/admin/style/evaluation-overview${query}`
  );
}

export function runAdminStyleEvaluation(body: {
  trade_date?: string | null;
  agent_id?: string | null;
  window_days?: number;
}) {
  return adminRequest<{
    trade_date: string;
    window_start: string;
    window_end: string;
    window_days: number;
    computed: number;
    agents: Record<string, unknown>[];
  }>("POST", "/admin/style-evaluation/run", body);
}
