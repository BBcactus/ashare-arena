/**
 * admin-v2 Query Key 工厂（设计文档 §5.2）。
 *
 * - key 根固定 `"admin-v2"`，与旧 admin 的 `["admin", ...]` 缓存空间隔离；
 * - 每个 resource 一个命名空间，`all()` 返回前缀 key，`invalidateQueries` 默认前缀匹配；
 * - filter 对象进 key 前先规范化（去掉 undefined / null / 空串 / 空数组，键按字典序排序），
 *   避免 `{}` 与 `{ status: undefined }` 命中两份缓存。
 *
 * 页面 PR 只追加自己的命名空间，不改已有 key 结构。
 */

export const ADMIN_V2_QUERY_ROOT = "admin-v2";

export type QueryFilterScalar = string | number | boolean | null | undefined;
export type QueryFilterValue = QueryFilterScalar | readonly QueryFilterScalar[];
export type QueryFilter = Readonly<Record<string, QueryFilterValue>>;
export type NormalizedQueryFilter = Readonly<
  Record<string, string | number | boolean | readonly (string | number | boolean)[]>
>;

function isQueryFilterEmpty(value: QueryFilterValue): boolean {
  if (value === undefined || value === null) return true;
  if (typeof value === "string") return value.trim() === "";
  if (Array.isArray(value)) {
    return value.length === 0 || value.every((item) => isQueryFilterEmpty(item));
  }
  return false;
}

function normalizeFilterValue(
  value: QueryFilterValue,
): string | number | boolean | readonly (string | number | boolean)[] {
  if (Array.isArray(value)) {
    return value.filter(
      (item): item is string | number | boolean => !isQueryFilterEmpty(item),
    );
  }
  return value as string | number | boolean;
}

/**
 * 规范化 filter：去掉空值（含纯空白字符串、空数组），键按字典序排序。
 * `undefined` / `null` → `{}`，保证 `qk.xxx.list()` 与 `qk.xxx.list({})` 同 key。
 */
export function normalizeQueryFilter(
  filter?: QueryFilter | null,
): NormalizedQueryFilter {
  if (!filter) return {};
  const entries = Object.keys(filter)
    .sort()
    .filter((key) => !isQueryFilterEmpty(filter[key] ?? undefined))
    .map((key) => [key, normalizeFilterValue(filter[key] ?? undefined)] as const);
  return Object.fromEntries(entries);
}

