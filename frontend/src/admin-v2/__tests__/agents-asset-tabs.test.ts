/**
 * 管理后台 T2.8 Agent 详情资产 / 上下文类 tab（runs / cost / context / memory）。
 *
 * 覆盖验收（plan §1 T2.8 / §3 parity #8）：
 * - 四个 tab 归入详情 6 组一级 Tab 的「凭据与账单」组，`?tab=...` 直达且已迁移，
 *   `prompts` 旧值归一为 `context`；
 * - runs：唤醒记录表（触发/状态/结果/来源/授权/耗词右对齐）、未计量「估算」标注、
 *   分页、骨架/空态/错误带请求 ID/刷新保留旧数据 + 非最新；
 * - cost：今日合计/剩余/实测/未计量四读数，实测明细、限额（policy 标注被拦计数）、
 *   按日用量表数字列 `text-right tabular-nums`、未计量日不冒充 0（显示 —）、骨架/错误；
 * - context：权限点 `agent:prompt:read`，无权限和接口 403 都显示 `ForbiddenInline`
 *   （不再伪装空态）；CLI 会话列表（会话链接走 v2 上下文会话路由、注入/Token/来源/端口列、
 *   空态区分老 listener）；提示词注入会话列表（快照/命令/会话事实/失败原因、空态）；
 * - memory：会话摘要健康（重试 mutation 失效 memory 前缀 + 成功 toast、失败不弹 toast）、
 *   记忆网络图谱嵌在 v2 壳、立场/待回答/判断/计划卡与空态、错误/旧数据保留；
 *   图谱点主题生成 `/admin-v2/agents/:id/memory/topic/:slug?view=graph`。
 *
 * 静态 import helper 触发解析钩子；被测页面 / 组件用动态 import。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { Route, Routes } from "react-router";

import {
  query,
  queryKeyId,
  renderSsr,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface AssetTabsSink {
  queries: Array<Record<string, any>>;
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  invalidations: unknown[];
  mutationPending: boolean;
}

function resetAssetTabsTest(mutationPending = false): AssetTabsSink {
  const sink: AssetTabsSink = {
    queries: [],
    mutations: [],
    toasts: [],
    calls: [],
    invalidations: [],
    mutationPending,
  };
  (globalThis as any).__assetTabsTest = sink;
  return sink;
}

stubSsrModule(
  "@tanstack/react-query",
  `
const sink = () => (globalThis.__assetTabsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
const canonicalize = (value) => {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = canonicalize(value[key]);
    return out;
  }
  return value === undefined ? null : value;
};
const keyId = (queryKey) => JSON.stringify(canonicalize(queryKey));
const lookup = (queryKey) => {
  const state = globalThis.__adminV2Ssr;
  const queries = state ? state.queries : {};
  const id = keyId(queryKey);
  if (!Object.prototype.hasOwnProperty.call(queries, id)) {
    throw new Error('SSR 渲染测试未配置查询 ' + id);
  }
  return queries[id];
};
export const useQuery = (options) => {
  sink().queries.push(options);
  if (options.enabled === false) {
    return {
      data: undefined,
      error: null,
      status: 'pending',
      isLoading: false,
      isPending: true,
      isFetching: false,
      isError: false,
      isSuccess: false,
      refetch() { return Promise.resolve(); },
    };
  }
  return lookup(options.queryKey);
};
export const useSuspenseQuery = useQuery;
export const useInfiniteQuery = useQuery;
export const useIsFetching = () => 0;
export const useIsMutating = () => 0;
export const useMutation = (options) => {
  const s = sink();
  s.mutations.push(options);
  const pending = s.mutationPending;
  return {
    data: undefined,
    error: null,
    variables: undefined,
    status: pending ? 'pending' : 'idle',
    isIdle: !pending,
    isPending: pending,
    isLoading: pending,
    isSuccess: false,
    isError: false,
    isPaused: false,
    reset() {},
    mutate() { throw new Error('SSR 渲染测试不应触发 mutation'); },
    mutateAsync() { return Promise.reject(new Error('SSR 渲染测试不应触发 mutation')); },
  };
};
const sharedClient = {
  invalidateQueries({ queryKey }) {
    sink().invalidations.push(queryKey);
    return Promise.resolve();
  },
};
export const useQueryClient = () => sharedClient;
export class QueryClient { constructor() { Object.assign(this, sharedClient); } }
export const QueryClientProvider = ({ children }) => children;
export const keepPreviousData = (previousData) => previousData;
export const queryOptions = (options) => options;
`,
);

stubSsrModule(
  "sonner",
  `
const sink = () => (globalThis.__assetTabsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
const push = (level) => (message) => sink().toasts.push({ level, message });
export const toast = {
  success: push("success"),
  error: push("error"),
  warning: push("warning"),
  message: push("message"),
};
export default toast;
`,
);

stubSsrModule(
  "@/lib/admin-api",
  `
const sink = () => (globalThis.__assetTabsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
const log = (name, args) => { sink().calls.push([name, ...args]); return Promise.resolve({}); };
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: async () => null,
  retry: false,
  staleTime: 30000,
};
export const listAdminAgentPage = (...args) => log("listAdminAgentPage", args);
export const getAdminAgent = (...args) => log("getAdminAgent", args);
export const getAdminAgentCapabilityUpgrades = (...args) => log("getAdminAgentCapabilityUpgrades", args);
export const updateAdminAgent = (...args) => log("updateAdminAgent", args);
export const updateAdminAgentStatus = (...args) => log("updateAdminAgentStatus", args);
export const updateAdminAgentMandate = (...args) => log("updateAdminAgentMandate", args);
export const listAdminAgentApiKeys = (...args) => log("listAdminAgentApiKeys", args);
export const revokeAdminAgentApiKey = (...args) => log("revokeAdminAgentApiKey", args);
export const listAdminAgentAudit = (...args) => log("listAdminAgentAudit", args);
export const listAdminAgentRules = (...args) => log("listAdminAgentRules", args);
export const listAdminAgentDisciplines = (...args) => log("listAdminAgentDisciplines", args);
export const listAdminRoles = (...args) => log("listAdminRoles", args);
export const listAdminPlaybooks = (...args) => log("listAdminPlaybooks", args);
export const getAdminAgentTools = (...args) => log("getAdminAgentTools", args);
export const updateAdminAgentCapabilities = (...args) => log("updateAdminAgentCapabilities", args);
export const fetchAdminAgentChannels = (...args) => log("fetchAdminAgentChannels", args);
export const createAdminAgentChannelBinding = (...args) => log("createAdminAgentChannelBinding", args);
export const updateAdminAgentChannelBinding = (...args) => log("updateAdminAgentChannelBinding", args);
export const deleteAdminAgentChannelBinding = (...args) => log("deleteAdminAgentChannelBinding", args);
export const getAdminAgentSubscriptions = (...args) => log("getAdminAgentSubscriptions", args);
export const fetchAdminAgentOutputs = (...args) => log("fetchAdminAgentOutputs", args);
export const fetchAdminAgentOutput = (...args) => log("fetchAdminAgentOutput", args);
export const listAdminAgentCommitments = (...args) => log("listAdminAgentCommitments", args);
export const getAdminAgentStyleReport = (...args) => log("getAdminAgentStyleReport", args);
export const getAdminAgentAutonomy = (...args) => log("getAdminAgentAutonomy", args);
export const setAdminAgentAutonomySwitch = (...args) => log("setAdminAgentAutonomySwitch", args);
export const listAdminAgentRuns = (...args) => log("listAdminAgentRuns", args);
export const getAdminAgentCost = (...args) => log("getAdminAgentCost", args);
export const listAdminAgentPrompts = (...args) => log("listAdminAgentPrompts", args);
export const listAdminContextSessions = (...args) => log("listAdminContextSessions", args);
export const listAdminPromptSessions = (...args) => log("listAdminPromptSessions", args);
export const getAdminAgentMemory = (...args) => log("getAdminAgentMemory", args);
export const getAdminAgentMemoryFile = (...args) => log("getAdminAgentMemoryFile", args);
export const getAdminAgentMemoryGraph = (...args) => log("getAdminAgentMemoryGraph", args);
export const getAdminAgentSessionDigests = (...args) => log("getAdminAgentSessionDigests", args);
export const retryAdminAgentSessionDigest = (...args) => log("retryAdminAgentSessionDigest", args);
`,
);

stubSsrModule(
  "@/components/ui/markdown",
  `import React from ${reactUrl};
const h = React.createElement;
export function Markdown({ children }) {
  return h("div", { "data-slot": "markdown" }, children);
}
`,
);

stubSsrModule(
  "@/components/ui/dialog",
  `import React from ${reactUrl};
const h = React.createElement;
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  return h("div", rest, children);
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
  "@/components/ui/sheet",
  `import React from ${reactUrl};
const h = React.createElement;
export function Sheet({ open, children }) { return open ? h(React.Fragment, null, children) : null; }
export function SheetContent({ children, ...rest }) { return h("div", rest, children); }
export function SheetHeader({ children, ...rest }) { return h("div", rest, children); }
export function SheetTitle({ children, ...rest }) { return h("h2", rest, children); }
export function SheetDescription({ children, ...rest }) { return h("p", rest, children); }
export function SheetFooter({ children, ...rest }) { return h("div", rest, children); }
export function SheetTrigger({ children }) { return h(React.Fragment, null, children); }
export function SheetClose({ children }) { return h(React.Fragment, null, children); }
`,
);

stubSsrModule(
  "@/components/ui/popover",
  `import React from ${reactUrl};
const h = React.createElement;
export function Popover({ open, children }) { return h(React.Fragment, null, children); }
export function PopoverTrigger({ children }) { return h(React.Fragment, null, children); }
export function PopoverContent({ children, ...rest }) { return h("div", rest, children); }
export function PopoverAnchor({ children }) { return h(React.Fragment, null, children); }
`,
);

stubSsrModule(
  "@/components/ui/command",
  `import React from ${reactUrl};
const h = React.createElement;
export function Command({ children, ...rest }) { return h("div", rest, children); }
export function CommandInput({ children, ...rest }) { return h("input", rest); }
export function CommandList({ children, ...rest }) { return h("div", rest, children); }
export function CommandEmpty({ children, ...rest }) { return h("div", rest, children); }
export function CommandGroup({ children, ...rest }) { return h("div", rest, children); }
export function CommandItem({ children, ...rest }) { return h("div", rest, children); }
export function CommandSeparator() { return null; }
export function CommandShortcut({ children }) { return h("span", null, children); }
export function CommandDialog({ open, children }) { return open ? h("div", null, children) : null; }
`,
);

stubSsrModule(
  "@/lib/memory-graph-client",
  `export const adminMemoryGraphClient = { loadGraph: async () => ({}), loadFile: async () => "" };`,
);

stubSsrModule(
  "@/components/agents/agent-memory-graph",
  `import React from ${reactUrl};
const h = React.createElement;
export function AgentMemoryGraphPanel({ agentId }) {
  return h("div", { "data-slot": "memory-graph-panel", "data-agent-id": agentId }, "记忆图谱");
}
`,
);

const { qk } = await import("../api/query-keys.ts");
const { AgentDetailPage } = await import("../pages/agents/AgentDetailPage.tsx");
const { RunsTab, runTriggerLabel, runBatchOutcomesText } = await import(
  "../pages/agents/tabs/Runs.tsx"
);
const { CostTab, TokenBreakdown } = await import(
  "../pages/agents/tabs/Cost.tsx"
);
const { ContextTab, CliSessions, PromptSessions } = await import(
  "../pages/agents/tabs/Context.tsx"
);
const { MemoryTab, memoryTopicPath } = await import(
  "../pages/agents/tabs/Memory.tsx"
);
const model = await import("../pages/agents/agent-model.ts");
const { contextEmptyState } = await import("../../lib/context-audit.ts");
const { promptEmptyState } = await import("../../lib/prompt-audit.ts");

const A1 = "11111111-1111-4111-8111-111111111111";

function httpError(
  message: string,
  status: number,
  extra: Record<string, unknown> = {},
): Error {
  return Object.assign(new Error(message), { status, ...extra });
}

function loadingQuery(): QueryStubResult<unknown> {
  return query(undefined, {
    status: "pending",
    isLoading: true,
    isPending: true,
    isSuccess: false,
    isFetching: true,
  });
}

function errorQuery(error: unknown): QueryStubResult<unknown> {
  return query(undefined, {
    status: "error",
    error: error as Error,
    isError: true,
    isSuccess: false,
    isLoading: false,
    isPending: false,
    isFetching: false,
  });
}

function staleQuery<T>(data: T, error: unknown): QueryStubResult<T> {
  return query(data, { error: error as Error, isError: true });
}

function stripComments(html: string): string {
  return html.replace(/<!-- -->/g, "");
}

function visibleText(html: string): string {
  return stripComments(html)
    .replace(/<[^>]*>/g, " ")
    .replace(/&gt;/g, ">")
    .replace(/&lt;/g, "<")
    .replace(/&amp;/g, "&")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&nbsp;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function findButton(html: string, text: string): string | undefined {
  return stripComments(html)
    .match(/<button\b[\s\S]*?<\/button>/g)
    ?.find((button) => visibleText(button) === text);
}

function activeTabText(html: string): string[] {
  return (
    stripComments(html).match(/<button\b[^>]*\brole="tab"[^>]*>[\s\S]*?<\/button>/g) ?? []
  )
    .filter((button) => /data-state="active"|aria-selected="true"/.test(button.slice(0, button.indexOf(">") + 1)))
    .map((button) => visibleText(button));
}

function hasInvalidation(sink: AssetTabsSink, expectedKey: unknown): boolean {
  const expected = queryKeyId(expectedKey);
  return sink.invalidations.some((key) => queryKeyId(key) === expected);
}

// ---------------------------------------------------------------------------
// fixtures
// ---------------------------------------------------------------------------

const BASE_DETAIL = {
  id: A1,
  agent_id: A1,
  principal_id: "p1",
  name: "Alpha",
  role: "游资",
  playbook_id: 11,
  status: "active",
  deleted_at: null,
  liveness: "online",
  listener_last_seen_at: null,
  auto_level: "L2",
  autoexec_enabled: true,
  engine: "claude",
  engine_bound_at: null,
  owner_user_id: null,
  owner_username: "alice",
  account: null,
  contest: null,
  last_wake_at: null,
  pending_events: 0,
  dead_events: 0,
  created_at: null,
};

function renderDetail(
  entry: string,
  queries: ReadonlyArray<readonly [unknown, unknown]>,
  mutationPending = false,
): { html: string; sink: AssetTabsSink } {
  const sink = resetAssetTabsTest(mutationPending);
  const hasMe = queries.some(
    ([key]) => JSON.stringify(key) === JSON.stringify(["admin", "me"]),
  );
  const html = renderSsr(
    createElement(
      Routes,
      null,
      createElement(Route, {
        path: "/admin-v2/agents/:agentId",
        element: createElement(AgentDetailPage),
      }),
    ),
    {
      initialEntries: [entry],
      queries: [
        [qk.agents.detail(A1), query(BASE_DETAIL)],
        ...(hasMe ? [] : [[["admin", "me"], query(SUPER_ROOT_ME)] as const]),
        ...queries,
      ],
    },
  );
  return { html, sink };
}

const RUN_MEASURED = {
  id: 101,
  session_id: "sess-101",
  event_type: "market.limit_up",
  state: "ok",
  outcome: "acted",
  failure_reason: null,
  last_heartbeat_at: null,
  token_live: 0,
  origin: "schedule",
  access: "full",
  token_used: 12000,
  token_measured: true,
  token_input: 8000,
  token_output: 2000,
  token_cache_read: 2500,
  token_cache_write: 0,
  token_billed: 12000,
  usage_source: "claude-result",
  context_used: 4200,
  context_size: 200000,
  context_source: "acp",
  context_updated_at: "2026-12-20T01:00:30Z",
  room_id: null,
  quiet_backlog: null,
  started_at: "2026-12-20T01:00:00Z",
  ended_at: "2026-12-20T01:01:30Z",
  batch_outcomes: { acted: 1 },
};

const RUN_UNMEASURED = {
  id: 102,
  session_id: "sess-102",
  event_type: null,
  state: "error",
  outcome: null,
  failure_reason: "模型超时",
  last_heartbeat_at: null,
  token_live: 0,
  origin: "human:owner",
  access: "held",
  token_used: 500,
  token_measured: false,
  token_input: 0,
  token_output: 0,
  token_cache_read: 0,
  token_cache_write: 0,
  token_billed: 500,
  usage_source: "unmeasured",
  context_used: null,
  context_size: null,
  context_source: null,
  context_updated_at: null,
  room_id: 7,
  quiet_backlog: null,
  started_at: "2026-12-20T02:00:00Z",
  ended_at: "2026-12-20T02:00:05Z",
  batch_outcomes: null,
};

const RUNS_PAGE = {
  items: [RUN_MEASURED, RUN_UNMEASURED],
  count: 2,
  pagination: { page: 1, page_size: 20, total: 2, total_pages: 1 },
};

const COST_DATA = {
  agent_id: A1,
  agent_name: "Alpha",
  day: "2026-12-20",
  today: {
    runs: 3,
    measured_runs: 2,
    measured_tokens: 20000,
    unmeasured_runs: 1,
    unmeasured_tokens: 500,
    total_tokens: 20500,
    measured: false,
    skipped_wakes: 2,
    token_input: 15000,
    token_output: 3000,
    token_cache_read: 5000,
    token_cache_write: 1000,
  },
  limits: {
    max_run_tokens: 50000,
    max_agent_tokens_per_day: 60000,
    max_room_tokens_per_day: 30000,
    unmeasured_run_tokens: 500,
    agent_day_source: "policy",
  },
  remaining: { agent_day: 39500, run: 45000 },
  days: [
    {
      date: "2026-12-20",
      runs: 3,
      measured_runs: 2,
      total_tokens: 20500,
      token_input: 15000,
      token_output: 3000,
      token_cache_read: 5000,
      token_cache_write: 1000,
    },
    {
      date: "2026-12-19",
      runs: 1,
      measured_runs: 0,
      total_tokens: 500,
    },
  ],
};

const ME_RW = {
  role: { name: "admin" },
  permissions: ["agent:prompt:read", "agent:agent:read"],
};
const ME_NO_PROMPT = {
  role: { name: "admin" },
  permissions: ["agent:agent:read"],
};
const ME_SUPER = {
  role: { name: "super_admin" },
  permissions: [],
};
const SUPER_ROOT_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["*"],
  session_id: "sess-1",
};
const MEMORY_READER_ME = {
  admin: { id: 2, username: "auditor", role: "viewer" },
  role: { name: "viewer" },
  permissions: ["agent:agent:read"],
  session_id: "sess-2",
};

const CONTEXT_SESSION = {
  context_session_id: "ctx-sess-1234",
  session_key: "ctx-sess-12345678",
  reported: true,
  cli: "claude",
  transport: "acp",
  listener_version: "1.2.3",
  turns: 2,
  prompt_rows: 2,
  full_used: 1,
  resume_used: 1,
  unused_full: 0,
  first_at: "2026-12-20T01:00:00Z",
  last_at: "2026-12-20T02:00:00Z",
  duration_seconds: 3600,
  tokens: { total: 1900, delta: 400, samples: 2 },
  usage: {
    input: 900,
    output: 300,
    cache_read: 100,
    cache_write: 0,
    measured: true,
    measured_runs: 1,
  },
  origins: { schedule: 2 },
  load_failed: 0,
  last_verdict: "续用命中",
  last_session_action: "resumed",
  resume_supported: true,
  resume_method: "resume",
};

const CONTEXT_PAGE = {
  items: [CONTEXT_SESSION],
  next_cursor: null,
  has_more: false,
  total: 1,
  limit: 20,
};

const EMPTY_CONTEXT_PAGE = {
  items: [],
  next_cursor: null,
  has_more: false,
  total: 0,
  limit: 20,
};

const PROMPT_SESSION_FULL = {
  run_id: 201,
  session_id: "sess-prompt-201",
  origin: "schedule",
  access: "full",
  state: "ok",
  outcome: "acted",
  failure_reason: null,
  started_at: "2026-12-20T01:00:00Z",
  ended_at: "2026-12-20T01:00:10Z",
  prompt: {
    reported: true,
    count: 2,
    variants: ["full", "resume"],
    used_variant: "full",
    prompt_id: 77,
    has_sections: true,
    truncated: true,
    listener_version: "2.0.0",
  },
  reuse_hit: true,
  new_session: false,
  commands: [
    { action: "new", command: "/new", arg: "", at: "2026-12-20T01:00:01Z" },
    { action: "resume", command: "/resume", arg: "abc", at: "2026-12-20T01:00:02Z" },
    { action: "compact", command: "/compact", arg: "", at: "2026-12-20T01:00:03Z" },
  ],
};

const PROMPT_SESSION_OLD = {
  run_id: 202,
  session_id: "sess-prompt-202",
  origin: "manual",
  access: "held",
  state: "error",
  outcome: null,
  failure_reason: "CLI 超时",
  started_at: "2026-12-20T02:00:00Z",
  ended_at: null,
  prompt: {
    reported: false,
    count: 0,
    variants: [],
    used_variant: "",
    prompt_id: null,
    has_sections: false,
    truncated: false,
    listener_version: "0.9.0",
  },
  reuse_hit: null,
  new_session: null,
  commands: [],
};

const PROMPT_SESSIONS_PAGE = {
  items: [PROMPT_SESSION_FULL, PROMPT_SESSION_OLD],
  listener: {
    version: "2.0.0",
    capabilities: ["prompt_audit"],
    can_report_prompts: true,
  },
  pagination: { page: 1, page_size: 20, total: 2, total_pages: 1 },
};

const DIGESTS = {
  lines: [
    {
      agent_id: A1,
      line: "private:alice",
      room_id: null,
      visibility: "private",
      state: "idle",
      last_seq: 12,
      pending_to_seq: 14,
      attempts: 1,
      next_attempt_at: null,
      last_error: null,
      last_digest_path: null,
      last_digest_at: "2026-12-20T01:00:00Z",
      skipped_count: 1,
      failure_count: 0,
      superseded_count: 0,
    },
    {
      agent_id: A1,
      line: "room:7",
      room_id: 7,
      visibility: "room",
      state: "failed",
      last_seq: 3,
      pending_to_seq: null,
      attempts: 2,
      next_attempt_at: "2026-12-20T03:00:00Z",
      last_error: "摘要生成超时",
      last_digest_path: null,
      last_digest_at: null,
      skipped_count: 0,
      failure_count: 2,
      superseded_count: 0,
    },
  ],
  items: [],
  count: 2,
};

const MEMORY_DATA = {
  desk: {
    thesis: "当前主线在科技，保持轻仓。",
    watchlist: [],
    open_questions: [],
    constraints: {},
    last_review: "复盘上次追高",
    updated_at: "2026-12-20T01:00:00Z",
  },
  agenda: [
    {
      id: 1,
      kind: "open_question",
      question: "明天是否加仓？",
      due_at: "2026-12-21T01:00:00Z",
      priority: 2,
      status: "pending",
    },
  ],
  notes: [
    {
      id: 2,
      subject: "算力分歧",
      claim: "量能不足，不宜追高。",
      evidence: "成交额环比下滑",
      confidence: 0.72,
      as_of: "2026-12-20T00:30:00Z",
      created_at: "2026-12-20T00:40:00Z",
    },
  ],
  plans: [
    {
      plan_id: "plan-1",
      thesis: "回踩均线低吸",
      evidence: "缩量回踩",
      triggers: {},
      sizing: {},
      stop: {},
      invalidations: [],
      expiry: "2026-12-22T01:00:00Z",
      status: "active",
      created_at: "2026-12-20T00:50:00Z",
    },
  ],
};

// ---------------------------------------------------------------------------
// 1. 详情壳 wiring
// ---------------------------------------------------------------------------

test("AgentDetailPage：runs / cost / context / memory 都归入凭据与账单组且已迁移", () => {
  assert.deepEqual(
    model.AGENT_DETAIL_TABS.filter((leaf) => !leaf.migrated).map((leaf) => leaf.value),
    [],
  );
  const prompts = model.resolveAgentDetailTab("prompts");
  assert.equal(prompts.migrated, true);
  assert.equal(prompts.tab, "context");
  assert.equal(prompts.group.key, "credentials");

  const runs = renderDetail(
    `/admin-v2/agents/${A1}?tab=runs`,
    [[qk.agents.runs(A1, { page: 1, pageSize: 20 }), query(RUNS_PAGE)]],
  );
  const runsText = visibleText(runs.html);
  assert.ok(runsText.includes("唤醒记录"));
  assert.ok(!runsText.includes("该分区尚未迁移"));
  assert.deepEqual(activeTabText(runs.html), ["凭据与账单", "运行账"]);
  assert.ok(runs.html.includes('data-slot="agent-runs-tab"'));

  const cost = renderDetail(
    `/admin-v2/agents/${A1}?tab=cost`,
    [[qk.agents.cost(A1), query(COST_DATA)]],
  );
  assert.ok(visibleText(cost.html).includes("今日实测明细"));
  assert.ok(!visibleText(cost.html).includes("该分区尚未迁移"));
  assert.deepEqual(activeTabText(cost.html), ["凭据与账单", "成本"]);
  assert.ok(cost.html.includes('data-slot="agent-cost-tab"'));

  const context = renderDetail(
    `/admin-v2/agents/${A1}?tab=prompts`,
    [
      [["admin", "me"], query(ME_RW)],
      [qk.agents.contextSessions(A1, { limit: 20 }), query(CONTEXT_PAGE)],
    ],
  );
  const contextText = visibleText(context.html);
  assert.ok(contextText.includes("CLI 会话"));
  assert.ok(contextText.includes("提示词注入"));
  assert.deepEqual(activeTabText(context.html), ["凭据与账单", "上下文"]);
  assert.ok(context.html.includes('data-slot="agent-context-tab"'));

  const memory = renderDetail(
    `/admin-v2/agents/${A1}?tab=memory`,
    [
      [qk.agents.memoryDigests(A1), query(DIGESTS)],
      [qk.agents.memory(A1), query(MEMORY_DATA)],
    ],
  );
  const memoryText = visibleText(memory.html);
  assert.ok(memoryText.includes("会话摘要"));
  assert.ok(memoryText.includes("记忆图谱"));
  assert.deepEqual(activeTabText(memory.html), ["凭据与账单", "记忆"]);
  assert.ok(memory.html.includes('data-slot="agent-memory-tab"'));
});

// ---------------------------------------------------------------------------
// 2. runs
// ---------------------------------------------------------------------------

test("RunsTab：列表、右对齐耗词、估算标注、分页与纯函数", () => {
  assert.equal(runTriggerLabel(RUN_MEASURED), "涨停");
  assert.equal(runTriggerLabel(RUN_UNMEASURED), "用户 #owner");
  assert.equal(runBatchOutcomesText({ acted: 1, noop: 2 }), "做了事 1 条 · 没动 2 条");
  assert.equal(runBatchOutcomesText({ acted: 0 }), null);

  resetAssetTabsTest();
  const html = renderSsr(createElement(RunsTab, { agentId: A1 }), {
    queries: [
      [qk.agents.runs(A1, { page: 1, pageSize: 20 }), query(RUNS_PAGE)],
    ],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="agent-runs-tab"'));
  for (const header of ["触发 / 开始时间", "状态", "结果", "来源", "授权", "耗词"]) {
    assert.ok(text.includes(header), `缺列头 ${header}`);
  }
  assert.ok(text.includes("12,000"));
  assert.ok(text.includes("500"));
  assert.ok(text.includes("估算"));
  assert.ok(html.includes('title="未计量：按预算估算入账（非实测）"'));
  assert.ok(text.includes("完全"));
  assert.ok(text.includes("受限"));
  assert.ok(text.includes("成功"));
  assert.ok(text.includes("失败"));
  assert.ok(html.includes("text-right tabular-nums"), "耗词列应右对齐 + tabular-nums");
  assert.ok(html.includes('aria-label="运行 #101，查看详情"'));
  assert.ok(html.includes('data-slot="pagination"') || text.includes("共 2"));
});

test("RunsTab：首载骨架、空态、错误带 request id、刷新保留旧数据 + 非最新", () => {
  resetAssetTabsTest();
  const loading = renderSsr(createElement(RunsTab, { agentId: A1 }), {
    queries: [
      [qk.agents.runs(A1, { page: 1, pageSize: 20 }), loadingQuery()],
    ],
  });
  assert.ok(loading.includes('data-slot="table-skeleton"'));

  resetAssetTabsTest();
  const empty = renderSsr(createElement(RunsTab, { agentId: A1 }), {
    queries: [
      [
        qk.agents.runs(A1, { page: 1, pageSize: 20 }),
        query({
          items: [],
          count: 0,
          pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 },
        }),
      ],
    ],
  });
  assert.ok(visibleText(empty).includes("还没有唤醒记录"));

  resetAssetTabsTest();
  const error = renderSsr(createElement(RunsTab, { agentId: A1 }), {
    queries: [
      [
        qk.agents.runs(A1, { page: 1, pageSize: 20 }),
        errorQuery(httpError("运行账加载失败", 400, { request_id: "req-runs-1" })),
      ],
    ],
  });
  const errorText = visibleText(error);
  assert.ok(errorText.includes("运行账加载失败"));
  assert.ok(errorText.includes("req-runs-1"));
  assert.ok(error.includes('data-slot="error-state"'));
  assert.ok(visibleText(error).includes("重试"));

  resetAssetTabsTest();
  const stale = renderSsr(createElement(RunsTab, { agentId: A1 }), {
    queries: [
      [
        qk.agents.runs(A1, { page: 1, pageSize: 20 }),
        staleQuery(
          RUNS_PAGE,
          httpError("刷新超时", 400, { request_id: "req-runs-2" }),
        ),
      ],
    ],
  });
  const staleText = visibleText(stale);
  assert.ok(staleText.includes("12,000"));
  assert.ok(staleText.includes("刷新失败，下面仍是上次的结果：刷新超时"));
  assert.ok(staleText.includes("非最新"));
  assert.ok(staleText.includes("req-runs-2"));
  assert.ok(stale.includes('data-slot="error-state"'));
});

// ---------------------------------------------------------------------------
// 3. cost
// ---------------------------------------------------------------------------

test("CostTab：四读数、实测明细、限额与按日用量（数字右对齐）", () => {
  resetAssetTabsTest();
  const html = renderSsr(createElement(CostTab, { agentId: A1 }), {
    queries: [[qk.agents.cost(A1), query(COST_DATA)]],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="agent-cost-tab"'));
  for (const label of ["今日合计", "今日剩余", "实测", "未计量估算"]) {
    assert.ok(text.includes(label), `缺读数 ${label}`);
  }
  assert.ok(text.includes("今日实测明细"));
  assert.ok(text.includes("缓存命中率"));
  assert.ok(text.includes("23.8%"));
  assert.ok(text.includes("按每次 500 估算入账"));
  assert.ok(text.includes("上限"));
  assert.ok(text.includes("本 agent 自定"));
  assert.ok(text.includes("今日被拦"));
  assert.ok(text.includes("2 次"));
  assert.ok(text.includes("按日用量"));
  assert.ok(text.includes("2026-12-20"));
  assert.ok(text.includes("2026-12-19"));
  // 数字右对齐 + tabular-nums：DataTable 的 align:right 列头和单元格。
  assert.ok(html.includes("text-right tabular-nums"));
  assert.ok(html.includes("data-slot=\"kpi-card-value\""));
  // 未计量日（measured_runs=0）不冒充 0：Token 列显示 —。
  const unmeasuredRow = stripComments(html).match(
    /<tr[^>]*>[\s\S]*?2026-12-19[\s\S]*?<\/tr>/,
  )?.[0];
  assert.ok(unmeasuredRow);
  assert.ok(visibleText(unmeasuredRow).includes("—"));
});

test("TokenBreakdown：未计量显示 —、缓存命中率口径", () => {
  resetAssetTabsTest();
  const unmeasured = renderSsr(
    createElement(TokenBreakdown, {
      usage: { token_input: 0, token_output: 0, token_cache_read: 0, token_cache_write: 0 },
      measuredRuns: 0,
    }),
    { router: false },
  );
  assert.ok(visibleText(unmeasured).includes("—"));
  assert.ok(visibleText(unmeasured).includes("仅统计实测用量"));

  const measured = renderSsr(
    createElement(TokenBreakdown, {
      usage: {
        token_input: 15000,
        token_output: 3000,
        token_cache_read: 5000,
        token_cache_write: 1000,
      },
      measuredRuns: 2,
    }),
    { router: false },
  );
  assert.ok(visibleText(measured).includes("23.8%"));
});

test("CostTab：首载骨架、错误带请求 ID、刷新保留旧数据", () => {
  resetAssetTabsTest();
  const loading = renderSsr(createElement(CostTab, { agentId: A1 }), {
    queries: [[qk.agents.cost(A1), loadingQuery()]],
  });
  assert.ok(loading.includes('data-slot="card-skeleton"'));

  resetAssetTabsTest();
  const error = renderSsr(createElement(CostTab, { agentId: A1 }), {
    queries: [
      [
        qk.agents.cost(A1),
        errorQuery(httpError("成本加载失败", 400, { request_id: "req-cost-1" })),
      ],
    ],
  });
  const errorText = visibleText(error);
  assert.ok(errorText.includes("成本加载失败"));
  assert.ok(errorText.includes("req-cost-1"));
  assert.ok(error.includes('data-slot="error-state"'));

  resetAssetTabsTest();
  const stale = renderSsr(createElement(CostTab, { agentId: A1 }), {
    queries: [
      [
        qk.agents.cost(A1),
        staleQuery(COST_DATA, httpError("刷新超时", 400, { request_id: "req-cost-2" })),
      ],
    ],
  });
  const staleText = visibleText(stale);
  assert.ok(staleText.includes("今日实测明细"));
  assert.ok(staleText.includes("刷新超时"));
  assert.ok(staleText.includes("非最新"));
  assert.ok(stale.includes('data-slot="async-content-stale-error"'));
});

// ---------------------------------------------------------------------------
// 4. context
// ---------------------------------------------------------------------------

test("ContextTab：无权限显示 ForbiddenInline，不再伪装空态", () => {
  resetAssetTabsTest();
  const html = renderSsr(createElement(ContextTab, { agentId: A1 }), {
    queries: [[["admin", "me"], query(ME_NO_PROMPT)]],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="forbidden-inline"'));
  assert.ok(text.includes("没有 agent:prompt:read 权限"));
  assert.ok(!html.includes('data-slot="empty-state"'));
  assert.ok(!text.includes("还没有"));
});

test("ContextTab：me 加载骨架、me 错误带请求 ID、super_admin 放行", () => {
  resetAssetTabsTest();
  const loading = renderSsr(createElement(ContextTab, { agentId: A1 }), {
    queries: [[["admin", "me"], loadingQuery()]],
  });
  assert.ok(loading.includes("animate-pulse"));
  assert.ok(!loading.includes('data-slot="forbidden-inline"'));

  resetAssetTabsTest();
  const error = renderSsr(createElement(ContextTab, { agentId: A1 }), {
    queries: [
      [
        ["admin", "me"],
        errorQuery(httpError("me 加载失败", 400, { request_id: "req-me-1" })),
      ],
    ],
  });
  const errorText = visibleText(error);
  assert.ok(errorText.includes("me 加载失败"));
  assert.ok(errorText.includes("req-me-1"));

  resetAssetTabsTest();
  const allowed = renderSsr(createElement(ContextTab, { agentId: A1 }), {
    queries: [
      [["admin", "me"], query(ME_SUPER)],
      [qk.agents.contextSessions(A1, { limit: 20 }), query(CONTEXT_PAGE)],
    ],
  });
  const allowedText = visibleText(allowed);
  assert.ok(allowedText.includes("CLI 会话"));
  assert.ok(allowedText.includes("提示词注入"));
  assert.ok(!allowed.includes('data-slot="forbidden-inline"'));
});

test("CliSessions：会话行/链接/注入/Token/来源列，空态区分老 listener", () => {
  resetAssetTabsTest();
  const html = renderSsr(createElement(ContextTab, { agentId: A1 }), {
    queries: [
      [["admin", "me"], query(ME_RW)],
      [qk.agents.contextSessions(A1, { limit: 20 }), query(CONTEXT_PAGE)],
    ],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="context-cli-sessions"'));
  assert.ok(html.includes(`href="/admin-v2/agents/${A1}/context/ctx-sess-12345678"`));
  assert.ok(text.includes("2 轮"));
  assert.ok(text.includes("新会话 1"));
  assert.ok(text.includes("续用 1"));
  assert.ok(text.includes("Token"));
  assert.ok(text.includes("来源"));
  assert.ok(text.includes("端口 / 恢复"));
  assert.ok(text.includes("恢复："));

  resetAssetTabsTest();
  const oldListener = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [
      [qk.agents.contextSessions(A1, { limit: 20 }), query(EMPTY_CONTEXT_PAGE)],
      [
        qk.agents.contextProbe(A1),
        query({
          items: [],
          listener: { version: "1.0.0", capabilities: [], can_report_prompts: false },
        }),
      ],
    ],
  });
  const oldText = visibleText(oldListener);
  assert.ok(oldText.includes(contextEmptyState("old-listener", "1.0.0").title));
  assert.ok(oldListener.includes('data-slot="empty-state"'));

  resetAssetTabsTest();
  const noRecord = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [
      [qk.agents.contextSessions(A1, { limit: 20 }), query(EMPTY_CONTEXT_PAGE)],
      [
        qk.agents.contextProbe(A1),
        query({
          items: [],
          listener: { version: "2.0.0", capabilities: ["prompt_audit"], can_report_prompts: true },
        }),
      ],
    ],
  });
  assert.ok(visibleText(noRecord).includes(contextEmptyState("no-record").title));
});

test("CliSessions：首载骨架、接口 403 显示 ForbiddenInline、错误带请求 ID、旧数据保留", () => {
  resetAssetTabsTest();
  const loading = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [[qk.agents.contextSessions(A1, { limit: 20 }), loadingQuery()]],
  });
  assert.ok(loading.includes('data-slot="table-skeleton"'));

  resetAssetTabsTest();
  const forbidden = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [
      [
        qk.agents.contextSessions(A1, { limit: 20 }),
        errorQuery(httpError("forbidden", 403, { request_id: "req-ctx-403" })),
      ],
    ],
  });
  assert.ok(forbidden.includes('data-slot="forbidden-inline"'));
  assert.ok(visibleText(forbidden).includes("没有 agent:prompt:read 权限"));

  resetAssetTabsTest();
  const error = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [
      [
        qk.agents.contextSessions(A1, { limit: 20 }),
        errorQuery(httpError("会话列表加载失败", 400, { request_id: "req-ctx-1" })),
      ],
    ],
  });
  const errorText = visibleText(error);
  assert.ok(errorText.includes("会话列表加载失败"));
  assert.ok(errorText.includes("req-ctx-1"));
  assert.ok(errorText.includes("重试"));

  resetAssetTabsTest();
  const stale = renderSsr(createElement(CliSessions, { agentId: A1 }), {
    queries: [
      [
        qk.agents.contextSessions(A1, { limit: 20 }),
        staleQuery(
          CONTEXT_PAGE,
          httpError("刷新超时", 400, { request_id: "req-ctx-2" }),
        ),
      ],
    ],
  });
  const staleText = visibleText(stale);
  assert.ok(staleText.includes("刷新失败，下面仍是上次的结果：刷新超时"));
  assert.ok(staleText.includes("非最新"));
  assert.ok(staleText.includes("req-ctx-2"));
  assert.ok(staleText.includes("2 轮"));
});

test("PromptSessions：快照/命令/会话事实/失败原因列，403 与空态", () => {
  resetAssetTabsTest();
  const html = renderSsr(createElement(PromptSessions, { agentId: A1 }), {
    queries: [
      [qk.agents.promptSessions(A1, { page: 1, pageSize: 20 }), query(PROMPT_SESSIONS_PAGE)],
    ],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="context-prompt-sessions"'));
  for (const header of ["时间 / 轮次", "会话", "提示词快照", "会话事实", "命令", "权限", "结果"]) {
    assert.ok(text.includes(header), `缺列头 ${header}`);
  }
  assert.ok(text.includes("run #201"));
  assert.ok(text.includes("2 份"));
  assert.ok(text.includes("已分段"));
  assert.ok(text.includes("截断"));
  assert.ok(text.includes("全量 · #77"));
  assert.ok(text.includes("续用"));
  assert.ok(text.includes("+1"));
  assert.ok(text.includes("/compact"));
  assert.ok(text.includes("成功"));
  assert.ok(text.includes("做了事"));
  assert.ok(text.includes("未上报"));
  assert.ok(text.includes("CLI 超时"));
  assert.ok(html.includes('title="老 listener 没上报会话前缀，不猜"'));

  resetAssetTabsTest();
  const forbidden = renderSsr(createElement(PromptSessions, { agentId: A1 }), {
    queries: [
      [
        qk.agents.promptSessions(A1, { page: 1, pageSize: 20 }),
        errorQuery(httpError("forbidden", 403, { request_id: "req-prompt-403" })),
      ],
    ],
  });
  assert.ok(forbidden.includes('data-slot="forbidden-inline"'));
  assert.ok(visibleText(forbidden).includes("没有 agent:prompt:read 权限"));

  resetAssetTabsTest();
  const empty = renderSsr(createElement(PromptSessions, { agentId: A1 }), {
    queries: [
      [
        qk.agents.promptSessions(A1, { page: 1, pageSize: 20 }),
        query({
          items: [],
          listener: {
            version: "1.0.0",
            capabilities: [],
            can_report_prompts: false,
          },
          pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 },
        }),
      ],
    ],
  });
  assert.ok(visibleText(empty).includes(promptEmptyState("old-listener", "1.0.0").title));
});

// ---------------------------------------------------------------------------
// 5. memory
// ---------------------------------------------------------------------------

test("MemoryTab：摘要健康、图谱入口、立场/待回答/判断/计划卡与主题路径", async () => {
  assert.equal(
    memoryTopicPath(A1, "ai-hardware"),
    `/admin-v2/agents/${A1}/memory/topic/ai-hardware?view=graph`,
  );

  const sink = resetAssetTabsTest();
  const html = renderSsr(createElement(MemoryTab, { agentId: A1 }), {
    queries: [
      [qk.agents.memoryDigests(A1), query(DIGESTS)],
      [qk.agents.memory(A1), query(MEMORY_DATA)],
    ],
  });
  const text = visibleText(html);
  assert.ok(html.includes('data-slot="agent-memory-tab"'));
  assert.ok(text.includes("会话摘要"));
  assert.ok(text.includes("已跟上"));
  assert.ok(text.includes("失败"));
  assert.ok(findButton(html, "重试"));
  assert.ok(text.includes("已摘要到消息 12"));
  assert.ok(text.includes("待处理到 14"));
  assert.ok(text.includes("失败 0 · 空区间 1 · 被替代 0"));
  assert.ok(text.includes("摘要生成超时"));
  assert.ok(text.includes("记忆网络"));
  assert.ok(html.includes('data-slot="memory-graph-panel"'));
  assert.ok(text.includes("当前立场"));
  assert.ok(text.includes("查看完整立场"));
  assert.ok(text.includes("当前主线在科技，保持轻仓。"));
  assert.ok(text.includes("更新于"));
  assert.ok(text.includes("待回答"));
  assert.ok(text.includes("明天是否加仓？"));
  assert.ok(text.includes("最近判断"));
  assert.ok(text.includes("算力分歧"));
  assert.ok(text.includes("信心 72%"));
  assert.ok(text.includes("量能不足，不宜追高。"));
  assert.ok(text.includes("未结束的计划"));
  assert.ok(text.includes("生效中"));
  assert.ok(text.includes("回踩均线低吸"));

  // 摘要重试 mutation：成功 toast + 失效 memory tab 前缀。
  const mutation = sink.mutations[0];
  assert.ok(mutation);
  await mutation.onSuccess({ line: "room:7", retried: true }, { line: "room:7" });
  assert.ok(sink.toasts.some((item) => item.message === "已触发摘要重试"));
  assert.ok(
    hasInvalidation(sink, qk.agents.tabPrefix(A1, "memory")),
    "摘要重试应失效 memory tab 前缀",
  );
});

test("记忆 tab：无 task:job:run 时失败摘要不显示重试并标明原因", () => {
  const detail = renderDetail(`/admin-v2/agents/${A1}?tab=memory`, [
    [["admin", "me"], query(MEMORY_READER_ME)],
    [qk.agents.memoryDigests(A1), query(DIGESTS)],
    [qk.agents.memory(A1), query(MEMORY_DATA)],
  ]);
  assert.equal(findButton(detail.html, "重试"), undefined);
  const text = visibleText(detail.html);
  assert.ok(text.includes("只读：缺少 task:job:run 权限，失败摘要不能重试。"));
  assert.ok(text.includes("摘要生成超时"));
});

test("MemoryTab：空摘要、空卡片、错误带请求 ID、刷新保留旧数据", () => {
  resetAssetTabsTest();
  const emptyDigests = renderSsr(createElement(MemoryTab, { agentId: A1 }), {
    queries: [
      [qk.agents.memoryDigests(A1), query({ lines: [], items: [], count: 0 })],
      [
        qk.agents.memory(A1),
        query({
          ...MEMORY_DATA,
          agenda: [],
          notes: [],
          plans: [],
        }),
      ],
    ],
  });
  const emptyText = visibleText(emptyDigests);
  assert.ok(emptyText.includes("切换会话后会在后台生成摘要"));
  assert.ok(emptyText.includes("暂无待回答议程"));
  assert.ok(emptyText.includes("还没有笔记"));
  assert.ok(emptyText.includes("暂无未结束计划"));

  resetAssetTabsTest();
  const error = renderSsr(createElement(MemoryTab, { agentId: A1 }), {
    queries: [
      [qk.agents.memoryDigests(A1), query(DIGESTS)],
      [
        qk.agents.memory(A1),
        errorQuery(httpError("记忆加载失败", 400, { request_id: "req-memory-1" })),
      ],
    ],
  });
  const errorText = visibleText(error);
  assert.ok(errorText.includes("记忆加载失败"));
  assert.ok(errorText.includes("req-memory-1"));
  assert.ok(error.includes('data-slot="error-state"'));

  resetAssetTabsTest();
  const stale = renderSsr(createElement(MemoryTab, { agentId: A1 }), {
    queries: [
      [qk.agents.memoryDigests(A1), query(DIGESTS)],
      [
        qk.agents.memory(A1),
        staleQuery(MEMORY_DATA, httpError("刷新超时", 400, { request_id: "req-memory-2" })),
      ],
    ],
  });
  const staleText = visibleText(stale);
  assert.ok(staleText.includes("当前立场"));
  assert.ok(staleText.includes("刷新超时，下面仍是上次的结果"));
  assert.ok(staleText.includes("非最新"));
  assert.ok(stale.includes('data-slot="async-content-stale-error"'));
});
