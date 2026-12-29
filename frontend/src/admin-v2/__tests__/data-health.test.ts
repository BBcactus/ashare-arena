/**
 * T1.5 数据健康页测试（parity #14）。
 *
 * 覆盖验收点：
 * - 报告头（as_of / 最近交易日 / 修复全部 / 重新检查 / LastUpdated + 30s 轮询）；
 * - 摘要 3 数字带口径 hint（按表计数）；
 * - 异常列表（manual 显示 action、孤儿资金账户归档入口只对写权限开放）；
 * - 表新鲜度矩阵（排序 / 禁用原因可见 / waiting 发布时点 / 移动卡片降级）；
 * - 采集缺口卡（空态 / 错误 / 加载 / 来源兜底 / 请求失败可重试）；
 * - 修复 dry_run 读取中的运行态、修复结果可回看、归档影响面与拒绝原因；
 * - 报告错误走 `ErrorState`（`adminErrorMessage` + request_id + 重试），不是一行裸红字；
 * - 权限：只读管理员可看可刷新，不出现写操作入口。
 *
 * 静态 import helper 触发解析钩子；被测页面/组件用动态 import。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type {
  AdminArchiveResult,
  AdminDataHealthAnomaly,
  AdminDataHealthReport,
  AdminDataHealthTable,
  AdminRepairKind,
  AdminRepairOutcome,
  AdminRepairSpec,
  AdminSkippedRepair,
  AdminSourceGap,
  AdminSourceGapReport,
} from "@/lib/admin-api";
import type { AdminPermissionPrincipal } from "../api/permissions";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

// 页面会弹 ConfirmDialog；SSR 没有真 Dialog，换成只按 open 门控的桩。
stubSsrModule(
  "@/components/ui/dialog",
  `import React from ${reactUrl};
const h = React.createElement;
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  return h("div", { "data-stub": "dialog-content", ...rest }, children);
}
export function DialogHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function DialogDescription({ children, asChild, ...rest }) {
  if (asChild && React.isValidElement(children)) {
    return React.cloneElement(children, rest);
  }
  return h("p", rest, children);
}
export function DialogTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogClose({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogOverlay() {
  return null;
}
`,
);

stubSsrModule(
  "sonner",
  "export const toast = { success() {}, error() {}, message() {}, warning() {} }; export default toast;",
);

// 页面运行期 API：SSR 不请求；只保证模块可加载，测试可断言调用由 UI 状态触发。
stubSsrModule(
  "@/lib/admin-api",
  `
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: async () => null,
  retry: false,
  staleTime: 30000,
};
export async function getAdminDataHealth() { return undefined; }
export async function repairDataHealth() { return { outcomes: [], mode: "dry_run" }; }
export async function repairAllDataHealth() { return { outcomes: [], skipped: [], mode: "dry_run" }; }
export async function archiveOrphanAccount() {
  return { applied: false, dry_run: true, allowed: true, refusal: null, preview: null };
}
export async function getAdminDatasourceGaps() { return undefined; }
`,
);

/**
 * 假 React Query：读 helper 预置结果 + 记录每次 `useQuery` 的展开选项
 * （断言 30s 轮询 / 暂停），并允许测试模拟某个 mutation 处于 pending。
 */
stubSsrModule(
  "@tanstack/react-query",
  `
const lookup = (queryKey) => {
  const state = globalThis.__adminV2Ssr;
  const queries = state ? state.queries : {};
  const id = JSON.stringify(queryKey);
  if (!Object.prototype.hasOwnProperty.call(queries, id)) {
    throw new Error(
      'SSR 渲染测试未配置查询 ' + id + '：先用 renderSsr({ queries }) 或 setSsrQuery(queryKey, query(...)) 预置',
    );
  }
  return queries[id];
};

export const useQuery = (options) => {
  const log = globalThis.__adminV2QueryOptions || (globalThis.__adminV2QueryOptions = []);
  log.push(options);
  return lookup(options.queryKey);
};

export const useSuspenseQuery = useQuery;

const idle = (index) => {
  const plan = globalThis.__adminV2MutationPlan;
  if (plan && plan.index === index) {
    return {
      data: undefined,
      error: null,
      variables: plan.variables,
      status: 'pending',
      isIdle: false,
      isPending: true,
      isLoading: true,
      isSuccess: false,
      isError: false,
      isPaused: false,
      reset() {},
      mutate() {
        throw new Error('SSR 渲染测试不应触发 mutation');
      },
      mutateAsync() {
        return Promise.reject(new Error('SSR 渲染测试不应触发 mutation'));
      },
    };
  }
  return {
    data: undefined,
    error: null,
    variables: undefined,
    status: 'idle',
    isIdle: true,
    isPending: false,
    isLoading: false,
    isSuccess: false,
    isError: false,
    isPaused: false,
    reset() {},
    mutate() {
      throw new Error('SSR 渲染测试不应触发 mutation');
    },
    mutateAsync() {
      return Promise.reject(new Error('SSR 渲染测试不应触发 mutation'));
    },
  };
};

export const useMutation = () => {
  const cursor = globalThis.__adminV2MutationCursor || 0;
  globalThis.__adminV2MutationCursor = cursor + 1;
  return idle(cursor);
};

const sharedClient = {
  invalidateQueries() {
    return Promise.resolve();
  },
};

export const useQueryClient = () => sharedClient;

export class QueryClient {
  constructor() {
    Object.assign(this, sharedClient);
  }
}

export const QueryClientProvider = ({ children }) => children;
export const keepPreviousData = (previousData) => previousData;
export const queryOptions = (options) => options;
`,
);

