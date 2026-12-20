import type {
  AdminAgentRow,
  AdminContestEntry,
  AdminCostOverview,
  AdminCostOverviewRow,
  AdminDataHealthAnomaly,
  AdminDataHealthReport,
  AdminDeadLetterPage,
  AdminEventPage,
  AdminKillSwitch,
  AdminRiskBreaker,
  AdminRiskStatus,
  AdminTask,
  AdminTaskList,
  HealthInfo,
} from "@/lib/admin-api";
import type { Contest } from "@/lib/competition-types";
import { can, type AdminPermissionPrincipal } from "../../api/permissions";
import { v2Path } from "../../paths";
import { findAdminRouteByName, type AdminRouteName } from "../../routes";

/**
 * 运行总览（T1.1）纯数据模型：不碰 React、不发请求，SSR 测试与页面共用。
 *
 * 口径抄自旧 `AdminDashboardPage.tsx`（parity 行 #1），新增项只做权限门控与计数：
 * - 每个来源独立可见：无权限的来源不查询、不渲染、不给跳转；
 * - 缺失数据用 `undefined` 表示，不折成 0（「不显示 0 假装」）；
 * - 需要关注总数 = 各类已取到问题的计数之和（见 `buildAttentionOverview`）。
 */

/** 运行总览轮询间隔（设计文档 §5.2：10s）。 */
export const OVERVIEW_POLL_INTERVAL_MS = 10_000;

/**
 * 数据健康来源的单独轮询间隔：`GET /admin/data-health` 实测约 15s（2026-12-21 本地真库），
 * 10s 轮询会请求重叠；与 T1.5 数据健康页 30s 轮询口径取更保守的 60s，手动刷新仍即时。
 */
export const OVERVIEW_DATA_HEALTH_POLL_INTERVAL_MS = 60_000;

/** 单组需要关注列表最多展示的行数（旧页面各卡也是前 6 条）。 */
export const OVERVIEW_ATTENTION_GROUP_LIMIT = 6;

/** 列表卡（最近事件 / 积压 / 消耗）最多展示的行数。 */
export const OVERVIEW_LIST_LIMIT = 6;

export const OVERVIEW_SOURCES = [
  "health",
  "agents",
  "costs",
  "contests",
  "risk",
  "dataHealth",
  "events",
  "deadLetters",
  "tasks",
] as const;

export type OverviewSource = (typeof OVERVIEW_SOURCES)[number];

/** 各来源对应后端接口所需权限点（抄自路由元数据 / backend require_admin）；health 登录即可。 */
export const OVERVIEW_SOURCE_PERMISSION: Readonly<
  Record<OverviewSource, string | undefined>
> = {
  health: undefined,
  agents: "agent:agent:read",
  costs: "agent:agent:read",
  contests: "contest:contest:read",
  risk: "risk:param:write",
  dataHealth: "config:param:read",
  events: "event:stream:read",
  deadLetters: "event:stream:read",
  tasks: "task:job:read",
};

/** 待审批报名聚合结果：报名列表与各场 `applying` 阶段的报名明细。 */
export interface ContestsOverviewData {
  readonly contests: readonly Contest[];
  /** contestId → 报名明细（仅对 `applying` 场次拉取）。 */
  readonly entriesByContest: Readonly<Record<number, readonly AdminContestEntry[]>>;
}

export interface AgentsOverviewData {
  readonly items: readonly AdminAgentRow[];
}

export interface OverviewSourceDataMap {
  health: HealthInfo;
  agents: AgentsOverviewData;
  costs: AdminCostOverview;
  contests: ContestsOverviewData;
  risk: AdminRiskStatus;
  dataHealth: AdminDataHealthReport;
  events: AdminEventPage;
  deadLetters: AdminDeadLetterPage;
  tasks: AdminTaskList;
}

export type OverviewSourceData = {
  readonly [K in OverviewSource]?: OverviewSourceDataMap[K];
};

export function canViewOverviewSource(
  principal: AdminPermissionPrincipal | null | undefined,
  source: OverviewSource,
): boolean {
  if (!principal) return false;
  return can(principal, OVERVIEW_SOURCE_PERMISSION[source]);
}