export interface AccountsListFilter extends QueryFilter {
  readonly keyword?: string;
  readonly status?: string;
  readonly includeArchived?: boolean;
  readonly ownerId?: string;
  readonly agentId?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface AgentsListFilter extends QueryFilter {
  readonly keyword?: string;
  readonly status?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

/** Agent 产出 tab 列表筛选（T2.7）。 */
export interface AgentOutputsListFilter extends QueryFilter {
  readonly kind?: string;
  readonly q?: string;
}

/** Agent 自主活动时间线筛选（T2.7）。 */
export interface AgentAutonomyListFilter extends QueryFilter {
  readonly category?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

/** Agent 上下文 CLI 会话列表筛选（T2.8）：游标分页 + 时间/CLI/传输。 */
export interface AgentContextSessionsFilter extends QueryFilter {
  readonly from?: string;
  readonly to?: string;
  readonly cli?: string;
  readonly transport?: string;
  readonly cursor?: string;
  readonly limit?: number;
}

/** Agent 提示词注入会话列表筛选（T2.8）。 */
export interface AgentPromptSessionsFilter extends QueryFilter {
  readonly page?: number;
  readonly pageSize?: number;
  readonly from?: string;
  readonly to?: string;
}

export interface ContestsListFilter extends QueryFilter {
  readonly status?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface LeaderboardListFilter extends QueryFilter {
  readonly contestId?: number | string;
  readonly page?: number;
  readonly pageSize?: number;
  readonly view?: string;
}

export interface UsersListFilter extends QueryFilter {
  readonly keyword?: string;
  readonly status?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface AuditListFilter extends QueryFilter {
  readonly action?: string;
  /** 来源类型（`actor_type`，owner|agent|system|admin）。 */
  readonly actorType?: string;
  /** 结果（result，success|rejected|failed）。 */
  readonly result?: string;
  readonly actor?: string;
  readonly target?: string;
  readonly keyword?: string;
  readonly traceId?: string;
  readonly from?: string;
  readonly to?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface EventsListFilter extends QueryFilter {
  readonly type?: string;
  readonly severity?: string;
  readonly keyword?: string;
  /** Agent UUID（合法时才进请求；进 key 防止换 Agent 命中旧缓存）。 */
  readonly agent?: string;
  readonly traceId?: string;
  readonly dedupeKey?: string;
  readonly from?: string;
  readonly to?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface AgentTasksListFilter extends QueryFilter {
  readonly status?: string;
  readonly keyword?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface PageFilter extends QueryFilter {
  readonly page?: number;
  readonly pageSize?: number;
}

/** 渠道连接页 · 投递列表筛选（T3.2 追加：渠道 / 状态 + 分页）。 */
export interface ChannelDeliveriesListFilter extends PageFilter {
  readonly provider?: string;
  readonly status?: string;
}

export const qk = {
  overview: () => [ADMIN_V2_QUERY_ROOT, "overview"] as const,
  /**
   * 运行总览的按来源查询 key（T1.1 追加）。
   * 挂在 `qk.overview()` 前缀下：失效 `qk.overview()` 会连带失效全部来源；
   * 每个来源独立一条缓存，失败互不拖垮（卡级降级）。
   */
  overviewSources: {
    all: () => [ADMIN_V2_QUERY_ROOT, "overview", "source"] as const,
    source: (source: string) =>
      [ADMIN_V2_QUERY_ROOT, "overview", "source", source] as const,
  },

  accounts: {
    all: () => [ADMIN_V2_QUERY_ROOT, "accounts"] as const,
    list: (filter?: AccountsListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "list", normalizeQueryFilter(filter)] as const,
    detail: (id: string) => [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id] as const,
    positions: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "positions", normalizeQueryFilter(filter)] as const,
    orders: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "orders", normalizeQueryFilter(filter)] as const,
    trades: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "trades", normalizeQueryFilter(filter)] as const,
    triggers: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "triggers", normalizeQueryFilter(filter)] as const,
    ledger: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "ledger", normalizeQueryFilter(filter)] as const,
    rules: (id: string) => [ADMIN_V2_QUERY_ROOT, "accounts", "detail", id, "rules"] as const,
    /** 账户页归属人下拉（T2.1 追加）：`GET /admin/principals`，独立于列表缓存。 */
    principals: () => [ADMIN_V2_QUERY_ROOT, "accounts", "principals"] as const,
  },

  agents: {
    all: () => [ADMIN_V2_QUERY_ROOT, "agents"] as const,
    list: (filter?: AgentsListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "list", normalizeQueryFilter(filter)] as const,
    detail: (id: string) => [ADMIN_V2_QUERY_ROOT, "agents", "detail", id] as const,
    /** 某 tab 的前缀 key（不含分页参数），失效整张 tab 时用它。 */
    tabPrefix: (id: string, tab: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, tab] as const,
    tab: (id: string, tab: string, p?: string | number | null) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, tab, p ?? null] as const,
    runs: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "runs", normalizeQueryFilter(filter)] as const,
    audit: (id: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "audit", normalizeQueryFilter(filter)] as const,
    apiKeys: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "api-keys"] as const,
    subscriptions: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "subscriptions"] as const,
    /** 工具目录与交易开关（T2.7）。 */
    tools: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "tools"] as const,
    /** 渠道绑定（T2.7）。 */
    channels: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "channels"] as const,
    /** 产出列表（T2.7）；`subscriptions` 键沿用上方已有项。 */
    outputs: (id: string, filter?: AgentOutputsListFilter) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "agents",
        "detail",
        id,
        "outputs",
        normalizeQueryFilter(filter),
      ] as const,
    /** 产出详情（T2.7）。 */
    output: (id: string, slug: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "output", slug] as const,
    /** 跨轮承诺（T2.7）。 */
    commitments: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "commitments"] as const,
    /** 风格评估（Phase 3，只读）。 */
    style: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "style"] as const,
    /** 自主活动时间线（T2.7）。 */
    autonomy: (id: string, filter?: AgentAutonomyListFilter) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "agents",
        "detail",
        id,
        "autonomy",
        normalizeQueryFilter(filter),
      ] as const,
    /** 成本（T2.8）：`getAdminAgentCost`；前缀归 `tabPrefix(id, "cost")`。 */
    cost: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "cost"] as const,
    /** 上下文 CLI 会话列表（T2.8）；游标分页，归 `tabPrefix(id, "context")`。 */
    contextSessions: (id: string, filter?: AgentContextSessionsFilter) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "agents",
        "detail",
        id,
        "context",
        "sessions",
        normalizeQueryFilter(filter),
      ] as const,
    /** 上下文 listener 探针（T2.8）：区分老 listener 与无记录。 */
    contextProbe: (id: string) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "agents",
        "detail",
        id,
        "context",
        "listener-probe",
      ] as const,
    /** 提示词注入会话列表（T2.8）；归 `tabPrefix(id, "context")`。 */
    promptSessions: (id: string, filter?: AgentPromptSessionsFilter) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "agents",
        "detail",
        id,
        "context",
        "prompt-sessions",
        normalizeQueryFilter(filter),
      ] as const,
    /** 记忆总览（T2.8）：`getAdminAgentMemory`；前缀归 `tabPrefix(id, "memory")`。 */
    memory: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "memory"] as const,
    /** 会话摘要健康（T2.8）：`getAdminAgentSessionDigests`。 */
    memoryDigests: (id: string) =>
      [ADMIN_V2_QUERY_ROOT, "agents", "detail", id, "memory", "digests"] as const,
  },

  contests: {
    all: () => [ADMIN_V2_QUERY_ROOT, "contests"] as const,
    list: (filter?: ContestsListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "contests", "list", normalizeQueryFilter(filter)] as const,
    detail: (id: number | string) => [ADMIN_V2_QUERY_ROOT, "contests", "detail", id] as const,
    entries: (id: number | string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "contests", "detail", id, "entries", normalizeQueryFilter(filter)] as const,
    /** 比赛的提示词正文与可编辑状态（T2.3）。 */
    prompt: (id: number | string) =>
      [ADMIN_V2_QUERY_ROOT, "contests", "detail", id, "prompt"] as const,
    /** 比赛通知下发状态（T2.3）。 */
    announcements: (id: number | string) =>
      [ADMIN_V2_QUERY_ROOT, "contests", "detail", id, "announcements"] as const,
    /** 提示词模板列表（T2.3）。 */
    promptPresets: () => [ADMIN_V2_QUERY_ROOT, "contests", "prompt-presets"] as const,
    /** 赛制账号规则可选项（板块/默认值/禁买预设，T2.3）。 */
    accountRuleOptions: () =>
      [ADMIN_V2_QUERY_ROOT, "contests", "account-rule-options"] as const,
    /** 养蛊生态最近快照（Phase 4）。 */
    ecosystem: (id: number | string) =>
      [ADMIN_V2_QUERY_ROOT, "contests", "detail", id, "ecosystem"] as const,
  },

  leaderboard: {
    all: () => [ADMIN_V2_QUERY_ROOT, "leaderboard"] as const,
    list: (filter?: LeaderboardListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "leaderboard", "list", normalizeQueryFilter(filter)] as const,
    history: (filter?: LeaderboardListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "leaderboard", "history", normalizeQueryFilter(filter)] as const,
  },

  capital: {
    all: () => [ADMIN_V2_QUERY_ROOT, "capital"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "capital", "list", normalizeQueryFilter(filter)] as const,
  },

  users: {
    all: () => [ADMIN_V2_QUERY_ROOT, "users"] as const,
    list: (filter?: UsersListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "users", "list", normalizeQueryFilter(filter)] as const,
    detail: (id: string) => [ADMIN_V2_QUERY_ROOT, "users", "detail", id] as const,
  },

  config: {
    all: () => [ADMIN_V2_QUERY_ROOT, "config"] as const,
    list: (group?: string) =>
      [ADMIN_V2_QUERY_ROOT, "config", "list", group ?? null] as const,
    history: (key: string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "config", "history", key, normalizeQueryFilter(filter)] as const,
  },

  risk: {
    all: () => [ADMIN_V2_QUERY_ROOT, "risk"] as const,
    status: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "risk", "status", normalizeQueryFilter(filter)] as const,
    breakers: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "risk", "breakers", normalizeQueryFilter(filter)] as const,
  },

  datasources: {
    all: () => [ADMIN_V2_QUERY_ROOT, "datasources"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "datasources", "list", normalizeQueryFilter(filter)] as const,
    health: () => [ADMIN_V2_QUERY_ROOT, "datasources", "health"] as const,
    routing: () => [ADMIN_V2_QUERY_ROOT, "datasources", "routing"] as const,
    sources: () => [ADMIN_V2_QUERY_ROOT, "datasources", "sources"] as const,
  },

  dataHealth: {
    all: () => [ADMIN_V2_QUERY_ROOT, "data-health"] as const,
    overview: () => [ADMIN_V2_QUERY_ROOT, "data-health", "overview"] as const,
    tables: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "data-health", "tables", normalizeQueryFilter(filter)] as const,
    gaps: () => [ADMIN_V2_QUERY_ROOT, "data-health", "gaps"] as const,
  },

  /** 策略管理（T2.9 追加）：角色列表 / 打法列表 / 打法详情（列表不含 template）。 */
  strategy: {
    all: () => [ADMIN_V2_QUERY_ROOT, "strategy"] as const,
    roles: () => [ADMIN_V2_QUERY_ROOT, "strategy", "roles"] as const,
    playbooks: () => [ADMIN_V2_QUERY_ROOT, "strategy", "playbooks"] as const,
    playbook: (key: string) =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "playbooks", "detail", key] as const,
    journal: () => [ADMIN_V2_QUERY_ROOT, "strategy", "journal"] as const,
    journalStats: () =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "journal", "stats"] as const,
    journalDetail: (journalId: number) =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "journal", "detail", journalId] as const,
    trialBudgets: () =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "trial-budgets"] as const,
    trialBudgetDetail: (budgetId: number) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "strategy",
        "trial-budgets",
        "detail",
        budgetId,
      ] as const,
    rules: () => [ADMIN_V2_QUERY_ROOT, "strategy", "rules"] as const,
    ruleDetail: (ruleId: number) =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "rules", "detail", ruleId] as const,
    ruleSwitches: () =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "rules", "account-switches"] as const,
    ruleHealth: () =>
      [ADMIN_V2_QUERY_ROOT, "strategy", "rules", "health"] as const,
  },

  tasks: {
    all: () => [ADMIN_V2_QUERY_ROOT, "tasks"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "tasks", "list", normalizeQueryFilter(filter)] as const,
    history: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "tasks", "history", normalizeQueryFilter(filter)] as const,
  },

  events: {
    all: () => [ADMIN_V2_QUERY_ROOT, "events"] as const,
    list: (filter?: EventsListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "events", "list", normalizeQueryFilter(filter)] as const,
    detail: (id: number | string) => [ADMIN_V2_QUERY_ROOT, "events", "detail", id] as const,
    deliveries: (id: number | string, filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "events", "detail", id, "deliveries", normalizeQueryFilter(filter)] as const,
  },

  dlq: {
    all: () => [ADMIN_V2_QUERY_ROOT, "dlq"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "dlq", "list", normalizeQueryFilter(filter)] as const,
  },

  subscriptions: {
    all: () => [ADMIN_V2_QUERY_ROOT, "subscriptions"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "subscriptions", "list", normalizeQueryFilter(filter)] as const,
    detail: (agentId: string) =>
      [ADMIN_V2_QUERY_ROOT, "subscriptions", "detail", agentId] as const,
  },

  audit: {
    all: () => [ADMIN_V2_QUERY_ROOT, "audit"] as const,
    list: (filter?: AuditListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "audit", "list", normalizeQueryFilter(filter)] as const,
    trace: (traceId: string) =>
      [ADMIN_V2_QUERY_ROOT, "audit", "trace", traceId] as const,
  },

  admins: {
    all: () => [ADMIN_V2_QUERY_ROOT, "admins"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "admins", "list", normalizeQueryFilter(filter)] as const,
    roles: () => [ADMIN_V2_QUERY_ROOT, "admins", "roles"] as const,
    sessions: (adminId?: string) =>
      [ADMIN_V2_QUERY_ROOT, "admins", "sessions", adminId ?? null] as const,
  },

  notifications: {
    all: () => [ADMIN_V2_QUERY_ROOT, "notifications"] as const,
    stats: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "notifications", "stats", normalizeQueryFilter(filter)] as const,
    channels: () => [ADMIN_V2_QUERY_ROOT, "notifications", "channels"] as const,
    list: (filter?: QueryFilter) =>
      [ADMIN_V2_QUERY_ROOT, "notifications", "list", normalizeQueryFilter(filter)] as const,
  },

  agentTasks: {
    all: () => [ADMIN_V2_QUERY_ROOT, "agent-tasks"] as const,
    list: (filter?: AgentTasksListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "agent-tasks", "list", normalizeQueryFilter(filter)] as const,
  },

  /**
   * 上下文会话（T3.5 追加）：会话详情、单轮上下文、原始事件、工具结果全文、
   * prompt 分段/正文/diff。均在 `admin-v2` 根下，与旧 `["admin", ...]` 缓存隔离。
   */
  contextSession: {
    all: () => [ADMIN_V2_QUERY_ROOT, "context-session"] as const,
    detail: (agentId: string, sessionKey: string) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "detail", agentId, sessionKey] as const,
    runContext: (runId: number) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "run", runId, "context"] as const,
    rawEvents: (runId: number) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "run", runId, "events", "raw"] as const,
    toolResult: (runId: number, callId: string) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "run", runId, "tool-result", callId] as const,
    promptSection: (runId: number, promptId: number, sectionIndex: number) =>
      [
        ADMIN_V2_QUERY_ROOT,
        "context-session",
        "run",
        runId,
        "prompt",
        promptId,
        "section",
        sectionIndex,
      ] as const,
    prompt: (promptId: number) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "prompt", promptId] as const,
    promptDiff: (left: number, right: number) =>
      [ADMIN_V2_QUERY_ROOT, "context-session", "prompt", "diff", left, right] as const,
  },

  /** 渠道连接页（T3.2 追加）：Provider 应用 / 投递状态 / 会话绑定 / 外部身份 / 投递记录。 */
  channels: {
    all: () => [ADMIN_V2_QUERY_ROOT, "channels"] as const,
    apps: () => [ADMIN_V2_QUERY_ROOT, "channels", "apps"] as const,
    status: () => [ADMIN_V2_QUERY_ROOT, "channels", "status"] as const,
    bindings: (filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "channels", "bindings", normalizeQueryFilter(filter)] as const,
    identities: (filter?: PageFilter) =>
      [ADMIN_V2_QUERY_ROOT, "channels", "identities", normalizeQueryFilter(filter)] as const,
    deliveries: (filter?: ChannelDeliveriesListFilter) =>
      [ADMIN_V2_QUERY_ROOT, "channels", "deliveries", normalizeQueryFilter(filter)] as const,
  },
} as const;