const { DataHealthPage } = await import(
  "../pages/data-health/DataHealthPage.tsx"
);
const { SourceGapsCard } = await import(
  "../pages/data-health/source-gaps-card.tsx"
);
const { RepairResultCard } = await import(
  "../pages/data-health/repair-result-card.tsx"
);
const { ArchiveImpact } = await import(
  "../pages/data-health/archive-impact.tsx"
);
const {
  DATA_HEALTH_POLL_INTERVAL_MS,
  SUMMARY_KPIS,
  anomalyAccountId,
  anomalyKey,
  gapSourceLabel,
  isAllSourcesFailed,
  publishWaitingReason,
  repairBlocker,
  repairDisabledReason,
  repairModeTone,
  repairableTables,
  severityTone,
  sortHealthTables,
  tableStatusTone,
} = await import("../pages/data-health/model.ts");
const { liveQueryOptions } = await import("../api/use-live-query.ts");
const { qk } = await import("../api/query-keys.ts");

// ---------------------------------------------------------------------------
// 探针与 fixture
// ---------------------------------------------------------------------------

interface QueryRecord {
  queryKey?: readonly unknown[];
  refetchInterval?: number | false | ((...args: unknown[]) => unknown);
  refetchOnWindowFocus?: boolean | ((...args: unknown[]) => boolean);
  paused?: boolean;
}

interface MutationProbe {
  readonly index: number;
  readonly variables: unknown;
}

function globalWithProbes(): typeof globalThis & {
  __adminV2QueryOptions?: QueryRecord[];
  __adminV2MutationPlan?: MutationProbe | null;
  __adminV2MutationCursor?: number;
} {
  return globalThis as typeof globalThis & {
    __adminV2QueryOptions?: QueryRecord[];
    __adminV2MutationPlan?: MutationProbe | null;
    __adminV2MutationCursor?: number;
  };
}

function resetRenderProbes(plan: MutationProbe | null = null): void {
  const g = globalWithProbes();
  g.__adminV2QueryOptions = [];
  g.__adminV2MutationPlan = plan;
  g.__adminV2MutationCursor = 0;
}

function recordedQueryOptions(key: readonly unknown[]): QueryRecord | undefined {
  const wanted = JSON.stringify(key);
  const matches = (globalWithProbes().__adminV2QueryOptions ?? []).filter(
    (options) => JSON.stringify(options.queryKey) === wanted,
  );
  return matches[matches.length - 1];
}

/** 去标签/注释后的可见文本，避免被相邻文本节点的 `<!-- -->` 干扰。 */
function visibleText(html: string): string {
  return html
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<[^>]*>/g, " ")
    .replace(/&[^;]+;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function findButton(html: string, label: string): string | undefined {
  return (html.match(/<button\b[\s\S]*?<\/button>/g) ?? []).find((button) =>
    visibleText(button).includes(label),
  );
}

/** 只认真正的 disabled 属性；Button 的 class 里本来就有 `disabled:` 前缀类名。 */
function isButtonDisabled(button: string | undefined): boolean {
  if (!button) return false;
  const openTag = button.slice(0, button.indexOf(">") + 1);
  return /\sdisabled(?:=""|(?=\s|>))/.test(openTag);
}

const WRITE_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "operator" },
  permissions: ["config:param:read", "config:param:write"],
};

const READ_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "viewer" },
  permissions: ["config:param:read"],
};

const REPORT_AS_OF = "2026-12-18T16:30:00+08:00";
const DS_UPDATED_AT = Date.UTC(2026, 11, 18, 8, 25, 0);

function repairSpec(kind: AdminRepairKind): AdminRepairSpec {
  return {
    kind,
    what: kind === "kline" ? "kline" : "sync",
    supports_date: true,
    description: `计划：${kind}`,
  };
}

const TABLES: AdminDataHealthTable[] = [
  {
    table: "security_bars",
    label: "个股日线",
    date_column: "trade_date",
    rows: 1234567,
    latest: "2026-12-18",
    expected: "2026-12-18",
    lag_days: 0,
    status: "ok",
    repair: repairSpec("kline"),
    unrepairable_reason: null,
    publish_after: null,
  },
  {
    table: "fund_flow",
    label: "个股资金流",
    date_column: "trade_date",
    rows: 5000,
    latest: "2026-12-16",
    expected: "2026-12-18",
    lag_days: 2,
    status: "stale",
    repair: repairSpec("recompute"),
    unrepairable_reason: null,
    publish_after: null,
  },
  {
    table: "zt_pool",
    label: "涨停池",
    date_column: "trade_date",
    rows: 80,
    latest: "2026-12-18",
    expected: "2026-12-18",
    lag_days: 0,
    status: "incomplete",
    repair: repairSpec("sync"),
    unrepairable_reason: null,
    publish_after: null,
  },
  {
    table: "kline_daily",
    label: "日线备份",
    date_column: "trade_date",
    rows: 0,
    latest: null,
    expected: "2026-12-18",
    lag_days: null,
    status: "dirty",
    repair: repairSpec("kline"),
    unrepairable_reason: null,
    publish_after: null,
  },
  {
    table: "auction_snapshot",
    label: "集合竞价快照",
    date_column: "trade_date",
    rows: 0,
    latest: null,
    expected: "2026-12-18",
    lag_days: null,
    status: "empty",
    repair: null,
    unrepairable_reason: "上游不提供竞价历史",
    publish_after: null,
  },
  {
    table: "dragon_tiger",
    label: "龙虎榜",
    date_column: "trade_date",
    rows: 42,
    latest: "2026-12-17",
    expected: "2026-12-18",
    lag_days: 1,
    status: "waiting",
    repair: repairSpec("sync"),
    unrepairable_reason: null,
    publish_after: "16:00",
  },
];