/** 当前管理员能读的来源（顺序固定，供 useQueries 组装与测试断言）。 */
export function visibleOverviewSources(
  principal: AdminPermissionPrincipal | null | undefined,
): OverviewSource[] {
  if (!principal) return [];
  return OVERVIEW_SOURCES.filter((source) => canViewOverviewSource(principal, source));
}

/** 侧栏跳转目标路由（只允许总览动线用到的页面）。 */
export type OverviewTargetRoute =
  | "agents"
  | "contests"
  | "risk"
  | "data-health"
  | "events"
  | "tasks"
  | "config"
  | "datasources";

/**
 * 生成权限门控后的 v2 内链：没有目标路由权限时返回 `undefined`（调用方不渲染链接）。
 * 跳转目标权限取自路由元数据，避免在页面里另抄一份权限表。
 */
export function overviewHref(
  principal: AdminPermissionPrincipal | null | undefined,
  routeName: OverviewTargetRoute,
  params: Record<string, string | number | boolean | null | undefined> = {},
  query?: Record<
    string,
    string | number | boolean | null | undefined | readonly (string | number | boolean)[]
  >,
  hash?: string,
): string | undefined {
  if (!principal) return undefined;
  const route = findAdminRouteByName(routeName as AdminRouteName);
  if (!route) return undefined;
  if (!can(principal, route.permission)) return undefined;
  const base = v2Path(routeName as AdminRouteName, params, query);
  return hash ? `${base}#${hash}` : base;
}

// ---------------------------------------------------------------------------
// 各来源派生（纯函数）
// ---------------------------------------------------------------------------

export interface HealthOverview {
  readonly ok: boolean;
  readonly app: string;
  readonly env: string;
  readonly time: string | null;
}

export function deriveHealthOverview(data: HealthInfo): HealthOverview {
  return {
    ok: data.ok === true,
    app: data.app,
    env: data.env,
    time: data.time || null,
  };
}

export interface AgentsOverview {
  readonly online: number;
  readonly active: number;
  readonly total: number;
  readonly pendingWakes: number;
  readonly deadEvents: number;
  /** 有积压（待处理事件或死信）的 Agent，按死信数、待处理数倒序。 */
  readonly backlog: readonly AdminAgentRow[];
}

export function deriveAgentsOverview(data: AgentsOverviewData): AgentsOverview {
  const rows = data.items ?? [];
  let online = 0;
  let active = 0;
  let pendingWakes = 0;
  let deadEvents = 0;
  const backlog: AdminAgentRow[] = [];
  for (const agent of rows) {
    if (agent.liveness === "online") online += 1;
    if (agent.status === "active") active += 1;
    const pending = Number(agent.pending_events) || 0;
    const dead = Number(agent.dead_events) || 0;
    pendingWakes += pending;
    deadEvents += dead;
    if (pending > 0 || dead > 0) backlog.push(agent);
  }
  backlog.sort(
    (a, b) =>
      (Number(b.dead_events) || 0) - (Number(a.dead_events) || 0) ||
      (Number(b.pending_events) || 0) - (Number(a.pending_events) || 0),
  );
  return { online, active, total: rows.length, pendingWakes, deadEvents, backlog };
}

export interface CostsOverview {
  readonly day: string;
  readonly billedTokens: number;
  readonly measuredTokens: number;
  readonly unmeasuredRuns: number;
  /** 今日有记账用量的 Agent，按总 token 倒序。 */
  readonly spenders: readonly AdminCostOverviewRow[];
}

export function deriveCostsOverview(data: AdminCostOverview): CostsOverview {
  const rows = data.items ?? [];
  let billedTokens = 0;
  let measuredTokens = 0;
  let unmeasuredRuns = 0;
  const spenders: AdminCostOverviewRow[] = [];
  for (const row of rows) {
    const total = Number(row.total_tokens) || 0;
    billedTokens += total;
    measuredTokens += Number(row.measured_tokens) || 0;
    unmeasuredRuns += Number(row.unmeasured_runs) || 0;
    if (total > 0) spenders.push(row);
  }
  spenders.sort((a, b) => (Number(b.total_tokens) || 0) - (Number(a.total_tokens) || 0));
  return { day: data.day, billedTokens, measuredTokens, unmeasuredRuns, spenders };
}

