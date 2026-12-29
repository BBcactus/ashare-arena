/**
 * T2.10 任务管理页测试（`/admin-v2/tasks`，parity #19）。
 *
 * 覆盖验收点：
 * - 旧语义文案逐字保留（「已触发 sync_marketdata：已经开始跑一轮，原定计划不变」等 toast、
 *   确认框标题/说明/按钮、暂停恢复原因、错误前缀）；
 * - `?tab=tasks|runs`；执行历史筛选 `task` + 分页 `page` 进 URL，总览深链
 *   `?tab=runs&task=<slug>` 直接命中筛选；
 * - 调度任务 DataTable：立即执行/暂停/恢复按 canRun/canPause/busy，确认 Dialog，错误就近 + `role="alert"`；
 * - 执行历史：错误行重跑、只读隐藏写操作、空态区分筛选、旧数据刷新失败保留旧表 + 「非最新」；
 * - 轮询：任务 15s、历史 30s，确认框打开时暂停（`refetchInterval=false`），Header `LastUpdated`；
 * - 四态：加载骨架 / 错误带 request_id / 空态 / 只读；
 * - aria：icon 按钮有 aria-label、输入有 aria-label、h1 唯一、错误 `role="alert"` 就近；
 * - 纯函数：时间/耗时/结果摘要、权限禁用原因、请求参数、行错误匹配。
 *
 * SSR 桩：Dialog / Tooltip / sonner / `@/lib/admin-api` / `@tanstack/react-query`。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  query,
  renderSsr,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import type {
  AdminTask,
  AdminTaskHistoryPage,
  AdminTaskList,
  AdminTaskRunRow,
} from "@/lib/admin-api";
import type { AdminPermissionPrincipal } from "../api/permissions";
import type { TaskHistoryFilter } from "../pages/tasks/tasks-model";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function stub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// ConfirmDialog 依赖 Dialog：SSR 下按 open 门控渲染内容。
stub(
  "@/components/ui/dialog",
  `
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

stub(
  "@/components/ui/tooltip",
  `
export function TooltipProvider({ children }) {
  return h(React.Fragment, null, children);
}
export function Tooltip({ children }) {
  return h(React.Fragment, null, children);
}
export function TooltipTrigger({ children, asChild }) {
  return asChild && React.isValidElement(children)
    ? children
    : h("span", null, children);
}
export function TooltipContent({ children, ...rest }) {
  const { side, align, sideOffset, ...dom } = rest;
  return h("div", { "data-stub": "tooltip-content", ...dom }, children);
}
`,
);

stub(
  "@/components/ui/popover",
  `
export function Popover({ children }) {
  return h(React.Fragment, null, children);
}
export function PopoverTrigger({ children, asChild }) {
  return asChild && React.isValidElement(children)
    ? children
    : h("span", null, children);
}
export function PopoverContent({ children, ...rest }) {
  const { side, align, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

stub(
  "sonner",
  "export const toast = { success() {}, error() {}, message() {}, warning() {} }; export default toast;",
);

stub(
  "@/lib/admin-api",
  `
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: async () => null,
  retry: false,
  staleTime: 30000,
};
export async function listAdminTasks() { return undefined; }
export async function listAdminTaskHistory() { return undefined; }
export async function runAdminTask() { return undefined; }
export async function pauseAdminTask() { return undefined; }
export async function resumeAdminTask() { return undefined; }
`,
);

// 假 React Query：读 helper 预置结果（按对象键排序规范化），记录每次 useQuery 选项，
// 允许模拟某个 mutation 处于 pending（hover/禁用态）。
stub(
  "@tanstack/react-query",
  `
const canonicalize = (value) => {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    const record = value;
    return Object.fromEntries(
      Object.keys(record)
        .sort()
        .map((key) => [key, canonicalize(record[key])]),
    );
  }
  return value === undefined ? null : value;
};

const keyId = (queryKey) => JSON.stringify(canonicalize(queryKey));

const lookup = (queryKey) => {
  const state = globalThis.__adminV2Ssr;
  const queries = state ? state.queries : {};
  const id = keyId(queryKey);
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
export const useIsFetching = () => 0;
export const useIsMutating = () => 0;
`,
);

test.after(clearSsrModuleStubs);

const { TasksPage } = await import("../pages/tasks/TasksPage.tsx");
const { TasksTab } = await import("../pages/tasks/TasksTab.tsx");
const { RunsTab } = await import("../pages/tasks/RunsTab.tsx");
const { TaskActionConfirmDialog, TaskTruncatedText } =
  await import("../pages/tasks/TaskFeedback.tsx");
const model = await import("../pages/tasks/tasks-model.ts");
const { liveQueryOptions } = await import("../api/use-live-query.ts");
const { qk } = await import("../api/query-keys.ts");

const {
  TASKS_POLL_INTERVAL_MS,
  TASK_HISTORY_POLL_INTERVAL_MS,
  TASK_HISTORY_PAGE_SIZE,
  TASK_HISTORY_KEYWORD_PARAM,
  TASK_HISTORY_SCHEMA,
  TASK_TABS,
  TASK_CONFIRM_SPEC,
  TASK_PERMISSIONS,
  buildTaskHistoryQuery,
  formatTaskDuration,
  formatTaskWhen,
  resolveTaskTab,
  runDisabledReason,
  summarizeTaskResult,
  taskActionFailureMessage,
  taskActionHint,
  taskActionSuccessToast,
  taskConfirmDialogError,
  taskConfirmImpact,
  taskHistoryEmptyMessage,
  taskHistoryParams,
  taskLastRunDetail,
  taskPollIntervalMs,
  taskRefreshFailureMessage,
  taskRowActionError,
  taskRunActionError,
  taskRunResultText,
  taskToggleReason,
  toggleDisabledReason,
} = model;

// ---------------------------------------------------------------------------
// 探针与夹具
// ---------------------------------------------------------------------------

interface QueryRecord {
  queryKey?: readonly unknown[];
  refetchInterval?: number | false | ((...args: unknown[]) => unknown);
  refetchOnWindowFocus?: boolean | ((...args: unknown[]) => boolean);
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

function recordedQueryOptions(
  key: readonly unknown[],
): QueryRecord | undefined {
  const wanted = JSON.stringify(key);
  const matches = (globalWithProbes().__adminV2QueryOptions ?? []).filter(
    (options) => JSON.stringify(options.queryKey) === wanted,
  );
  return matches[matches.length - 1];
}

function visibleText(html: string): string {
  return html
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<[^>]*>/g, " ")
    .replace(/&[^;]+;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function buttons(html: string): string[] {
  return html.match(/<button\b[^>]*>[\s\S]*?<\/button>/g) ?? [];
}

function findButtonByText(html: string, label: string): string | undefined {
  return buttons(html).find((button) => visibleText(button).includes(label));
}

function findButtonByAriaLabel(
  html: string,
  ariaLabel: string,
): string | undefined {
  return buttons(html).find((button) =>
    button.includes(`aria-label="${ariaLabel}"`),
  );
}

function isButtonDisabled(button: string | undefined): boolean {
  if (!button) return false;
  const openTag = button.slice(0, button.indexOf(">") + 1);
  return /\sdisabled(?:=""|(?=\s|>))/.test(openTag);
}

function assertInputsAccessible(html: string): void {
  const inputs = html.match(/<(?:input|textarea)\b[^>]*>/g) ?? [];
  for (const tag of inputs) {
    if (/type="hidden"/.test(tag)) continue;
    if (/aria-label="[^"]+"/.test(tag)) continue;
    if (/\bid="[^"]+"/.test(tag)) continue;
    assert.fail(
      `输入控件缺少可访问名称（aria-label 或 label htmlFor）：${tag}`,
    );
  }
}

function assertButtonsAccessible(html: string): void {
  for (const button of buttons(html)) {
    const open = button.slice(0, button.indexOf(">") + 1);
    if (/aria-label="[^"]+"/.test(open)) continue;
    const inner = button
      .replace(/^<button\b[^>]*>/, "")
      .replace(/<\/button>$/, "")
      .replace(/<[^>]*>/g, "")
      .replace(/&[^;]+;/g, "")
      .trim();
    if (inner.length > 0) continue;
    assert.fail(`按钮缺少文本或 aria-label：${button.slice(0, 180)}`);
  }
}

const FULL_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "operator" },
  permissions: ["task:job:read", "task:job:run", "task:job:pause"],
};
const RUN_ONLY_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "operator" },
  permissions: ["task:job:read", "task:job:run"],
};
const PAUSE_ONLY_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "operator" },
  permissions: ["task:job:read", "task:job:pause"],
};
const READ_ONLY_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "viewer" },
  permissions: ["task:job:read"],
};

const TASK_SYNC: AdminTask = {
  name: "sync_marketdata",
  kind: "daily",
  schedule: "15:05",
  enabled: true,
  running: false,
  next_run: "2026-12-21T07:05:00+00:00",
  last: {
    state: "ok",
    trigger: "schedule",
    started_at: "2026-12-18T07:05:00+00:00",
    finished_at: "2026-12-18T07:05:01.200+00:00",
    duration_ms: 1200,
    result: "synced 10 rows",
    error: null,
  },
};
const TASK_PAUSED: AdminTask = {
  name: "auction_snapshot",
  kind: "interval",
  schedule: "every 30s",
  enabled: false,
  running: false,
  next_run: null,
  last: {
    state: "error",
    trigger: "manual",
    started_at: "2026-12-18T01:30:00+00:00",
    finished_at: null,
    duration_ms: 850,
    result: null,
    error: "upstream timeout",
  },
};
const TASK_RUNNING: AdminTask = {
  name: "matcher_loop",
  kind: "matcher",
  schedule: "every 3s",
  enabled: true,
  running: true,
  next_run: "2026-12-18T08:30:03+00:00",
  last: {
    state: "running",
    trigger: "schedule",
    started_at: "2026-12-18T08:30:00+00:00",
    finished_at: null,
    duration_ms: null,
    result: null,
    error: null,
  },
};

function makeTaskList(
  items: AdminTask[] = [TASK_SYNC, TASK_PAUSED, TASK_RUNNING],
): AdminTaskList {
  return { items, server_time: "2026-12-18T08:30:00+00:00" };
}

const RUN_ERROR: AdminTaskRunRow = {
  id: 101,
  task_name: "sync_marketdata",
  status: "error",
  trigger: "schedule",
  started_at: "2026-12-18T07:05:00+00:00",
  finished_at: "2026-12-18T07:05:01.500+00:00",
  duration_ms: 1500,
  result: null,
  error: "upstream 500 connection refused",
};
const RUN_OK: AdminTaskRunRow = {
  id: 102,
  task_name: "sync_marketdata",
  status: "ok",
  trigger: "manual",
  started_at: "2026-12-18T06:00:00+00:00",
  finished_at: "2026-12-18T06:01:05+00:00",
  duration_ms: 65_000,
  result: { rows: 42 },
  error: null,
};

function makeHistoryPage(
  items: AdminTaskRunRow[] = [RUN_ERROR, RUN_OK],
  overrides: Partial<AdminTaskHistoryPage> = {},
): AdminTaskHistoryPage {
  return {
    name: null,
    items,
    pagination: {
      page: 1,
      page_size: 50,
      total: items.length,
      total_pages: 1,
    },
    ...overrides,
  };
}

function serverError(
  message = "boom",
  requestId = "req-607",
  status = 500,
): Error {
  return Object.assign(new Error(message), { status, request_id: requestId });
}

const FIXED_UPDATED_AT = Date.UTC(2026, 11, 18, 8, 25, 0);

interface RenderPageOptions {
  readonly path?: string;
  readonly principal?: AdminPermissionPrincipal;
  readonly tasksResult?: QueryStubResult<AdminTaskList | undefined>;
  readonly historyResult?: QueryStubResult<AdminTaskHistoryPage | undefined>;
  readonly historyFilter?: TaskHistoryFilter;
  readonly mutationPlan?: MutationProbe | null;
  readonly dataUpdatedAt?: number;
}

function renderTasksPage(options: RenderPageOptions = {}): string {
  resetRenderProbes(options.mutationPlan ?? null);
  const principal = options.principal ?? FULL_PRINCIPAL;
  const dataUpdatedAt = options.dataUpdatedAt ?? FIXED_UPDATED_AT;
  const tasksResult =
    options.tasksResult ?? query(makeTaskList(), { dataUpdatedAt });
  const historyFilter = options.historyFilter ?? buildTaskHistoryQuery("", 1);
  const historyResult =
    options.historyResult ?? query(makeHistoryPage(), { dataUpdatedAt });
  return renderSsr(createElement(TasksPage), {
    initialEntries: [options.path ?? "/admin-v2/tasks"],
    queries: [
      [["admin", "me"], query(principal)],
      [qk.tasks.list(), tasksResult],
      [qk.tasks.history(historyFilter), historyResult],
    ],
  });
}

// ---------------------------------------------------------------------------
// 纯函数：旧语义 / 时间 / 参数 / 错误匹配
// ---------------------------------------------------------------------------

test("旧语义文案逐字保留：成功 toast / 失败前缀 / 暂停恢复原因 / 确认框", () => {
  assert.equal(
    taskActionSuccessToast("run", "sync_marketdata"),
    "已触发 sync_marketdata：已经开始跑一轮，原定计划不变",
  );
  assert.equal(
    taskActionSuccessToast("pause", "sync_marketdata"),
    "已暂停 sync_marketdata：正在跑的一轮会跑完，之后不再触发",
  );
  assert.equal(
    taskActionSuccessToast("resume", "sync_marketdata"),
    "已恢复 sync_marketdata：按原计划继续触发",
  );

  assert.equal(taskToggleReason("pause"), "后台任务暂停");
  assert.equal(taskToggleReason("resume"), "后台任务恢复");

  assert.equal(
    taskActionFailureMessage("run", serverError()),
    "执行失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    taskActionFailureMessage("pause", serverError()),
    "操作失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    taskActionFailureMessage("resume", serverError("任务不存在", "r", 404)),
    "操作失败：找不到对应的记录，可能已经被删除",
  );

  assert.equal(TASK_CONFIRM_SPEC.run.title, "立即执行？");
  assert.equal(TASK_CONFIRM_SPEC.run.detail, "会马上跑一轮，原定计划不变。");
  assert.equal(TASK_CONFIRM_SPEC.pause.title, "暂停任务？");
  assert.equal(
    TASK_CONFIRM_SPEC.pause.detail,
    "正在跑的一轮会跑完，之后不再触发；历史保留。",
  );
  assert.equal(TASK_CONFIRM_SPEC.resume.title, "恢复任务？");
  assert.equal(TASK_CONFIRM_SPEC.resume.detail, "恢复后按原计划继续触发。");
  assert.equal(
    taskConfirmImpact("run", "sync_marketdata"),
    "sync_marketdata · 会马上跑一轮，原定计划不变。",
  );
});

test("时间、耗时、结果摘要与最近一次详情对齐旧页", () => {
  assert.equal(formatTaskWhen(null), "—");
  assert.equal(formatTaskWhen(""), "—");
  assert.equal(formatTaskWhen("2026-12-21T07:05:00+00:00"), "2026-12-21 15:05");
  assert.equal(formatTaskWhen("2026-12-18T01:30:00+00:00"), "2026-12-18 09:30");

  assert.equal(formatTaskDuration(null), "—");
  assert.equal(formatTaskDuration(undefined), "—");
  assert.equal(formatTaskDuration(850), "850ms");
  assert.equal(formatTaskDuration(1200), "1.2s");
  assert.equal(formatTaskDuration(65_000), "1min");

  assert.equal(summarizeTaskResult(null), "—");
  assert.equal(summarizeTaskResult(undefined), "—");
  assert.equal(summarizeTaskResult("synced 10 rows"), "synced 10 rows");
  assert.equal(summarizeTaskResult({}), "—");
  assert.equal(summarizeTaskResult({ rows: 42 }), '{"rows":42}');
  // 字符串结果原样返回不截断；对象 JSON 超过 90 字符才截断
  const longString = "x".repeat(120);
  assert.equal(summarizeTaskResult(longString), longString);
  const longJson = summarizeTaskResult({ note: "x".repeat(120) });
  assert.equal(longJson.length, 91);
  assert.ok(longJson.endsWith("…"));

  assert.equal(taskLastRunDetail(null), "");
  assert.equal(
    taskLastRunDetail({
      state: "error",
      error: "upstream timeout",
      result: { rows: 1 },
    }),
    "upstream timeout",
  );
  assert.equal(
    taskLastRunDetail({ state: "ok", result: "synced 10 rows", error: null }),
    "synced 10 rows",
  );
  assert.equal(
    taskLastRunDetail({ state: "ok", result: null, error: "stale warning" }),
    "stale warning",
  );
  assert.equal(taskLastRunDetail({ state: "never" }), "");
});

test("权限禁用原因 / 查询参数 / tab 与轮询 / URL schema", () => {
  const gate = { canRun: true, canPause: true, busy: false };
  assert.equal(runDisabledReason(TASK_SYNC, gate), null);
  assert.equal(toggleDisabledReason(gate), null);
  assert.equal(
    runDisabledReason(TASK_RUNNING, gate),
    "任务正在运行，结束后再执行",
  );
  assert.equal(
    runDisabledReason(TASK_SYNC, { ...gate, busy: true }),
    "另一个任务操作正在进行",
  );
  assert.equal(
    toggleDisabledReason({ ...gate, busy: true }),
    "另一个任务操作正在进行",
  );
  assert.equal(
    runDisabledReason(TASK_SYNC, { ...gate, canRun: false }),
    "缺少 task:job:run 权限",
  );
  assert.equal(
    toggleDisabledReason({ ...gate, canPause: false }),
    "缺少 task:job:pause 权限",
  );
  assert.equal(
    taskActionHint("run", TASK_SYNC, gate),
    "立即执行一轮，不改计划",
  );
  assert.equal(
    taskActionHint("run", TASK_RUNNING, gate),
    "任务正在运行，结束后再执行",
  );
  assert.equal(
    taskActionHint("pause", TASK_SYNC, gate),
    "暂停后不再按计划触发",
  );
  assert.equal(
    taskActionHint("resume", TASK_PAUSED, gate),
    "恢复后按原计划继续触发",
  );

  assert.deepEqual(buildTaskHistoryQuery("  sync_marketdata  ", 2), {
    name: "sync_marketdata",
    page: 2,
    pageSize: TASK_HISTORY_PAGE_SIZE,
  });
  assert.deepEqual(buildTaskHistoryQuery("   ", 0), {
    page: 1,
    pageSize: TASK_HISTORY_PAGE_SIZE,
  });
  assert.equal(TASK_HISTORY_PAGE_SIZE, 50);
  assert.deepEqual(taskHistoryParams(buildTaskHistoryQuery("sync", 3)), {
    name: "sync",
    page: 3,
    pageSize: 50,
  });
  assert.deepEqual(taskHistoryParams(buildTaskHistoryQuery("", 1)), {
    page: 1,
    pageSize: 50,
  });

  assert.equal(TASKS_POLL_INTERVAL_MS, 15_000);
  assert.equal(TASK_HISTORY_POLL_INTERVAL_MS, 30_000);
  assert.equal(taskPollIntervalMs("tasks"), 15_000);
  assert.equal(taskPollIntervalMs("runs"), 30_000);
  assert.equal(TASK_HISTORY_KEYWORD_PARAM, "task");
  assert.equal(TASK_HISTORY_SCHEMA.keywordParam, "task");
  assert.deepEqual(
    TASK_TABS.map((tab) => tab.value),
    ["tasks", "runs"],
  );
  assert.deepEqual(
    TASK_TABS.map((tab) => tab.label),
    ["任务", "执行历史"],
  );
  assert.equal(resolveTaskTab(null), "tasks");
  assert.equal(resolveTaskTab("history"), "tasks");
  assert.equal(resolveTaskTab("runs"), "runs");
  assert.equal(resolveTaskTab("tasks"), "tasks");

  assert.equal(taskHistoryEmptyMessage(""), "还没有执行记录");
  assert.equal(taskHistoryEmptyMessage(" sync "), "没有符合条件的执行记录");
  assert.equal(taskRunResultText(RUN_ERROR), "upstream 500 connection refused");
  assert.equal(taskRunResultText(RUN_OK), '{"rows":42}');
  assert.equal(
    taskRefreshFailureMessage(serverError()),
    "刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    taskConfirmDialogError(
      {
        action: "run",
        taskName: "sync_marketdata",
        message: "执行失败：服务暂时不可用，请稍后重试",
      },
      { action: "run", task: TASK_SYNC },
    ),
    "执行失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    taskConfirmDialogError(
      {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 101,
        message: "失败",
      },
      { action: "run", task: TASK_SYNC, rowId: 102 },
    ),
    null,
  );
  assert.equal(
    taskRowActionError(
      { action: "run", taskName: "sync_marketdata", message: "执行失败：x" },
      "sync_marketdata",
    )?.message,
    "执行失败：x",
  );
  assert.equal(
    taskRowActionError(
      {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 101,
        message: "失败",
      },
      "sync_marketdata",
    ),
    null,
  );
  assert.ok(
    taskRunActionError(
      {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 101,
        message: "失败",
      },
      { id: 101, task_name: "sync_marketdata" },
    ),
  );
  assert.equal(
    taskRunActionError(
      {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 101,
        message: "失败",
      },
      { id: 102, task_name: "sync_marketdata" },
    ),
    null,
  );
  assert.equal(TASK_PERMISSIONS.run, "task:job:run");
  assert.equal(TASK_PERMISSIONS.pause, "task:job:pause");
  assert.equal(TASK_PERMISSIONS.read, "task:job:read");
});

// ---------------------------------------------------------------------------
// 确认框与截断文本（直接渲染子组件）
// ---------------------------------------------------------------------------

test("确认框：三种动作逐字保留旧文案，错误在框内 role=alert，pending 时禁用按钮", () => {
  for (const action of ["run", "pause", "resume"] as const) {
    resetRenderProbes();
    const html = renderSsr(
      createElement(TaskActionConfirmDialog, {
        pending: { action, task: TASK_SYNC },
        error: null,
        isPending: false,
        onCancel() {},
        onConfirm() {},
      }),
      { queries: [] },
    );
    const text = visibleText(html);
    assert.ok(text.includes(TASK_CONFIRM_SPEC[action].title));
    assert.ok(
      text.includes(`sync_marketdata · ${TASK_CONFIRM_SPEC[action].detail}`),
    );
    assert.ok(findButtonByText(html, "取消"));
    const confirm = findButtonByText(html, "确认");
    assert.ok(confirm);
    assert.equal(isButtonDisabled(confirm), false);
    assert.equal(html.includes("confirm-dialog-error"), false);
  }

  resetRenderProbes();
  const errorHtml = renderSsr(
    createElement(TaskActionConfirmDialog, {
      pending: { action: "run", task: TASK_SYNC },
      error: "执行失败：服务暂时不可用，请稍后重试",
      isPending: false,
      onCancel() {},
      onConfirm() {},
    }),
    { queries: [] },
  );
  assert.match(errorHtml, /data-slot="confirm-dialog-error"[^>]*role="alert"/);
  assert.ok(
    visibleText(errorHtml).includes("执行失败：服务暂时不可用，请稍后重试"),
  );

  resetRenderProbes();
  const pendingHtml = renderSsr(
    createElement(TaskActionConfirmDialog, {
      pending: { action: "pause", task: TASK_SYNC },
      error: null,
      isPending: true,
      onCancel() {},
      onConfirm() {},
    }),
    { queries: [] },
  );
  assert.match(pendingHtml, /data-stub="dialog-content"/);
  const pendingButton = findButtonByText(pendingHtml, "执行中…");
  assert.ok(pendingButton);
  assert.equal(isButtonDisabled(pendingButton), true);
  assert.equal(isButtonDisabled(findButtonByText(pendingHtml, "取消")), true);
  assert.equal(findButtonByText(pendingHtml, "确认"), undefined);

  resetRenderProbes();
  const closed = renderSsr(
    createElement(TaskActionConfirmDialog, {
      pending: null,
      error: "执行失败：不应显示",
      isPending: false,
      onCancel() {},
      onConfirm() {},
    }),
    { queries: [] },
  );
  assert.equal(closed, "");
});

test("截断文本用 Tooltip 说明完整内容，不靠裸 title", () => {
  resetRenderProbes();
  const html = renderSsr(
    createElement(TaskTruncatedText, {
      text: "upstream 500 connection refused",
    }),
    { queries: [], router: false },
  );
  assert.equal(html.includes(" title="), false);
  assert.match(html, /data-stub="tooltip-content"/);
  assert.ok(visibleText(html).includes("upstream 500 connection refused"));
});

// ---------------------------------------------------------------------------
// 任务页：页头 / tab / 调度任务
// ---------------------------------------------------------------------------

test("任务页：h1 唯一、tabs、任务表状态列与旧文案、按钮权限与禁用原因", () => {
  const html = renderTasksPage();
  assert.equal((html.match(/<h1\b/g) ?? []).length, 1);
  assert.match(html, /data-slot="tasks-page"/);
  assert.match(html, /data-slot="tasks-card"/);
  assert.equal(html.includes('data-slot="runs-card"'), false);
  assert.equal(html.includes('data-slot="confirm-dialog"'), false);

  const text = visibleText(html);
  assert.ok(text.includes("任务管理"));
  assert.ok(text.includes("任务"));
  assert.ok(text.includes("执行历史"));

  // 调度任务表头与行内容
  assert.ok(text.includes("调度任务"));
  assert.ok(text.includes("sync_marketdata"));
  assert.ok(text.includes("auction_snapshot"));
  assert.ok(text.includes("matcher_loop"));
  assert.ok(text.includes("每日"));
  assert.ok(text.includes("节律"));
  assert.ok(text.includes("撮合"));
  assert.ok(text.includes("已暂停"));
  assert.ok(text.includes("运行中"));
  assert.ok(text.includes("15:05"));
  assert.ok(text.includes("2026-12-21 15:05"));
  assert.ok(text.includes("every 30s"));
  assert.ok(text.includes("成功"));
  assert.ok(text.includes("失败"));
  assert.ok(text.includes("1.2s"));
  assert.ok(text.includes("850ms"));
  assert.ok(text.includes("synced 10 rows"));
  assert.ok(text.includes("upstream timeout"));
  assert.ok(text.includes("15:05")); // 最近完成时间（HH:mm）
  assert.match(
    html,
    /class="[^"]*opacity-60[^"]*"[^>]*aria-label="任务 auction_snapshot"|aria-label="任务 auction_snapshot"[^>]*class="[^"]*opacity-60/,
  );

  // 操作按钮：执行 / 暂停 / 恢复，aria-label 带任务名
  const runSync = findButtonByAriaLabel(html, "执行 sync_marketdata");
  assert.ok(runSync);
  assert.equal(isButtonDisabled(runSync), false);
  assert.equal(
    isButtonDisabled(findButtonByAriaLabel(html, "暂停 sync_marketdata")),
    false,
  );
  assert.equal(
    isButtonDisabled(findButtonByAriaLabel(html, "执行 matcher_loop")),
    true,
  );
  assert.equal(
    isButtonDisabled(findButtonByAriaLabel(html, "暂停 matcher_loop")),
    false,
  );
  const resumePaused = findButtonByAriaLabel(html, "恢复 auction_snapshot");
  assert.ok(resumePaused);
  assert.equal(isButtonDisabled(resumePaused), false);
  assert.equal(findButtonByAriaLabel(html, "暂停 auction_snapshot"), undefined);
  // 禁用原因通过 Tooltip 给出（不是裸 title）
  assert.ok(text.includes("任务正在运行，结束后再执行"));
  assert.ok(text.includes("暂停后不再按计划触发"));
  assert.ok(text.includes("恢复后按原计划继续触发"));
  assert.equal(html.includes('title="synced 10 rows"'), false);
  assert.equal(html.includes('title="upstream timeout"'), false);

  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("任务表只读权限不渲染写操作列；仅 run / 仅 pause 权限只渲染对应按钮", () => {
  const readOnly = renderTasksPage({ principal: READ_ONLY_PRINCIPAL });
  assert.equal(
    findButtonByAriaLabel(readOnly, "执行 sync_marketdata"),
    undefined,
  );
  assert.equal(
    findButtonByAriaLabel(readOnly, "暂停 sync_marketdata"),
    undefined,
  );
  assert.equal(
    findButtonByAriaLabel(readOnly, "恢复 auction_snapshot"),
    undefined,
  );
  assert.equal(visibleText(readOnly).includes("操作"), false);
  assertButtonsAccessible(readOnly);

  const runOnly = renderTasksPage({ principal: RUN_ONLY_PRINCIPAL });
  assert.ok(findButtonByAriaLabel(runOnly, "执行 sync_marketdata"));
  assert.equal(
    findButtonByAriaLabel(runOnly, "暂停 sync_marketdata"),
    undefined,
  );
  assert.equal(
    findButtonByAriaLabel(runOnly, "恢复 auction_snapshot"),
    undefined,
  );

  const pauseOnly = renderTasksPage({ principal: PAUSE_ONLY_PRINCIPAL });
  assert.equal(
    findButtonByAriaLabel(pauseOnly, "执行 sync_marketdata"),
    undefined,
  );
  assert.ok(findButtonByAriaLabel(pauseOnly, "暂停 sync_marketdata"));
  assert.ok(findButtonByAriaLabel(pauseOnly, "恢复 auction_snapshot"));
});

test("任务表 busy（mutation pending）禁用全部操作按钮并说明原因", () => {
  const html = renderTasksPage({
    mutationPlan: { index: 0, variables: undefined },
  });
  const runSync = findButtonByAriaLabel(html, "执行 sync_marketdata");
  assert.ok(runSync);
  assert.equal(isButtonDisabled(runSync), true);
  assert.equal(
    isButtonDisabled(findButtonByAriaLabel(html, "暂停 sync_marketdata")),
    true,
  );
  assert.equal(
    isButtonDisabled(findButtonByAriaLabel(html, "恢复 auction_snapshot")),
    true,
  );
  assert.ok(visibleText(html).includes("另一个任务操作正在进行"));
});

// ---------------------------------------------------------------------------
// 任务页：加载 / 错误 / 旧数据 / 空态
// ---------------------------------------------------------------------------

test("任务表四态：加载骨架 / 初始错误带 request_id + 重试 / 旧数据保留 + 非最新 / 空态", () => {
  const loading = renderTasksPage({
    tasksResult: query<AdminTaskList | undefined>(undefined, {
      data: undefined,
      isLoading: true,
      isPending: true,
      status: "pending",
      isSuccess: false,
    }),
  });
  assert.match(loading, /data-slot="table-skeleton"/);
  assert.equal(visibleText(loading).includes("sync_marketdata"), false);

  const failed = renderTasksPage({
    tasksResult: query<AdminTaskList | undefined>(undefined, {
      data: undefined,
      error: serverError("原始异常不能直接漏出", "req-607"),
      status: "error",
      isError: true,
      isSuccess: false,
    }),
  });
  assert.match(
    failed,
    /data-slot="error-state"[^>]*role="alert"|role="alert"[^>]*data-slot="error-state"/,
  );
  const failedText = visibleText(failed);
  assert.ok(failedText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(failedText.includes("req-607"));
  assert.equal(failedText.includes("原始异常不能直接漏出"), false);
  assert.ok(findButtonByText(failed, "重试"));
  assertButtonsAccessible(failed);

  const stale = renderTasksPage({
    tasksResult: query(makeTaskList(), {
      dataUpdatedAt: FIXED_UPDATED_AT,
      error: serverError("刷新失败", "req-608"),
      isError: true,
    }),
  });
  const staleText = visibleText(stale);
  assert.ok(
    staleText.includes(
      "刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试",
    ),
  );
  assert.ok(staleText.includes("req-608"));
  assert.ok(staleText.includes("非最新"));
  assert.ok(staleText.includes("sync_marketdata"));
  assert.ok(findButtonByText(stale, "重试"));
  assert.equal(stale.includes('data-slot="data-table-error"'), false);

  const empty = renderTasksPage({
    tasksResult: query(makeTaskList([]), { dataUpdatedAt: FIXED_UPDATED_AT }),
  });
  assert.match(empty, /data-slot="empty-state"/);
  assert.ok(visibleText(empty).includes("还没有登记调度任务"));
  assert.equal(visibleText(empty).includes("操作"), false);
  assertButtonsAccessible(empty);
});

// ---------------------------------------------------------------------------
// 任务页：执行历史
// ---------------------------------------------------------------------------

test("执行历史深链：?tab=runs&task=<slug>&page=2 命中 URL 筛选与分页，错误行可重跑", () => {
  const filter = buildTaskHistoryQuery("sync_marketdata", 2);
  const history = makeHistoryPage([RUN_ERROR, RUN_OK], {
    name: "sync_marketdata",
    pagination: { page: 2, page_size: 50, total: 62, total_pages: 2 },
  });
  const html = renderTasksPage({
    path: "/admin-v2/tasks?tab=runs&task=sync_marketdata&page=2",
    historyFilter: filter,
    historyResult: query(history, { dataUpdatedAt: FIXED_UPDATED_AT }),
  });

  assert.match(html, /data-slot="runs-card"/);
  assert.equal(html.includes('data-slot="tasks-card"'), false);
  assert.equal((html.match(/<h1\b/g) ?? []).length, 1);

  const text = visibleText(html);
  assert.ok(text.includes("执行历史"));
  // 筛选输入回填 keyword，带 aria-label 与旧 placeholder
  assert.match(
    html,
    /<input[^>]*placeholder="任务名"[^>]*aria-label="按任务名筛选"[^>]*value="sync_marketdata"/,
  );
  assert.ok(findButtonByText(html, "重置"));

  // 行内容
  assert.ok(text.includes("2026-12-18 15:05"));
  assert.ok(text.includes("sync_marketdata"));
  assert.ok(text.includes("定时"));
  assert.ok(text.includes("手动"));
  assert.ok(text.includes("失败"));
  assert.ok(text.includes("成功"));
  assert.ok(text.includes("1.5s"));
  assert.ok(text.includes("1min"));
  assert.ok(text.includes("upstream 500 connection refused"));
  assert.ok(text.includes("rows"));
  assert.match(html, /bg-destructive\/5/);
  assert.match(html, /text-destructive/);

  // 只有 error 行有「重跑」
  const rerun = findButtonByAriaLabel(html, "重跑 sync_marketdata");
  assert.ok(rerun);
  assert.equal(isButtonDisabled(rerun), false);
  // DataTable 同时渲染桌面表格与移动卡片两份 DOM，所以错误行各出现一次按钮
  assert.equal(
    (html.match(/aria-label="重跑 sync_marketdata"/g) ?? []).length,
    2,
  );

  // 分页进 URL：查询 key 使用 name + page=2，30s 轮询
  const options = recordedQueryOptions(qk.tasks.history(filter));
  assert.ok(options);
  assert.equal(options.refetchInterval, TASK_HISTORY_POLL_INTERVAL_MS);
  assert.equal(options.refetchOnWindowFocus, true);
  assert.ok(text.includes("共 62 条") || text.includes("第 2/2 页"));

  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("执行历史：只读不渲染重跑；任务不存在不渲染重跑；空态区分筛选", () => {
  const readOnly = renderTasksPage({
    path: "/admin-v2/tasks?tab=runs&task=sync_marketdata",
    principal: READ_ONLY_PRINCIPAL,
    historyFilter: buildTaskHistoryQuery("sync_marketdata", 1),
    historyResult: query(makeHistoryPage(), {
      dataUpdatedAt: FIXED_UPDATED_AT,
    }),
  });
  assert.equal(
    findButtonByAriaLabel(readOnly, "重跑 sync_marketdata"),
    undefined,
  );
  assert.equal(visibleText(readOnly).includes("操作"), false);
  assertButtonsAccessible(readOnly);

  resetRenderProbes();
  const noTaskHtml = renderSsr(
    createElement(RunsTab, {
      history: makeHistoryPage([RUN_ERROR]),
      tasks: [TASK_PAUSED],
      keyword: "",
      page: 1,
      hasActiveFilters: false,
      canRun: true,
      busy: false,
      actionError: null,
      hasData: true,
      isLoading: false,
      isFetching: false,
      tableError: undefined,
      staleError: null,
      onKeywordChange() {},
      onPageChange() {},
      onReset() {},
      onRefresh() {},
      onRequest() {},
      onRetry() {},
    }),
    { queries: [], router: false },
  );
  assert.equal(
    findButtonByAriaLabel(noTaskHtml, "重跑 sync_marketdata"),
    undefined,
  );

  const filteredEmpty = renderTasksPage({
    path: "/admin-v2/tasks?tab=runs&task=no_such_task",
    historyFilter: buildTaskHistoryQuery("no_such_task", 1),
    historyResult: query(makeHistoryPage([], { name: "no_such_task" }), {
      dataUpdatedAt: FIXED_UPDATED_AT,
    }),
  });
  assert.ok(visibleText(filteredEmpty).includes("没有符合条件的执行记录"));
  assert.ok(findButtonByText(filteredEmpty, "清除筛选"));

  const plainEmpty = renderTasksPage({
    path: "/admin-v2/tasks?tab=runs",
    historyResult: query(makeHistoryPage([]), {
      dataUpdatedAt: FIXED_UPDATED_AT,
    }),
  });
  assert.ok(visibleText(plainEmpty).includes("还没有执行记录"));
  assert.equal(findButtonByText(plainEmpty, "清除筛选"), undefined);
});

// ---------------------------------------------------------------------------
// 行级错误就近（role="alert"）
// ---------------------------------------------------------------------------

test("任务表错误就近：任务列 role=alert，无页面级错误横幅", () => {
  const error = {
    action: "run" as const,
    taskName: "sync_marketdata",
    message: "执行失败：服务暂时不可用，请稍后重试",
  };
  resetRenderProbes();
  const html = renderSsr(
    createElement(TasksTab, {
      tasks: [TASK_SYNC, TASK_PAUSED],
      canRun: true,
      canPause: true,
      busy: false,
      actionError: error,
      hasData: true,
      isLoading: false,
      tableError: undefined,
      staleError: null,
      onRequest() {},
      onRetry() {},
    }),
    { queries: [], router: false },
  );
  assert.match(
    html,
    /data-slot="task-action-error"[^>]*role="alert"|role="alert"[^>]*data-slot="task-action-error"/,
  );
  assert.ok(visibleText(html).includes("执行失败：服务暂时不可用，请稍后重试"));
  assert.ok(findButtonByAriaLabel(html, "执行 sync_marketdata"));
  assert.ok(findButtonByAriaLabel(html, "暂停 sync_marketdata"));
  // 没有页面级 banner / ErrorState
  assert.equal(html.includes('data-slot="error-state"'), false);
  // 桌面表格 + 移动卡片各一份（CSS 只显示其中一份）
  assert.equal((html.match(/role="alert"/g) ?? []).length, 2);

  resetRenderProbes();
  const other = renderSsr(
    createElement(TasksTab, {
      tasks: [TASK_SYNC],
      canRun: true,
      canPause: true,
      busy: false,
      actionError: { ...error, taskName: "matcher_loop" },
      hasData: true,
      isLoading: false,
      tableError: undefined,
      staleError: null,
      onRequest() {},
      onRetry() {},
    }),
    { queries: [], router: false },
  );
  assert.equal(other.includes('data-slot="task-action-error"'), false);
  assert.equal(other.includes('role="alert"'), false);
});

test("历史表重跑失败就近：结果列 role=alert，仅匹配行", () => {
  resetRenderProbes();
  const html = renderSsr(
    createElement(RunsTab, {
      history: makeHistoryPage([RUN_ERROR, RUN_OK]),
      tasks: [TASK_SYNC],
      keyword: "",
      page: 1,
      hasActiveFilters: false,
      canRun: true,
      busy: false,
      actionError: {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 101,
        message: "执行失败：服务暂时不可用，请稍后重试",
      },
      hasData: true,
      isLoading: false,
      isFetching: false,
      tableError: undefined,
      staleError: null,
      onKeywordChange() {},
      onPageChange() {},
      onReset() {},
      onRefresh() {},
      onRequest() {},
      onRetry() {},
    }),
    { queries: [], router: false },
  );
  assert.match(
    html,
    /data-slot="task-action-error"[^>]*role="alert"|role="alert"[^>]*data-slot="task-action-error"/,
  );
  assert.ok(visibleText(html).includes("执行失败：服务暂时不可用，请稍后重试"));
  assert.ok(findButtonByAriaLabel(html, "重跑 sync_marketdata"));
  assert.equal((html.match(/role="alert"/g) ?? []).length, 2);

  resetRenderProbes();
  const mismatch = renderSsr(
    createElement(RunsTab, {
      history: makeHistoryPage([RUN_ERROR, RUN_OK]),
      tasks: [TASK_SYNC],
      keyword: "",
      page: 1,
      hasActiveFilters: false,
      canRun: true,
      busy: false,
      actionError: {
        action: "run",
        taskName: "sync_marketdata",
        rowId: 999,
        message: "执行失败：不应落在这行",
      },
      hasData: true,
      isLoading: false,
      isFetching: false,
      tableError: undefined,
      staleError: null,
      onKeywordChange() {},
      onPageChange() {},
      onReset() {},
      onRefresh() {},
      onRequest() {},
      onRetry() {},
    }),
    { queries: [], router: false },
  );
  assert.equal(mismatch.includes('data-slot="task-action-error"'), false);
  assert.equal(mismatch.includes('role="alert"'), false);
});

// ---------------------------------------------------------------------------
// 轮询、LastUpdated 与 URL schema
// ---------------------------------------------------------------------------

test("轮询：任务 15s / 历史 30s / refetchOnWindowFocus，确认框暂停用 refetchInterval=false", () => {
  renderTasksPage();
  const listOptions = recordedQueryOptions(qk.tasks.list());
  assert.ok(listOptions);
  assert.equal(listOptions.refetchInterval, TASKS_POLL_INTERVAL_MS);
  assert.equal(listOptions.refetchOnWindowFocus, true);

  const historyKey = qk.tasks.history(buildTaskHistoryQuery("", 1));
  const historyOptions = recordedQueryOptions(historyKey);
  assert.ok(historyOptions);
  assert.equal(historyOptions.refetchInterval, TASK_HISTORY_POLL_INTERVAL_MS);
  assert.equal(historyOptions.refetchOnWindowFocus, true);

  assert.equal(
    liveQueryOptions({
      queryKey: ["x"],
      queryFn: async () => null,
      intervalMs: TASKS_POLL_INTERVAL_MS,
      paused: true,
    }).refetchInterval,
    false,
  );
  assert.equal(
    liveQueryOptions({
      queryKey: ["x"],
      queryFn: async () => null,
      intervalMs: TASKS_POLL_INTERVAL_MS,
      paused: false,
    }).refetchInterval,
    TASKS_POLL_INTERVAL_MS,
  );
});

test("LastUpdated：显示北京时间更新时间与刷新按钮；超过 2× 间隔标「数据可能已过期」", () => {
  const stale = renderTasksPage({ dataUpdatedAt: FIXED_UPDATED_AT });
  const staleText = visibleText(stale);
  assert.ok(staleText.includes("更新于 16:25:00"));
  assert.ok(staleText.includes("数据可能已过期"));
  const refresh = findButtonByAriaLabel(stale, "刷新");
  assert.ok(refresh);
  assert.equal(isButtonDisabled(refresh), false);

  const freshAt = Date.now();
  const fresh = renderTasksPage({ dataUpdatedAt: freshAt });
  assert.equal(visibleText(fresh).includes("数据可能已过期"), false);
  assert.ok(visibleText(fresh).includes("更新于"));

  // 未取到数据时显示「尚未更新」
  const never = renderTasksPage({
    dataUpdatedAt: 0,
    tasksResult: query<AdminTaskList | undefined>(undefined, {
      data: undefined,
      isLoading: true,
      isPending: true,
      status: "pending",
      isSuccess: false,
    }),
  });
  assert.ok(visibleText(never).includes("尚未更新"));
});