const ANOMALIES: AdminDataHealthAnomaly[] = [
  {
    severity: "fail",
    message: "资金账户 acc-123 没有对应主体，疑似孤儿",
    repair: { mode: "manual", action: "核对归属后再归档", reason: null },
    table: null,
    subject: { type: "capital_account", id: "acc-123" },
  },
  {
    severity: "warn",
    message: "个股资金流落后 2 个交易日",
    repair: { mode: "auto", action: "自动重算资金流", reason: null },
    table: "fund_flow",
    subject: null,
  },
  {
    severity: "warn",
    message: "积分账户 x-9 归属待核对",
    repair: { mode: "none", action: "只能知道：人工对账", reason: null },
    table: null,
    subject: { type: "credit_account", id: "x-9" },
  },
];

function makeReport(
  overrides: Partial<AdminDataHealthReport> = {},
): AdminDataHealthReport {
  return {
    as_of: REPORT_AS_OF,
    latest_trade_date: "2026-12-18",
    summary: { ok: 17, warn: 4, fail: 2 },
    tables: TABLES,
    orphans: { capital_account: 1 },
    anomalies: ANOMALIES,
    ...overrides,
  };
}

const GAPS: AdminSourceGap[] = [
  {
    trade_date: "2026-12-18",
    data_point: "zt_pool",
    code: "all",
    source: "",
    error_type: "all_sources_failed",
    attempts: 3,
    first_seen_at: "2026-12-18T15:10:00+08:00",
    last_seen_at: "2026-12-18T16:00:00+08:00",
  },
  {
    trade_date: "2026-12-17",
    data_point: "fund_flow",
    code: "600519",
    source: "eastmoney",
    error_type: "timeout",
    attempts: 1,
    first_seen_at: "2026-12-17T18:00:00+08:00",
    last_seen_at: "2026-12-17T18:30:45+08:00",
  },
];

function makeGaps(
  overrides: Partial<AdminSourceGapReport> = {},
): AdminSourceGapReport {
  return {
    trade_date: "2026-12-18",
    count: GAPS.length,
    as_of: REPORT_AS_OF,
    gaps: GAPS,
    ...overrides,
  };
}

function reportQuery(
  data: AdminDataHealthReport | undefined = makeReport(),
  overrides: Record<string, unknown> = {},
) {
  return query(data, {
    dataUpdatedAt: DS_UPDATED_AT,
    ...overrides,
  } as never);
}

function pageQueries(options: {
  readonly principal?: AdminPermissionPrincipal;
  readonly report?: unknown;
  readonly gaps?: unknown;
} = {}): ReadonlyArray<readonly [unknown, unknown]> {
  return [
    [["admin", "me"], query(options.principal ?? WRITE_PRINCIPAL)],
    [
      qk.dataHealth.overview(),
      options.report ?? reportQuery(),
    ],
    [qk.dataHealth.gaps(), options.gaps ?? query(makeGaps())],
  ];
}

function renderHealthPage(options: {
  readonly principal?: AdminPermissionPrincipal;
  readonly report?: unknown;
  readonly gaps?: unknown;
  readonly mutationPlan?: MutationProbe | null;
} = {}): string {
  resetRenderProbes(options.mutationPlan ?? null);
  return renderSsr(createElement(DataHealthPage), {
    initialEntries: ["/admin-v2/data-health"],
    queries: pageQueries(options),
  });
}

function httpError(
  message: string,
  status: number,
  requestId?: string,
): Error & { status: number; request_id?: string } {
  return Object.assign(new Error(message), {
    status,
    ...(requestId ? { request_id: requestId } : {}),
  });
}

// ---------------------------------------------------------------------------
// model.ts：纯函数与口径
// ---------------------------------------------------------------------------

test("model：摘要 3 数字口径写明「按表计数」，轮询间隔 30s 在 15–30s 内", () => {
  assert.equal(DATA_HEALTH_POLL_INTERVAL_MS, 30_000);
  assert.ok(DATA_HEALTH_POLL_INTERVAL_MS >= 15_000);
  assert.ok(DATA_HEALTH_POLL_INTERVAL_MS <= 30_000);
  assert.deepEqual(
    SUMMARY_KPIS.map((item) => [item.key, item.label, item.tone]),
    [
      ["ok", "正常", "success"],
      ["warn", "告警", "warning"],
      ["fail", "异常", "danger"],
    ],
  );
  for (const item of SUMMARY_KPIS) {
    assert.match(item.hint, /按表计数/, `${item.label} 的口径要说明按表计数`);
  }
  assert.match(SUMMARY_KPIS[0]!.hint, /等发布/);
  assert.match(SUMMARY_KPIS[1]!.hint, /落后/);
  assert.match(SUMMARY_KPIS[1]!.hint, /不完整/);
  assert.match(SUMMARY_KPIS[2]!.hint, /无数据/);
  assert.match(SUMMARY_KPIS[2]!.hint, /脏数据/);
});