export interface TasksOverview {
  readonly total: number;
  readonly running: number;
  /** 最近一次执行失败（`last.state === "error"`）的任务。 */
  readonly failed: readonly AdminTask[];
}

export function deriveTasksOverview(data: AdminTaskList): TasksOverview {
  const rows = data.items ?? [];
  const failed = rows.filter((task) => task.last?.state === "error");
  const running = rows.filter((task) => task.running === true).length;
  return { total: rows.length, running, failed };
}

export interface DeadLettersOverview {
  readonly total: number;
}

export function deriveDeadLettersOverview(data: AdminDeadLetterPage): DeadLettersOverview {
  return { total: Number(data.total) || 0 };
}

export interface EventsOverview {
  readonly total: number;
  readonly items: AdminEventPage["items"];
  readonly failedDeliveries: number;
  readonly pendingDeliveries: number;
}

export function deriveEventsOverview(data: AdminEventPage): EventsOverview {
  const items = data.items ?? [];
  let failedDeliveries = 0;
  let pendingDeliveries = 0;
  for (const item of items) {
    failedDeliveries += Number(item.delivery?.failed) || 0;
    pendingDeliveries += Number(item.delivery?.pending) || 0;
  }
  return {
    total: Number(data.total) || 0,
    items,
    failedDeliveries,
    pendingDeliveries,
  };
}

export interface PendingEntriesByContest {
  readonly contest: Contest;
  readonly pending: number;
}

export interface ContestsOverview {
  readonly total: number;
  readonly running: number;
  readonly applying: number;
  /** 待审批报名总数（`applying` 场次里 `status === "pending"` 的报名）。 */
  readonly pendingTotal: number;
  readonly pendingByContest: readonly PendingEntriesByContest[];
}

export function deriveContestsOverview(data: ContestsOverviewData): ContestsOverview {
  const contests = data.contests ?? [];
  let running = 0;
  let applying = 0;
  let pendingTotal = 0;
  const pendingByContest: PendingEntriesByContest[] = [];
  for (const contest of contests) {
    if (contest.status === "running") running += 1;
    if (contest.status === "applying") applying += 1;
    const entries = data.entriesByContest?.[contest.id] ?? [];
    const pending = entries.filter((entry) => entry.status === "pending").length;
    if (pending > 0) {
      pendingByContest.push({ contest, pending });
      pendingTotal += pending;
    }
  }
  pendingByContest.sort((a, b) => b.pending - a.pending || a.contest.id - b.contest.id);
  return { total: contests.length, running, applying, pendingTotal, pendingByContest };
}

export interface RiskOverview {
  readonly killSwitch: AdminKillSwitch;
  readonly killSwitchEnabled: boolean;
  readonly activeBreakers: readonly AdminRiskBreaker[];
  readonly activeBreakersCount: number;
  /** 未解除熔断数 + 紧急停止（开启记 1）。 */
  readonly attentionCount: number;
}

export function deriveRiskOverview(data: AdminRiskStatus): RiskOverview {
  const killSwitch: AdminKillSwitch = data.kill_switch ?? {
    enabled: false,
    by: "",
    reason: "",
    since: null,
  };
  const activeBreakers = (data.breakers ?? []).filter(
    (breaker) => breaker.status === "active" || breaker.active === true,
  );
  const killSwitchEnabled = killSwitch.enabled === true;
  return {
    killSwitch,
    killSwitchEnabled,
    activeBreakers,
    activeBreakersCount: activeBreakers.length,
    attentionCount: activeBreakers.length + (killSwitchEnabled ? 1 : 0),
  };
}

export function riskBreakerKindLabel(kind: string): string {
  if (kind === "daily_loss") return "单日亏损熔断";
  if (kind === "anomaly_pause") return "异常暂停";
  return kind;
}

export interface DataHealthOverview {
  readonly warn: number;
  readonly fail: number;
  readonly issues: number;
  readonly anomalies: readonly AdminDataHealthAnomaly[];
}

export function deriveDataHealthOverview(data: AdminDataHealthReport): DataHealthOverview {
  const warn = Number(data.summary?.warn) || 0;
  const fail = Number(data.summary?.fail) || 0;
  return {
    warn,
    fail,
    issues: warn + fail,
    anomalies: data.anomalies ?? [],
  };
}