test("model：表新鲜度按严重度 → 落后天数降序 → 表名排序，不改原数组", () => {
  const input = [...TABLES].reverse();
  const snapshot = input.map((table) => table.table);
  const sorted = sortHealthTables(input);
  assert.deepEqual(
    sorted.map((table) => table.table),
    [
      "auction_snapshot", // rank 0, lag null
      "kline_daily", // rank 0, lag null
      "zt_pool", // rank 1 (incomplete)
      "fund_flow", // rank 2 (stale)
      "dragon_tiger", // rank 3, 字典序 < security_bars
      "security_bars",
    ],
  );
  assert.deepEqual(
    input.map((table) => table.table),
    snapshot,
    "sortHealthTables 不能原地改入参",
  );

  const lagTie: AdminDataHealthTable[] = [
    { ...TABLES[1]!, table: "b_stale", status: "stale", lag_days: 1 },
    { ...TABLES[1]!, table: "a_stale", status: "stale", lag_days: 1 },
    { ...TABLES[1]!, table: "c_stale", status: "stale", lag_days: 5 },
    { ...TABLES[1]!, table: "z_stale", status: "stale", lag_days: null },
  ];
  assert.deepEqual(
    sortHealthTables(lagTie).map((table) => table.table),
    ["c_stale", "a_stale", "b_stale", "z_stale"],
  );
});

test("model：可修性 / 等待发布 / 禁用原因 / 一键修复范围", () => {
  const ok = TABLES.find((table) => table.table === "security_bars")!;
  const empty = TABLES.find((table) => table.table === "auction_snapshot")!;
  const waiting = TABLES.find((table) => table.table === "dragon_tiger")!;

  assert.equal(repairBlocker(ok), null);
  assert.equal(repairBlocker(empty), "上游不提供竞价历史");
  assert.equal(
    repairBlocker({ ...empty, unrepairable_reason: null }),
    "该表没有可用的修复方式",
  );

  assert.equal(publishWaitingReason(ok), null);
  assert.equal(publishWaitingReason(waiting), "16:00 后才有");
  assert.equal(
    publishWaitingReason({ ...waiting, publish_after: null }),
    "等发布",
  );

  assert.equal(repairDisabledReason(ok), null);
  assert.equal(repairDisabledReason(empty), "上游不提供竞价历史");
  // waiting 优先：即使有 repair 计划，上游没发布也不能修。
  assert.equal(repairDisabledReason(waiting), "16:00 后才有");

  // 一键修复：不修 ok / waiting / 没有 repair 入口的行。
  assert.deepEqual(
    repairableTables(TABLES).map((table) => table.table),
    ["fund_flow", "zt_pool", "kline_daily"],
  );
});

test("model：状态色只映射到 StatusTone，异常主体识别与采集缺口来源口径", () => {
  assert.equal(tableStatusTone("ok"), "success");
  assert.equal(tableStatusTone("stale"), "warning");
  assert.equal(tableStatusTone("incomplete"), "warning");
  assert.equal(tableStatusTone("empty"), "danger");
  assert.equal(tableStatusTone("dirty"), "danger");
  assert.equal(tableStatusTone("waiting"), "neutral");

  assert.equal(severityTone("ok"), "success");
  assert.equal(severityTone("warn"), "warning");
  assert.equal(severityTone("fail"), "danger");

  assert.equal(repairModeTone("auto"), "success");
  assert.equal(repairModeTone("manual"), "warning");
  assert.equal(repairModeTone("none"), "neutral");

  assert.equal(anomalyAccountId(ANOMALIES[0]!), "acc-123");
  assert.equal(
    anomalyAccountId({
      ...ANOMALIES[0]!,
      subject: { type: "capital_account", id: 42 },
    }),
    null,
    "数字 id 不是资金账户 id 形态，不能拿去归档",
  );
  assert.equal(anomalyAccountId(ANOMALIES[2]!), null);
  assert.equal(anomalyAccountId({ ...ANOMALIES[1]!, subject: null }), null);

  assert.equal(anomalyKey(ANOMALIES[0]!, 0), "fail-row-0");
  assert.equal(
    anomalyKey({ ...ANOMALIES[1]!, table: "fund_flow" }, 3),
    "warn-fund_flow-3",
  );

  assert.equal(gapSourceLabel(GAPS[0]!), "全部候选源");
  assert.equal(gapSourceLabel(GAPS[1]!), "eastmoney");
  assert.equal(isAllSourcesFailed(GAPS[0]!), true);
  assert.equal(isAllSourcesFailed(GAPS[1]!), false);
});

test("model：30s 轮询口径展开为轮询 + 聚焦刷新，暂停时不轮询", () => {
  const queryFn = async () => makeReport();
  const running = liveQueryOptions({
    queryKey: qk.dataHealth.overview(),
    queryFn,
    intervalMs: DATA_HEALTH_POLL_INTERVAL_MS,
    paused: false,
  });
  assert.equal(running.refetchInterval, 30_000);
  assert.equal(running.refetchOnWindowFocus, true);

  const paused = liveQueryOptions({
    queryKey: qk.dataHealth.overview(),
    queryFn,
    intervalMs: DATA_HEALTH_POLL_INTERVAL_MS,
    paused: true,
  });
  assert.equal(paused.refetchInterval, false);
  assert.equal(paused.refetchOnWindowFocus, true);

  assert.deepEqual(qk.dataHealth.gaps(), ["admin-v2", "data-health", "gaps"]);
  assert.deepEqual(qk.dataHealth.overview(), [
    "admin-v2",
    "data-health",
    "overview",
  ]);
});

// ---------------------------------------------------------------------------
// 报告页：写权限全量视图
// ---------------------------------------------------------------------------

test("DataHealthPage：报告头 / 摘要 3 数字口径 / 异常 / 表新鲜度 / 采集缺口", () => {
  const html = renderHealthPage();
  const text = visibleText(html);

  assert.match(html, /data-slot="admin-data-health-page"/);
  assert.equal((html.match(/<h1/g) ?? []).length, 1, "整页只允许一个 h1");
  assert.ok(text.includes("数据健康"));
  assert.match(html, /data-slot="data-health-report-meta"/);
  assert.ok(
    text.includes("2026-12-18 16:30:00 · 最近交易日 2026-12-18"),
    `报告头要显示 as_of 与最近交易日，实际：${text.slice(0, 240)}`,
  );
  assert.ok(text.includes("修复全部 3"), "可一键修复 3 张非 ok 且有回补入口的表");
  assert.ok(findButton(html, "修复全部"), "写权限应看到修复全部");
  assert.ok(findButton(html, "重新检查"), "只读刷新也要有重新检查");

  // LastUpdated：更新于 + 固定时钟下超过 2× 间隔提示过期。
  assert.match(html, /data-slot="last-updated"/);
  assert.ok(text.includes("更新于 16:25:00"));
  assert.ok(text.includes("数据可能已过期"));
  assert.match(html, /aria-label="刷新"/);

  // 摘要 3 个 KPI 卡，每个都带「张表」单位与口径 hint。
  assert.match(html, /data-slot="data-health-summary"/);
  assert.equal((html.match(/data-slot="kpi-card"/g) ?? []).length, 3);
  const summaryHtml = html.slice(
    html.indexOf('data-slot="data-health-summary"'),
    html.indexOf('data-slot="data-health-anomalies"'),
  );
  const summaryText = visibleText(summaryHtml);
  assert.ok(summaryText.includes("正常 17 张表 按表计数，含「等发布」"));
  assert.ok(summaryText.includes("告警 4 张表 按表计数，落后 / 不完整"));
  assert.ok(summaryText.includes("异常 2 张表 按表计数，无数据 / 脏数据"));
  assert.ok(summaryHtml.includes("text-red-700 dark:text-red-400"));

  // 异常：手动项才显示 action；可归档孤儿账户只出现一个入口。
  assert.match(html, /data-slot="data-health-anomalies"/);
  assert.equal((html.match(/data-slot="anomaly-row"/g) ?? []).length, 3);
  assert.ok(text.includes("资金账户 acc-123 没有对应主体，疑似孤儿"));
  assert.ok(text.includes("核对归属后再归档"));
  assert.ok(!text.includes("自动重算资金流"), "auto 项的 action 不重复展示");
  assert.ok(text.includes("能自动修"));
  assert.ok(text.includes("需要你决定"));
  assert.ok(text.includes("只能知道"));
  assert.ok(text.includes("异常 3"), "异常卡标题带条数");
  assert.ok(findButton(html, "归档该账户"), "写权限看到孤儿账户归档入口");
  assert.equal(
    (html.match(/<button\b[^>]*>[\s\S]*?归档该账户[\s\S]*?<\/button>/g) ?? [])
      .length,
    1,
    "只有 capital_account + 字符串 id 那条异常给归档按钮",
  );

  // 表新鲜度：DataTable mobileLayout="cards"，排序与状态/禁用原因可见。
  assert.match(html, /data-slot="data-health-freshness"/);
  assert.match(html, /data-slot="data-table"[^>]*data-state="ready"/);
  assert.match(html, /data-mobile-layout="cards"/);
  assert.match(html, /data-slot="data-table-cards"/);
  const freshnessHtml = html.slice(
    html.indexOf('data-slot="data-health-freshness"'),
    html.indexOf('data-slot="datasource-gaps-card"'),
  );
  const freshnessText = visibleText(freshnessHtml);
  assert.ok(freshnessText.includes("表新鲜度 6"));
  for (const table of TABLES) {
    assert.ok(
      freshnessText.includes(`${table.table} ${table.label ?? "—"}`),
      `桌面表格应有 ${table.table} 行（表名后跟说明）`,
    );
  }
  const firstIndexes = [
    "auction_snapshot",
    "kline_daily",
    "zt_pool",
    "fund_flow",
    "dragon_tiger",
    "security_bars",
  ].map((name) => freshnessHtml.indexOf(`>${name}<`));
  assert.ok(
    firstIndexes.every((index, i) => index >= 0 && (i === 0 || index > firstIndexes[i - 1]!)),
    `表行顺序不对：${firstIndexes.join(",")}`,
  );
  assert.ok(freshnessText.includes("脏数据"));
  assert.ok(freshnessText.includes("落后"));
  assert.ok(freshnessText.includes("不完整"));
  assert.ok(freshnessText.includes("无数据"));
  assert.ok(freshnessText.includes("等发布"));
  assert.ok(freshnessText.includes("16:00 后才有"));
  assert.ok(
    freshnessText.includes(`1,234,567`.replace("1,234,567", (1234567).toLocaleString())),
    "行数用千分位",
  );
  assert.ok(freshnessText.includes("上游不提供竞价历史"));
  assert.ok(freshnessText.includes("不可回补"));
  assert.ok(
    isButtonDisabled(findButton(freshnessHtml, "不可回补")),
    "无回补入口的行禁用修复按钮，原因写在按钮下方",
  );
  assert.equal(
    isButtonDisabled(findButton(freshnessHtml, "回补个股日线")),
    false,
    "ok 行有回补入口时按钮可点（与旧页一致）",
  );
  assert.match(freshnessHtml, /bg-muted\/40 hover:bg-muted\/50/);

  // 采集缺口：近 7 日、来源兜底、错误徽标 tone、时间格式。
  assert.match(html, /data-slot="datasource-gaps-card"/);
  const gapsHtml = html.slice(html.indexOf('data-slot="datasource-gaps-card"'));
  const gapsText = visibleText(gapsHtml);
  assert.ok(gapsText.includes("采集缺口 · 近 7 日"));
  assert.ok(gapsText.includes("2 条未解决"));
  assert.ok(gapsText.includes("zt_pool"));
  assert.ok(gapsText.includes("全部候选源"));
  assert.ok(gapsText.includes("eastmoney"));
  assert.ok(gapsText.includes("all_sources_failed"));
  assert.match(
    gapsHtml,
    /data-slot="status-badge" data-tone="danger"[^>]*>[\s\S]*?all_sources_failed/,
  );
  assert.ok(gapsText.includes("2026-12-18 16:00:00"));
  assert.ok(gapsText.includes("2026-12-17 18:30:45"));
  assert.ok(findButton(gapsHtml, "刷新"), "采集缺口卡有独立刷新按钮");
});