// ---------------------------------------------------------------------------
// 「需要关注」列表
// ---------------------------------------------------------------------------

export type AttentionTone = "danger" | "warning";

export interface AttentionItem {
  readonly key: string;
  readonly label: string;
  readonly detail?: string;
  readonly count: number;
  readonly tone: AttentionTone;
  /** 权限门控后的直达链接；无权限时为 undefined（不渲染链接）。 */
  readonly href?: string;
}

export interface AttentionOverview {
  readonly items: readonly AttentionItem[];
  /** 待关注总数（等于各类问题计数之和；列表截断时仍统计全部）。 */
  readonly total: number;
}

export function buildAttentionOverview(
  principal: AdminPermissionPrincipal | null | undefined,
  data: OverviewSourceData,
): AttentionOverview {
  const items: AttentionItem[] = [];
  let total = 0;

  if (data.health) {
    const health = deriveHealthOverview(data.health);
    if (!health.ok) {
      items.push({
        key: "health",
        label: "服务健康检查未通过",
        detail: `${health.app} · ${health.env}`,
        count: 1,
        tone: "danger",
        href: overviewHref(principal, "data-health"),
      });
      total += 1;
    }
  }

  if (data.risk) {
    const risk = deriveRiskOverview(data.risk);
    if (risk.killSwitchEnabled) {
      items.push({
        key: "kill-switch",
        label: "紧急停止已开启",
        detail: risk.killSwitch.reason || undefined,
        count: 1,
        tone: "danger",
        href: overviewHref(principal, "risk", {}, undefined, "circuit-breakers"),
      });
      total += 1;
    }
    if (risk.activeBreakersCount > 0) {
      const kinds = [...new Set(risk.activeBreakers.map((breaker) => riskBreakerKindLabel(breaker.kind)))].join(
        " / ",
      );
      items.push({
        key: "breakers",
        label: "未解除熔断",
        detail: kinds || undefined,
        count: risk.activeBreakersCount,
        tone: "danger",
        href: overviewHref(principal, "risk", {}, undefined, "circuit-breakers"),
      });
      total += risk.activeBreakersCount;
    }
  }

  if (data.tasks) {
    const tasks = deriveTasksOverview(data.tasks);
    const shown = tasks.failed.slice(0, OVERVIEW_ATTENTION_GROUP_LIMIT);
    for (const task of shown) {
      items.push({
        key: `task:${task.name}`,
        label: `任务失败：${task.name}`,
        detail: task.last?.error || "最近执行失败",
        count: 1,
        tone: "danger",
        href: overviewHref(principal, "tasks", {}, { tab: "runs", task: task.name }),
      });
    }
    const rest = tasks.failed.length - shown.length;
    if (rest > 0) {
      items.push({
        key: "tasks:more",
        label: "其他失败任务",
        count: rest,
        tone: "danger",
        href: overviewHref(principal, "tasks", {}, { tab: "runs" }),
      });
    }
    total += tasks.failed.length;
  }

  if (data.deadLetters) {
    const deadLetters = deriveDeadLettersOverview(data.deadLetters);
    if (deadLetters.total > 0) {
      items.push({
        key: "dlq",
        label: "死信待处理",
        count: deadLetters.total,
        tone: "danger",
        href: overviewHref(principal, "events", {}, { tab: "dlq" }),
      });
      total += deadLetters.total;
    }
  }

  if (data.dataHealth) {
    const dataHealth = deriveDataHealthOverview(data.dataHealth);
    if (dataHealth.issues > 0) {
      items.push({
        key: "data-health",
        label: "数据异常",
        detail: `warn ${dataHealth.warn} · fail ${dataHealth.fail}`,
        count: dataHealth.issues,
        tone: dataHealth.fail > 0 ? "danger" : "warning",
        href: overviewHref(principal, "data-health", {}, { section: "anomalies" }),
      });
      total += dataHealth.issues;
    }
  }

  if (data.contests) {
    const contests = deriveContestsOverview(data.contests);
    const shown = contests.pendingByContest.slice(0, OVERVIEW_ATTENTION_GROUP_LIMIT);
    for (const { contest, pending } of shown) {
      items.push({
        key: `contest:${contest.id}`,
        label: `待审批报名：${contest.name}`,
        count: pending,
        tone: "warning",
        href: overviewHref(principal, "contests", {}, { contest: contest.id }),
      });
    }
    const rest = contests.pendingByContest
      .slice(OVERVIEW_ATTENTION_GROUP_LIMIT)
      .reduce((sum, entry) => sum + entry.pending, 0);
    if (rest > 0) {
      items.push({
        key: "contests:more",
        label: "其他比赛待审批报名",
        count: rest,
        tone: "warning",
        href: overviewHref(principal, "contests"),
      });
    }
    total += contests.pendingTotal;
  }

  if (data.agents) {
    const agents = deriveAgentsOverview(data.agents);
    const shown = agents.backlog.slice(0, OVERVIEW_ATTENTION_GROUP_LIMIT);
    for (const agent of shown) {
      items.push({
        key: `agent:${agent.id}`,
        label: `${agent.name} 队列积压`,
        detail: `待处理 ${Number(agent.pending_events) || 0} · 死信 ${Number(agent.dead_events) || 0}`,
        count: 1,
        tone: (Number(agent.dead_events) || 0) > 0 ? "danger" : "warning",
        href: overviewHref(principal, "agents"),
      });
    }
    const rest = agents.backlog.length - shown.length;
    if (rest > 0) {
      items.push({
        key: "agents:more",
        label: "其他 Agent 队列积压",
        count: rest,
        tone: "warning",
        href: overviewHref(principal, "agents"),
      });
    }
    total += agents.backlog.length;
  }

  return { items, total };
}