test("DataHealthPage：30s 轮询写入报告与采集缺口查询，展开选项可断言", () => {
  renderHealthPage();

  const reportOptions = recordedQueryOptions(qk.dataHealth.overview());
  assert.ok(reportOptions, "应记录到报告查询的选项");
  assert.equal(reportOptions.refetchInterval, 30_000);
  assert.equal(reportOptions.refetchOnWindowFocus, true);

  const gapsOptions = recordedQueryOptions(qk.dataHealth.gaps());
  assert.ok(gapsOptions, "应记录到采集缺口查询的选项");
  assert.equal(gapsOptions.refetchInterval, 30_000);
  assert.equal(gapsOptions.refetchOnWindowFocus, true);

  const adminMeOptions = recordedQueryOptions(["admin", "me"]);
  assert.ok(adminMeOptions);
  assert.equal(adminMeOptions.refetchInterval, undefined);
});

test("DataHealthPage：只读管理员可看可刷新，但不出现写操作入口", () => {
  const html = renderHealthPage({ principal: READ_PRINCIPAL });
  const text = visibleText(html);

  assert.ok(text.includes("只读 · 缺 config:param:write 权限"));
  assert.ok(text.includes("数据健康"));
  assert.ok(text.includes("资金账户 acc-123 没有对应主体，疑似孤儿"));
  assert.ok(text.includes("1,234,567") || text.includes((1234567).toLocaleString()));
  assert.ok(findButton(html, "重新检查"), "只读仍可重新检查");
  assert.match(html, /aria-label="刷新"/);
  assert.ok(findButton(html, "刷新"), "采集缺口刷新是 GET，只读可用");
  assert.equal(findButton(html, "修复全部"), undefined);
  assert.equal(findButton(html, "归档该账户"), undefined);
  assert.equal(findButton(html, "回补个股日线"), undefined);
  assert.ok(!html.includes('data-column="repair"'));
  assert.ok(!text.includes("回补个股日线"), "只读不渲染修复列");
});

test("DataHealthPage：首屏加载保持布局骨架，不渲染错误或空态", () => {
  const loading = reportQuery(undefined, {
    data: undefined,
    status: "pending",
    isLoading: true,
    isPending: true,
    isFetching: true,
    isSuccess: false,
  });
  const html = renderHealthPage({ report: loading });
  const text = visibleText(html);

  assert.match(html, /data-slot="data-health-report-skeleton"/);
  assert.match(html, /data-slot="card-skeleton"/);
  assert.match(html, /data-slot="table-skeleton"/);
  assert.ok(!html.includes('data-slot="error-state"'));
  assert.ok(!html.includes('data-slot="data-health-summary"'));
  assert.ok(!text.includes("没有可检查的表"));
  assert.match(html, /aria-busy="true"/);
  assert.ok(
    isButtonDisabled(findButton(html, "重新检查")),
    "刷新中禁用重新检查",
  );
});

test("DataHealthPage：报告错误用 ErrorState（adminErrorMessage + request_id + 重试），不展示裸 message", () => {
  const raw = "pq: connection refused at 10.0.0.5 db=ashare_arena";
  const report = reportQuery(undefined, {
    data: undefined,
    error: httpError(raw, 500, "req-dh-500"),
    status: "error",
    isLoading: false,
    isPending: false,
    isFetching: false,
    isSuccess: false,
    isError: true,
  });
  const html = renderHealthPage({ report });
  const text = visibleText(html);

  assert.match(html, /data-slot="error-state"/);
  assert.match(html, /role="alert"/);
  assert.ok(text.includes("服务暂时不可用，请稍后重试"));
  assert.ok(text.includes("请求 ID：req-dh-500"));
  assert.ok(!text.includes(raw), "裸 error.message 不能上屏");
  assert.ok(findButton(html, "重试"), "错误态必须给可重试按钮");
  assert.ok(!html.includes('data-slot="data-health-summary"'));
});