// ---------------------------------------------------------------------------
// 侧栏徽标计数
// ---------------------------------------------------------------------------

export type OverviewBadgeCounts = Readonly<
  Partial<
    Record<"attention" | "pendingEntries" | "breakers" | "dataHealth" | "failedTasks" | "dlq", number>
  >
>;

/**
 * 由总览来源数据算侧栏徽标（设计文档 §2.1）。
 * - 每个徽标只在对应来源「真的取到了数据」时给值；来源无权限/失败/未加载 → 不给键（不显示 0 假装）；
 * - `attention`（总览待关注总数）要求所有可见来源都已取到数据才算，避免把部分失败当成总数；
 * - 计数为 0 的键不写入（侧栏本身也只渲染 >0，这里显式省略便于测试与复用）。
 */
export function buildOverviewBadgeCounts(
  principal: AdminPermissionPrincipal | null | undefined,
  data: OverviewSourceData,
): OverviewBadgeCounts {
  const counts: Partial<Record<keyof OverviewBadgeCounts, number>> = {};

  if (data.contests) {
    const pendingEntries = deriveContestsOverview(data.contests).pendingTotal;
    if (pendingEntries > 0) counts.pendingEntries = pendingEntries;
  }
  if (data.risk) {
    const breakers = deriveRiskOverview(data.risk).attentionCount;
    if (breakers > 0) counts.breakers = breakers;
  }
  if (data.dataHealth) {
    const issues = deriveDataHealthOverview(data.dataHealth).issues;
    if (issues > 0) counts.dataHealth = issues;
  }
  if (data.tasks) {
    const failedTasks = deriveTasksOverview(data.tasks).failed.length;
    if (failedTasks > 0) counts.failedTasks = failedTasks;
  }
  if (data.deadLetters) {
    const dlq = deriveDeadLettersOverview(data.deadLetters).total;
    if (dlq > 0) counts.dlq = dlq;
  }

  const sources = visibleOverviewSources(principal);
  const allLoaded = sources.length > 0 && sources.every((source) => data[source] !== undefined);
  if (allLoaded) {
    const attention = buildAttentionOverview(principal, data).total;
    if (attention > 0) counts.attention = attention;
  }

  return counts;
}

/** 总览相关来源里已可见但本次没取到数据的（用于提示部分来源不可用）。 */
export function missingOverviewSources(
  principal: AdminPermissionPrincipal | null | undefined,
  data: OverviewSourceData,
): OverviewSource[] {
  return visibleOverviewSources(principal).filter((source) => data[source] === undefined);
}