test("DataHealthPage：403 / 断网 / 业务文案都经 adminErrorMessage 转译", () => {
  const forbidden = renderHealthPage({
    report: reportQuery(undefined, {
      data: undefined,
      error: httpError("缺少 config:param:read 权限", 403),
      status: "error",
      isLoading: false,
      isPending: false,
      isFetching: false,
      isSuccess: false,
      isError: true,
    }),
  });
  assert.match(forbidden, /data-slot="forbidden-inline"/);
  assert.ok(!forbidden.includes('data-slot="error-state"'));
  assert.ok(
    visibleText(forbidden).includes("当前管理员没有这个区块的访问权限"),
  );

  const offline = renderHealthPage({
    report: reportQuery(undefined, {
      data: undefined,
      error: httpError("Failed to fetch", 0),
      status: "error",
      isLoading: false,
      isPending: false,
      isFetching: false,
      isSuccess: false,
      isError: true,
    }),
  });
  const offlineText = visibleText(offline);
  assert.match(offline, /data-slot="error-state"/);
  assert.ok(offlineText.includes("网络连接失败，请检查网络后重试"));
  assert.ok(!offlineText.includes("Failed to fetch"));
  assert.ok(findButton(offline, "重试"));

  const business = renderHealthPage({
    report: reportQuery(undefined, {
      data: undefined,
      error: new Error("巡检任务正在运行，稍后再看"),
      status: "error",
      isLoading: false,
      isPending: false,
      isFetching: false,
      isSuccess: false,
      isError: true,
    }),
  });
  assert.ok(visibleText(business).includes("巡检任务正在运行，稍后再看"));
});

test("DataHealthPage：刷新失败但仍有旧数据 → 旧结果继续可见 + 非最新横幅", () => {
  const report = reportQuery(makeReport(), {
    error: httpError("请求失败：HTTP 500", 500),
    status: "error",
    isError: true,
    isFetching: false,
  });
  const html = renderHealthPage({ report });
  const text = visibleText(html);

  assert.match(html, /data-slot="async-content-stale-error"/);
  assert.ok(text.includes("服务暂时不可用，请稍后重试，下面仍是上次的结果"));
  assert.ok(text.includes("非最新"));
  assert.ok(!html.includes('data-slot="error-state"'));
  // 旧数据（摘要 / 表格）仍然在。
  assert.match(html, /data-slot="data-health-summary"/);
  assert.match(html, /data-slot="data-health-freshness"/);
  assert.ok(findButton(html, "重试"));
});

test("DataHealthPage：空报告给出空态（不把缺数据渲染成 0 条正常表）", () => {
  const html = renderHealthPage({
    report: reportQuery(
      makeReport({
        summary: { ok: 0, warn: 0, fail: 0 },
        tables: [],
        anomalies: [],
        orphans: {},
      }),
    ),
  });
  const text = visibleText(html);

  assert.ok(text.includes("没有可检查的表"));
  assert.ok(text.includes("没有发现异常"));
  assert.equal(findButton(html, "修复全部"), undefined);
  assert.equal(findButton(html, "归档该账户"), undefined);
  assert.match(html, /data-slot="data-table"[^>]*data-state="empty"/);
});

test("DataHealthPage：修复 dry_run 读取中显示运行态文案并禁用修复入口", () => {
  const html = renderHealthPage({
    mutationPlan: {
      index: 0, // 第一个 useMutation = repairMutation
      variables: { tables: ["fund_flow"], mode: "dry_run" },
    },
  });
  const text = visibleText(html);

  assert.match(html, /data-slot="data-health-action-status"/);
  assert.ok(text.includes("正在读取修复计划…"));
  const repairAll = findButton(html, "修复全部");
  assert.ok(isButtonDisabled(repairAll));
  assert.ok(repairAll?.includes('aria-busy="true"'));
});

// ---------------------------------------------------------------------------
// 采集缺口：独立查询四态
// ---------------------------------------------------------------------------

test("SourceGapsCard：空态一句原因；暂停轮询时 refetchInterval=false", () => {
  resetRenderProbes();
  const emptyHtml = renderSsr(
    createElement(SourceGapsCard, { paused: true }),
    {
      router: false,
      queries: [[qk.dataHealth.gaps(), query(makeGaps({ count: 0, gaps: [] }))]],
    },
  );
  assert.ok(visibleText(emptyHtml).includes("0 条未解决"));
  assert.ok(visibleText(emptyHtml).includes("近 7 日没有未解决的采集缺口"));
  assert.ok(!emptyHtml.includes('data-slot="data-table"'));
  const options = recordedQueryOptions(qk.dataHealth.gaps());
  assert.equal(options?.refetchInterval, false, "确认框打开时暂停采集缺口轮询");
  assert.equal(options?.refetchOnWindowFocus, true);
});

test("SourceGapsCard：加载骨架与错误 ErrorState（可重试、翻译后文案）", () => {
  resetRenderProbes();
  const loadingHtml = renderSsr(
    createElement(SourceGapsCard),
    {
      router: false,
      queries: [
        [
          qk.dataHealth.gaps(),
          query(undefined, {
            data: undefined,
            status: "pending",
            isLoading: true,
            isPending: true,
            isFetching: true,
            isSuccess: false,
          }),
        ],
      ],
    },
  );
  assert.match(loadingHtml, /data-slot="table-skeleton"/);
  assert.ok(!loadingHtml.includes('data-slot="gaps-count"'));

  resetRenderProbes();
  const raw = "upstream stack trace";
  const errorHtml = renderSsr(createElement(SourceGapsCard), {
    router: false,
    queries: [
      [
        qk.dataHealth.gaps(),
        query(undefined, {
          data: undefined,
          error: httpError(raw, 503, "req-gaps-1"),
          status: "error",
          isLoading: false,
          isPending: false,
          isFetching: false,
          isSuccess: false,
          isError: true,
        }),
      ],
    ],
  });
  const errorText = visibleText(errorHtml);
  assert.match(errorHtml, /data-slot="error-state"/);
  assert.ok(errorText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(errorText.includes("请求 ID：req-gaps-1"));
  assert.ok(!errorText.includes(raw));
  assert.ok(findButton(errorHtml, "重试"));
});

// ---------------------------------------------------------------------------
// 修复结果 / 归档影响面
// ---------------------------------------------------------------------------

const OUTCOMES: AdminRepairOutcome[] = [
  {
    table: "fund_flow",
    kind: "recompute",
    ok: true,
    detail: "已重算 2 个交易日",
    missing_dates: ["2026-12-17", "2026-12-18"],
  },
  {
    table: "kline_daily",
    kind: "kline",
    ok: false,
    detail: "数据源超时",
    missing_dates: [],
  },
];

const SKIPPED: AdminSkippedRepair[] = [
  {
    anomaly: "资金账户 acc-123 疑似孤儿",
    severity: "warn",
    repair: { mode: "manual", reason: "需人工核对归属" },
    reason: "需人工核对归属",
    table: null,
  },
];

test("RepairResultCard：修复结果保留在页面上，可逐表回看并显式收起", () => {
  const html = renderSsr(
    createElement(RepairResultCard, {
      result: { outcomes: OUTCOMES, skipped: SKIPPED },
      onDismiss() {},
    }),
  );
  const text = visibleText(html);

  assert.match(html, /data-slot="repair-result"/);
  assert.ok(text.includes("修复结果"));
  assert.ok(text.includes("已执行的采集与重算结果，看板已刷新。"));
  assert.ok(findButton(html, "收起"), "结果区只能由用户显式收起");
  assert.equal((html.match(/data-slot="repair-outcome"/g) ?? []).length, 2);
  assert.ok(text.includes("成功"));
  assert.ok(text.includes("失败"));
  assert.ok(text.includes("fund_flow"));
  assert.ok(text.includes("重新计算"));
  assert.ok(text.includes("已重算 2 个交易日"));
  assert.ok(text.includes("kline_daily"));
  assert.ok(text.includes("回补个股日线"));
  assert.ok(text.includes("数据源超时"));
  assert.match(html, /data-slot="repair-skipped-list"/);
  assert.ok(text.includes("需要你决定 · 1"));
  assert.ok(text.includes("资金账户 acc-123 疑似孤儿"));
  assert.ok(text.includes("需人工核对归属"));
});

test("RepairResultCard：空修复结果用空态而不是空白", () => {
  const html = renderSsr(
    createElement(RepairResultCard, {
      result: { outcomes: [], skipped: [] },
      onDismiss() {},
    }),
  );
  const text = visibleText(html);

  assert.match(html, /data-slot="empty-state"/);
  assert.ok(text.includes("没有要修的表"));
  assert.ok(!html.includes('data-slot="repair-skipped-list"'));
});

test("ArchiveImpact：预览说明只写 archived_at 不删行，拒绝时给可见原因", () => {
  const basePreview: AdminArchiveResult["preview"] = {
    account_id: "acc-123",
    principal_id: null,
    name: "",
    cash: "1234.50",
    frozen_cash: "0.00",
    open_positions: [{ code: "600519", qty_total: "100" }],
    deletes_rows: false,
    would_archive_rows: 1,
    active_accounts_before: 3,
    active_accounts_after: 3,
  };
  const allowedHtml = renderSsr(
    createElement(ArchiveImpact, {
      result: {
        applied: false,
        dry_run: true,
        allowed: true,
        refusal: null,
        preview: basePreview,
      },
    }),
  );
  const allowedText = visibleText(allowedHtml);
  assert.ok(
    allowedText.includes("只写 archived_at，不删除任何一行；资金与流水都留着，可恢复。"),
  );
  assert.ok(allowedText.includes("归属 未命名 · principal 缺失"));
  assert.ok(allowedText.includes("现金 ¥1234.50"));
  assert.ok(allowedText.includes("冻结 ¥0.00"));
  assert.ok(allowedText.includes("未平仓持仓 1"));
  assert.ok(allowedText.includes("有效账户 3 → 3"));
  assert.ok(allowedText.includes("删除行数 0"));
  assert.ok(!allowedHtml.includes('data-slot="archive-refusal"'));

  const refusedHtml = renderSsr(
    createElement(ArchiveImpact, {
      result: {
        applied: false,
        dry_run: true,
        allowed: false,
        refusal: "该账户还有未平仓持仓",
        preview: {
          ...basePreview,
          active_accounts_after: 3,
          deletes_rows: true,
        },
      },
    }),
  );
  const refusedText = visibleText(refusedHtml);
  assert.match(refusedHtml, /data-slot="archive-refusal"[^>]*role="alert"/);
  assert.ok(refusedText.includes("该账户还有未平仓持仓"));
  assert.ok(refusedText.includes("删除行数 有"));
});

// 防止测试文件误清空其他测试需要的模块桩；本文件仅在自身进程动态加载页面。
test.after(() => {
  clearSsrModuleStubs();
});
