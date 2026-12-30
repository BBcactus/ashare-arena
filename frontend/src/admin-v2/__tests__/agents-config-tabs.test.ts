/**
 * 管理后台 T2.7 Agent 详情配置类 tab（tools / channels / subscriptions / outputs /
 * commitments / autonomy）。
 *
 * 覆盖验收（plan §1 T2.7 / §3 parity #8）：
 * - 六个配置 tab 归入详情 6 组一级 Tab 的对应组，`?tab=...` 直达且已迁移；
 * - tools：交易开关（可写 trading.write / 恢复跟随角色 / 非交易角色只读）+ 工具目录分组搜索 + 空态；
 * - channels：provider 卡（已配置「新增绑定」/ 未配置「去配置」v2 `/admin-v2/channels`）+ 绑定表 +
 *   create/update/delete mutation 成功 toast 与失效、失败不弹 toast；
 * - subscriptions：只读（无 mutation），订阅事件 + 唤醒预算 + 默认订阅已退订提示；
 * - outputs：类型分段 + 搜索 + 列表（空态 / limit 提示 / 错误 / 非最新）与正文详情（加载 / 错误 / gap 空态 / 正文为空 / 下载复制按钮）；
 * - commitments：承诺卡（节奏 / 状态 / 原话与本轮答复 / 要求 / 排程阻塞原因）+ 到期实例表 + 空态；
 * - autonomy：禁用入口开关（切换 mutation）+ 时间线分类筛选/分页/gaps + 空态；
 * - 六个 tab 的首载骨架 / 首载错误带 request id / 刷新保留旧数据 + 非最新一致。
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
import type { AdminAutonomyCategory } from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface ConfigTabsSink {
  queries: Array<Record<string, any>>;
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  invalidations: unknown[];
  mutationPending: boolean;
}

function resetConfigTabsTest(mutationPending = false): ConfigTabsSink {
  const sink: ConfigTabsSink = {
    queries: [],
    mutations: [],
    toasts: [],
    calls: [],
    invalidations: [],
    mutationPending,
  };
  (globalThis as any).__agentsTest = sink;
  return sink;
}

stubSsrModule(
  "@tanstack/react-query",
  `
const sink = () => (globalThis.__agentsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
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
    throw new Error('SSR 渲染测试未配置查询 ' + id + '：先用 renderSsr({ queries }) 或 setSsrQuery(queryKey, query(...)) 预置');
  }
  return queries[id];
};
export const useQuery = (options) => {
  sink().queries.push(options);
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
const sink = () => (globalThis.__agentsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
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
const sink = () => (globalThis.__agentsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], mutationPending: false });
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
// T2.8 资产/上下文类 tab 依赖（详情壳静态 import 四个 tab，缺一个都会让模块解析失败）。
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

const { qk } = await import("../api/query-keys.ts");
const { formatBeijingTime } = await import("../../lib/time.ts");
const { AgentDetailPage } = await import(
  "../pages/agents/AgentDetailPage.tsx"
);
const { OutputDetailView } = await import(
  "../pages/agents/tabs/Outputs.tsx"
);
const model = await import("../pages/agents/agent-model.ts");

// ---------------------------------------------------------------------------
// fixture 与 DOM 探针
// ---------------------------------------------------------------------------

const A1 = "11111111-1111-4111-8111-111111111111";

const SUPER_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["*"],
  session_id: "sess-1",
};
const AGENT_READER_ME = {
  admin: { id: 2, username: "auditor", role: "viewer" },
  role: { name: "viewer" },
  permissions: ["agent:agent:read"],
  session_id: "sess-2",
};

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

function baseDetail(overrides: Record<string, unknown> = {}) {
  return {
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
    ...overrides,
  };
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

function openTag(tag: string): string {
  return tag.slice(0, tag.indexOf(">") + 1);
}

function hasDisabledAttr(tagOrAttrs: string): boolean {
  return /\sdisabled(?:=""|(?=\s|>))/.test(tagOrAttrs);
}

function h1Count(html: string): number {
  return (html.match(/<h1\b/g) ?? []).length;
}

function attrOf(tag: string, name: string): string | null {
  const match = tag.match(new RegExp(`\\b${name}="([^"]*)"`));
  return match ? match[1] : null;
}

function activeTabText(html: string): string[] {
  return (stripComments(html).match(/<button\b[^>]*\brole="tab"[^>]*>[\s\S]*?<\/button>/g) ?? [])
    .filter((button) => /data-state="active"|aria-selected="true"/.test(openTag(button)))
    .map((button) => visibleText(button));
}

function renderDetail(
  entry: string,
  queries: ReadonlyArray<readonly [unknown, unknown]>,
  mutationPending = false,
): { html: string; sink: ConfigTabsSink } {
  const sink = resetConfigTabsTest(mutationPending);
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
        [qk.agents.detail(A1), query(baseDetail())],
        ...(hasMe ? [] : [[["admin", "me"], query(SUPER_ME)] as const]),
        ...queries,
      ],
    },
  );
  return { html, sink };
}

async function runMutationSuccess(
  sink: ConfigTabsSink,
  index: number,
  data: unknown,
  variables: unknown,
): Promise<void> {
  const mutation = sink.mutations[index];
  assert.ok(mutation, `未捕获第 ${index} 个 mutation`);
  await mutation.onSuccess(data, variables);
}

function runMutationError(
  sink: ConfigTabsSink,
  index: number,
  error: unknown,
  variables: unknown,
): void {
  const mutation = sink.mutations[index];
  assert.ok(mutation, `未捕获第 ${index} 个 mutation`);
  mutation.onError(error, variables);
}

function hasInvalidation(sink: ConfigTabsSink, expectedKey: unknown): boolean {
  const expected = queryKeyId(expectedKey);
  return sink.invalidations.some((key) => queryKeyId(key) === expected);
}

// ---- fixtures -------------------------------------------------------------

const TOOLS_DATA = {
  agent_id: A1,
  role: "游资",
  trading_enabled: true,
  role_capabilities: ["market.read", "trading.write"],
  capabilities: ["market.read", "trading.write"],
  capabilities_source: "role",
  capabilities_override: null,
  counts: { registered: 84 },
  tools: [
    { name: "order_place", description: "提交限价委托" },
    { name: "market_quote", description: "" },
    { name: "agent_note_write", description: "写一条笔记" },
  ],
};

const TOOLS_OVERRODE_DATA = {
  ...TOOLS_DATA,
  capabilities_source: "agent",
  capabilities_override: ["trading.write"],
};

const TOOLS_NON_TRADING_DATA = {
  ...TOOLS_DATA,
  trading_enabled: false,
  capabilities: ["market.read"],
  role_capabilities: ["market.read"],
};

const CHANNEL_BINDING = {
  id: 33,
  provider: "feishu",
  target_type: "user",
  external_type: "open_id",
  external_id_masked: "ou_***abc",
  external_name: "交易群",
  target_kind: "user",
  target_id: "ou_123",
  direction: "both",
  reply_mode: "mirror",
  notify: true,
  enabled: true,
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-02T00:00:00Z",
};

const CHANNELS_DATA = {
  agent_id: A1,
  bindings: [CHANNEL_BINDING],
  identities: [],
  providers: [
    {
      provider: "feishu",
      label: "飞书",
      state: "enabled",
      configured: true,
      enabled: true,
      source: "env",
      missing: [],
      capabilities: [],
    },
    {
      provider: "wecom",
      label: "企微",
      state: "unconfigured",
      configured: false,
      enabled: false,
      source: "none",
      missing: ["app_id"],
      capabilities: [],
    },
  ],
  reply_modes: ["mirror", "mention_only", "off"],
  target_types: ["user", "group"],
  as_of: "2026-12-20T00:00:00Z",
};

const CHANNELS_EMPTY_DATA = { ...CHANNELS_DATA, bindings: [] };

const SUBSCRIPTIONS_DATA = {
  agent_id: A1,
  role: "游资",
  playbook_id: 11,
  on: ["market.limit_up", "trading.order_filled", "agent.custom"],
  where: {},
  priority: 3,
  budget: {
    max_wakes_per_day: 20,
    quiet_hours: [22, 7],
    coalesce_ms: 1500,
    custom_flag: "x",
  },
  items: [
    { pattern: "market.limit_up", source: "role", default: true },
    { pattern: "trading.order_filled", source: "playbook", default: false },
    { pattern: "agent.custom", source: "manual", default: false },
  ],
  default_subscriptions: ["market.limit_up", "market.break_board"],
  role_preset: [],
  playbook_preset: [],
  suggested_subscriptions: [],
};

const OUTPUT_ITEM = {
  id: "out1",
  agent_id: A1,
  slug: "2026-12-20-diary",
  kind: "diary",
  title: "12-20 复盘",
  as_of: "2026-12-20T07:05:00Z",
  visibility: "owner",
  room_id: null,
  excerpt: "今日打板情绪回暖",
  source_path: null,
  content_path: null,
  version: 1,
  size_bytes: 100,
  content_sha256: "abc",
  trace_id: null,
  created_at: null,
  updated_at: null,
};

const OUTPUTS_FACT = {
  fact: { items: [OUTPUT_ITEM], count: 1, limit: 50 },
  gap: null,
};

const OUTPUTS_TRUNCATED_FACT = {
  fact: { items: [OUTPUT_ITEM], count: 50, limit: 50 },
  gap: null,
};

const OUTPUTS_EMPTY_FACT = {
  fact: { items: [], count: 0, limit: 50 },
  gap: null,
};

const OUTPUT_DETAIL = {
  ...OUTPUT_ITEM,
  content_md: "## 今日复盘\n\n涨停梯队完整。",
};

const COMMITMENT_VIEW_SCHEDULED = {
  commitment: {
    commitment_id: "c1",
    title: "每日复盘涨停梯队",
    cadence: "every_trading_day" as const,
    cadence_weekday: null,
    due_at: "2026-12-22T01:30:00Z",
    execution_window_seconds: 600,
    required_tools: ["market.limit_up"],
    required_artifacts: ["diary"],
    data_window: null,
    source_message_id: 5,
    reply_message_id: 6,
    created_by: "agent",
    created_at: null,
    canceled_at: null,
    superseded_by: null,
    superseded_at: null,
  },
  scheduled: true,
  scheduling_status: "scheduled",
  scheduling_reasons: [],
  scheduling_reason_text: [],
  next_trigger_at: "2026-12-22T01:30:00Z",
  occurrences: [
    {
      agenda_id: 101,
      occurrence_at: "2026-12-20T01:30:00Z",
      deadline: "2026-12-20T01:40:00Z",
      trigger_event_id: null,
      delivered_at: null,
      agenda_status: "done",
      status: "fulfilled",
      status_text: "已兑现",
      verified: true,
      actionable: true,
      replay_allowed: false,
      reasons: [],
      reason_text: [],
      run_ids: [7],
      tool_call_ids: ["call_1"],
      artifact_ids: ["note:12"],
      claims: ["已写完复盘"],
      next_occurrence_at: null,
    },
  ],
  source_message: {
    id: 5,
    role: "user",
    content: "每天收盘后复盘涨停梯队",
    created_at: null,
    recalled: false,
  },
  reply_message: {
    id: 6,
    role: "agent",
    content: "好，每个交易日 09:30 复盘",
    created_at: null,
    recalled: false,
  },
};

const COMMITMENT_VIEW_UNSCHEDULED = {
  commitment: {
    ...COMMITMENT_VIEW_SCHEDULED.commitment,
    commitment_id: "c2",
    title: "周度代码整理",
    cadence: "once" as const,
    due_at: "2026-12-21T01:00:00Z",
    required_tools: [],
    required_artifacts: [],
    superseded_by: "c9",
  },
  scheduled: false,
  scheduling_status: "blocked",
  scheduling_reasons: ["window_closed"],
  scheduling_reason_text: ["执行窗口已过"],
  next_trigger_at: null,
  occurrences: [],
  source_message: {
    id: 8,
    role: "user",
    content: "周末整理一下自选池",
    created_at: null,
    recalled: true,
  },
  reply_message: null,
};

const COMMITMENT_VIEW_CANCELED = {
  commitment: {
    ...COMMITMENT_VIEW_SCHEDULED.commitment,
    commitment_id: "c3",
    title: "每周三读盘",
    cadence: "weekly" as const,
    cadence_weekday: 3,
    canceled_at: "2026-12-19T00:00:00Z",
  },
  scheduled: false,
  scheduling_status: "canceled",
  scheduling_reasons: [],
  scheduling_reason_text: [],
  next_trigger_at: null,
  occurrences: [],
  source_message: null,
  reply_message: null,
};

const COMMITMENTS_DATA = {
  items: [
    COMMITMENT_VIEW_SCHEDULED,
    COMMITMENT_VIEW_UNSCHEDULED,
    COMMITMENT_VIEW_CANCELED,
  ],
  count: 3,
};

const AUTONOMY_DATA = {
  agent_id: A1,
  items: [
    {
      id: "a1",
      source: "audit",
      at: "2026-12-20T03:04:05Z",
      category: "memory",
      action: "memory_write",
      action_label: "写记忆",
      summary: "写入交易复盘记忆",
      result: "success",
      trace_id: "trace-1",
      detail: { key: "value" },
    },
    {
      id: "a2",
      source: "event",
      at: null,
      category: "",
      action: "wake",
      action_label: "唤醒",
      summary: "定时唤醒",
      result: "failed",
      trace_id: "",
      detail: {},
    },
  ],
  category: null,
  counts: { memory: 1 },
  categories: [
    {
      value: "memory",
      label: "记忆",
      note: "记忆读写",
      switch_key: "strategy_write" as const,
      count: 1,
    },
    {
      value: "plan",
      label: "计划",
      note: "无开关",
      switch_key: null,
      count: 0,
    },
  ],
  switches: [
    {
      key: "web_access",
      label: "联网访问",
      scope: "agent",
      description: "允许联网检索",
      categories: ["web"] as AdminAutonomyCategory[],
      enabled: true,
    },
    {
      key: "strategy_write",
      label: "策略写入",
      scope: "agent",
      description: "允许改策略",
      categories: ["memory"] as AdminAutonomyCategory[],
      enabled: false,
    },
  ],
  gaps: ["站内信投递记录未纳入"],
  pagination: { page: 1, page_size: 20, total: 2, total_pages: 1 },
};

const AUTONOMY_EMPTY_DATA = {
  ...AUTONOMY_DATA,
  items: [],
  pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 },
};

const AUTONOMY_KEY = () => qk.agents.autonomy(A1, { page: 1, pageSize: 20 });

// ---------------------------------------------------------------------------
// 纯模型
// ---------------------------------------------------------------------------

test("T2.7 六个配置 tab 已迁并归入详情对应一级组", () => {
  const expected: ReadonlyArray<readonly [string, string, string]> = [
    ["tools", "config", "工具"],
    ["autonomy", "config", "自主活动"],
    ["subscriptions", "assets", "订阅"],
    ["outputs", "assets", "产出"],
    ["commitments", "assets", "承诺"],
    ["style", "assets", "风格评估"],
    ["channels", "messaging", "渠道"],
  ];
  for (const [tab, groupKey, label] of expected) {
    const resolved = model.resolveAgentDetailTab(tab);
    assert.equal(resolved.tab, tab);
    assert.equal(resolved.group.key, groupKey, `${tab} 应归 ${groupKey}`);
    assert.equal(resolved.leaf.label, label, `${tab} 叶子标签`);
    assert.equal(resolved.leaf.migrated, true, `${tab} 应已迁移`);
    assert.equal(resolved.migrated, true);
  }
  assert.deepEqual(
    model.AGENT_DETAIL_TABS.filter((item: { migrated: boolean }) => item.migrated).map(
      (item: { value: string }) => item.value,
    ),
    [
      "overview",
      "mandate",
      "tools",
      "rules",
      "autonomy",
      "subscriptions",
      "outputs",
      "commitments",
      "style",
      "channels",
      "apikeys",
      "runs",
      "cost",
      "context",
      "memory",
      "audit",
    ],
  );
  const remaining = model.AGENT_DETAIL_TABS.filter(
    (item: { migrated: boolean }) => !item.migrated,
  ).map((item: { value: string }) => item.value);
  assert.deepEqual(remaining, []);
  const promptsAlias = model.resolveAgentDetailTab("prompts");
  assert.equal(promptsAlias.migrated, true);
  assert.equal(promptsAlias.tab, "context");
});

test("工具分组 / 渠道草稿 / 订阅预算 / 产出与承诺与自主活动文案纯函数", () => {
  assert.equal(model.toolGroup("order_place"), "交易与账户");
  assert.equal(model.toolGroup("position_query"), "交易与账户");
  assert.equal(model.toolGroup("market_quote"), "行情与研究");
  assert.equal(model.toolGroup("flow_rank"), "行情与研究");
  assert.equal(model.toolGroup("strategy_write"), "策略与风控");
  assert.equal(model.toolGroup("contest_join"), "比赛");
  assert.equal(model.toolGroup("agent_note_write"), "协作与记忆");
  assert.equal(model.toolGroup("weird_tool"), "其它工具");
  assert.deepEqual(
    model.toolGroupNames([
      { name: "order_place" },
      { name: "market_quote" },
      { name: "order_cancel" },
      { name: "agent_note_write" },
    ]),
    ["交易与账户", "协作与记忆", "行情与研究"].sort(),
  );

  const draft = model.emptyChannelDraft("feishu");
  assert.deepEqual(draft, {
    provider: "feishu",
    target_type: "user",
    target_id: "",
    external_name: "",
    reply_mode: "mirror",
    enabled: true,
  });
  assert.equal(model.channelDraftTargetReady(null), false);
  assert.equal(model.channelDraftTargetReady(draft), false);
  assert.equal(model.channelDraftTargetReady({ ...draft, target_id: "  " }), false);
  assert.equal(model.channelDraftTargetReady({ ...draft, target_id: "ou_1" }), true);
  assert.deepEqual(
    model.channelDraftToInput({
      provider: "feishu",
      target_type: "group",
      target_id: " oc_9 ",
      external_name: " 群 ",
      reply_mode: "mention_only",
      enabled: false,
    }),
    {
      provider: "feishu",
      target_type: "group",
      target_id: "oc_9",
      reply_mode: "mention_only",
      enabled: false,
      external_name: "群",
    },
  );
  assert.equal(
    model.channelDraftToInput({ ...draft, target_id: " ou_1 " }).external_name,
    null,
  );
  assert.equal(model.channelCreatedToast(7, 0), "已保存通道绑定 #7");
  assert.equal(
    model.channelCreatedToast(7, 2),
    "已保存通道绑定 #7，同时停用了 2 个旧绑定",
  );
  assert.equal(model.channelDeletedToast(7), "已删除通道绑定 #7");
  assert.equal(model.CHANNEL_UPDATED_TOAST, "已更新通道绑定");
  assert.equal(model.channelBindingTargetText(CHANNEL_BINDING), "交易群");
  assert.equal(
    model.channelBindingTargetText({ ...CHANNEL_BINDING, external_name: null }),
    "ou_***abc",
  );
  assert.match(
    model.agentChannelFailureMessage(httpError("denied", 403)),
    /^保存失败：.+/,
  );
  assert.match(
    model.agentTradingSwitchFailureMessage(httpError("denied", 403)),
    /^保存失败：.+/,
  );

  assert.equal(model.subscriptionBudgetValue("quiet_hours", [22, 7]), "22:00–07:00");
  assert.equal(model.subscriptionBudgetValue("quiet_hours", [9, 5]), "09:00–05:00");
  assert.equal(model.subscriptionBudgetValue("coalesce_ms", 1500), "1.5 秒");
  assert.equal(model.subscriptionBudgetValue("custom", "x"), "x");
  assert.equal(model.subscriptionBudgetValue("custom", { a: 1 }), '{"a":1}');
  assert.deepEqual(
    model.subscriptionBudgetEntries({
      max_wakes_per_day: 20,
      quiet_hours: [22, 7],
    }),
    [
      { key: "max_wakes_per_day", label: "每日唤醒上限", value: "20" },
      { key: "quiet_hours", label: "静默时段", value: "22:00–07:00" },
    ],
  );
  assert.deepEqual(
    model.mutedDefaultSubscriptions(["a", "b", "c"], ["a", "c"]),
    ["b"],
  );

  assert.equal(model.outputsEmptyMessage("all", ""), "还没有产出");
  assert.equal(model.outputsEmptyMessage("diary", ""), "没有符合条件的产出");
  assert.equal(model.outputsEmptyMessage("all", " 复盘 "), "没有符合条件的产出");
  assert.equal(model.outputDownloadFilename("12-20 复盘"), "12-20 复盘.md");
  assert.equal(model.outputDownloadFilename('a/b:c*d?"e<f>g|h'), "a_b_c_d__e_f_g_h.md");
  assert.equal(model.outputDownloadFilename("   "), "output.md");

  assert.equal(
    model.commitmentMetaLine(COMMITMENT_VIEW_SCHEDULED),
    `每个交易日 · 下次 ${formatBeijingTime("2026-12-22T01:30:00Z", { date: true, fallback: "—" })}`,
  );
  assert.equal(model.commitmentMetaLine(COMMITMENT_VIEW_UNSCHEDULED), "一次 · 已被改期替代");
  assert.equal(model.commitmentMetaLine(COMMITMENT_VIEW_CANCELED), "每周周三 · 已取消");
  assert.equal(
    model.latestCommitmentOccurrence(COMMITMENT_VIEW_SCHEDULED)?.agenda_id,
    101,
  );
  assert.equal(model.latestCommitmentOccurrence(COMMITMENT_VIEW_UNSCHEDULED), null);
  assert.equal(model.commitmentSourceLead(false), "原话：");
  assert.equal(model.commitmentSourceLead(true), "原话（已撤回）：");

  assert.equal(
    model.autonomySwitchToast("web_access", true),
    "已启用「web_access」，下一次唤醒按新状态执行",
  );
  assert.equal(
    model.autonomySwitchToast("web_access", false),
    "已禁用「web_access」，相关入口会立即被拦住",
  );
  assert.equal(model.autonomyEmptyMessage(""), "这个 agent 还没有自主活动记录");
  assert.equal(model.autonomyEmptyMessage("memory"), "这一类还没有自主活动");
  assert.equal(model.autonomyDetailText(null), "—");
  assert.equal(model.autonomyDetailText(undefined), "—");
  assert.equal(model.autonomyDetailText("文本"), "文本");
  assert.equal(model.autonomyDetailText(3), "3");
  assert.equal(model.autonomyDetailText(false), "false");
  assert.equal(model.autonomyDetailText({ a: 1 }), '{\n  "a": 1\n}');
  assert.equal(
    model.autonomySwitchScopeText(
      { categories: ["memory"] as AdminAutonomyCategory[] },
      [{ value: "memory" as AdminAutonomyCategory, label: "记忆" }],
    ),
    "管住 记忆",
  );
  assert.equal(model.autonomyUnswitchableNote(AUTONOMY_DATA.categories), "计划（无开关）");
  assert.equal(model.agentRecordTime(null), "—");
  assert.equal(
    model.agentRecordTime("2026-12-20T03:04:05Z"),
    formatBeijingTime("2026-12-20T03:04:05Z", { date: true, fallback: "—" }),
  );
});

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------

test("工具 tab：?tab=tools 直达，交易开关 + 工具目录", () => {
  const { html } = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), query(TOOLS_DATA)],
  ]);
  assert.equal(h1Count(html), 1);
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("配置"));
  assert.ok(tabs.includes("工具"));
  const text = visibleText(html);
  assert.match(text, /交易开关/);
  assert.match(text, /trading\.write/);
  assert.match(text, /跟随角色/);
  assert.match(text, /全部 84 个工具可见/);
  assert.match(text, /可交易 · 交易角色默认可交易，关掉后这个 agent 不能下单 \/ 撤单。/);
  assert.match(text, /所有 MCP 工具对所有 agent 可见/);
  assert.match(text, /工具目录/);
  assert.match(text, /order_place/);
  assert.match(text, /提交限价委托/);
  assert.match(text, /market_quote/);
  assert.match(text, /交易与账户/);
  assert.match(text, /行情与研究/);
  assert.match(text, /协作与记忆/);
  assert.match(text, /全部分类/);
  const search = html.match(/<input\b[^>]*aria-label="搜索工具"[^>]*>/);
  assert.ok(search, "缺工具搜索框");
  assert.equal(attrOf(search![0], "placeholder"), "搜索工具名称 / 描述");
  assert.match(html, /data-slot="agent-tools-tab"/);
  assert.ok(html.includes('aria-label="查看 order_place"'));
  assert.equal(findButton(html, "恢复跟随角色"), undefined);
});

test("工具 tab：独立配置可恢复跟随角色，非交易角色只读", () => {
  const agentOwned = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), query(TOOLS_OVERRODE_DATA)],
  ]);
  const ownedText = visibleText(agentOwned.html);
  assert.match(ownedText, /独立配置/);
  assert.ok(findButton(agentOwned.html, "恢复跟随角色"), "缺恢复跟随角色按钮");

  const nonTrading = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), query(TOOLS_NON_TRADING_DATA)],
  ]);
  const readOnlyText = visibleText(nonTrading.html);
  assert.match(readOnlyText, /非交易角色/);
  assert.match(readOnlyText, /不可交易 · 角色 kind 不是交易角色，开关只读。/);
  const switchTag = nonTrading.html.match(/<button\b[^>]*\bid="agent-trading"[^>]*>/);
  assert.ok(switchTag, "缺交易开关");
  assert.ok(hasDisabledAttr(switchTag![0]), "非交易角色开关应禁用");
});

test("工具 tab：空目录 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [
      qk.agents.tools(A1),
      query({ ...TOOLS_DATA, tools: [] }),
    ],
  ]);
  assert.match(visibleText(empty.html), /没有符合条件的工具/);

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), loadingQuery()],
  ]);
  assert.match(visibleText(loading.html), /工具目录/);

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [
      qk.agents.tools(A1),
      errorQuery(httpError("boom", 500, { request_id: "req-tools-1" })),
    ],
  ]);
  const failedText = visibleText(failed.html);
  assert.match(failedText, /请求 ID：req-tools-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [
      qk.agents.tools(A1),
      staleQuery(TOOLS_DATA, httpError("boom", 500, { request_id: "req-tools-2" })),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-tools-2/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /order_place/);
});

test("工具 tab mutation：成功 toast + 失效 tools 前缀，失败不弹 toast", async () => {
  const { sink } = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), query(TOOLS_DATA)],
  ]);
  assert.equal(sink.mutations.length, 1);
  await runMutationSuccess(
    sink,
    0,
    { agent_id: A1, capabilities_override: ["trading.write"], changed: true },
    true,
  );
  assert.deepEqual(sink.toasts, [
    { level: "success", message: "已更新可交易开关，下一次下单判定按新值生效" },
  ]);
  assert.ok(hasInvalidation(sink, qk.agents.list()), "应失效列表");
  assert.ok(hasInvalidation(sink, qk.audit.all()), "应失效审计");
  assert.ok(hasInvalidation(sink, qk.agents.tabPrefix(A1, "tools")), "应失效 tools 前缀");

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    [qk.agents.tools(A1), query(TOOLS_DATA)],
  ]);
  runMutationError(failed.sink, 0, httpError("denied", 403), true);
  assert.equal(failed.sink.toasts.length, 0, "失败不弹 toast（就地报错）");
});

// ---------------------------------------------------------------------------
// 渠道
// ---------------------------------------------------------------------------

test("渠道 tab：?tab=channels 直达，provider 卡 + 绑定表", () => {
  const { html } = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [qk.agents.channels(A1), query(CHANNELS_DATA)],
  ]);
  assert.equal(h1Count(html), 1);
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("消息"));
  const text = visibleText(html);
  assert.match(text, /飞书/);
  assert.match(text, /已启用/);
  assert.match(text, /企微/);
  assert.match(text, /未配置/);
  assert.ok(findButton(html, "新增绑定"));
  assert.match(text, /去配置/);
  assert.ok(html.includes('href="/admin-v2/channels"'), "去配置应指向 v2 /admin-v2/channels");
  assert.match(text, /绑定 1/);
  assert.match(text, /交易群/);
  assert.match(text, /ou_\*\*\*abc/);
  assert.match(text, /私聊/);
  assert.match(text, /镜像回复/);
  assert.match(text, /仅被 @ 时/);
  assert.match(text, /不回复/);
  assert.ok(html.includes('aria-label="关闭通知"'));
  assert.ok(html.includes('aria-label="停用绑定"'));
  assert.ok(html.includes('aria-label="解绑"'));
  assert.match(html, /data-slot="agent-channels-tab"/);
});

test("渠道 tab：空绑定 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [qk.agents.channels(A1), query(CHANNELS_EMPTY_DATA)],
  ]);
  assert.match(visibleText(empty.html), /还没绑渠道；配好凭据后点上方「新增绑定」。/);

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [qk.agents.channels(A1), loadingQuery()],
  ]);
  assert.match(loading.html, /data-slot="table-skeleton"|animate-pulse/);

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [
      qk.agents.channels(A1),
      errorQuery(httpError("boom", 500, { request_id: "req-ch-1" })),
    ],
  ]);
  const failedText = visibleText(failed.html);
  assert.match(failedText, /请求 ID：req-ch-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [
      qk.agents.channels(A1),
      staleQuery(CHANNELS_DATA, httpError("boom", 500, { request_id: "req-ch-2" })),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-ch-2/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /交易群/);
});

test("渠道 tab mutation：create/update/delete 成功 toast 与失效、失败不弹 toast", async () => {
  const { sink } = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [qk.agents.channels(A1), query(CHANNELS_DATA)],
  ]);
  assert.equal(sink.mutations.length, 3);

  const draft = model.emptyChannelDraft("feishu");
  await runMutationSuccess(
    sink,
    0,
    { binding: { ...CHANNEL_BINDING, id: 77 }, deactivated_bindings: 2 },
    draft,
  );
  assert.deepEqual(sink.toasts[0], {
    level: "success",
    message: "已保存通道绑定 #77，同时停用了 2 个旧绑定",
  });
  assert.ok(hasInvalidation(sink, qk.agents.tabPrefix(A1, "channels")));

  await runMutationSuccess(
    sink,
    1,
    { binding: { ...CHANNEL_BINDING, notify: false } },
    { bindingId: 33, patch: { notify: false } },
  );
  assert.deepEqual(sink.toasts[1], { level: "success", message: "已更新通道绑定" });

  await runMutationSuccess(
    sink,
    2,
    { binding: CHANNEL_BINDING },
    { bindingId: 33 },
  );
  assert.deepEqual(sink.toasts[2], {
    level: "success",
    message: "已删除通道绑定 #33",
  });
  assert.deepEqual(sink.toasts.length, 3);

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    [qk.agents.channels(A1), query(CHANNELS_DATA)],
  ]);
  runMutationError(failed.sink, 0, httpError("denied", 403), draft);
  runMutationError(failed.sink, 1, httpError("denied", 403), {
    bindingId: 33,
    patch: { enabled: false },
  });
  runMutationError(failed.sink, 2, httpError("denied", 403), { bindingId: 33 });
  assert.equal(failed.sink.toasts.length, 0, "失败不弹 toast（就地报错）");
});

// ---------------------------------------------------------------------------
// 订阅
// ---------------------------------------------------------------------------

test("订阅 tab：?tab=subscriptions 直达，只读列表 + 唤醒预算", () => {
  const { html, sink } = renderDetail(
    `/admin-v2/agents/${A1}?tab=subscriptions`,
    [[qk.agents.subscriptions(A1), query(SUBSCRIPTIONS_DATA)]],
  );
  assert.equal(h1Count(html), 1);
  assert.equal(sink.mutations.length, 0, "订阅 tab 只读，不应有 mutation");
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("资产"));
  assert.ok(tabs.includes("订阅"));
  const text = visibleText(html);
  assert.match(text, /订阅事件 3/);
  assert.match(text, /涨停/);
  assert.match(text, /market\.limit_up/);
  assert.match(text, /成交/);
  assert.match(text, /trading\.order_filled/);
  assert.match(text, /角色预设/);
  assert.match(text, /打法预设/);
  assert.match(text, /手动/);
  assert.match(text, /默认/);
  assert.match(text, /默认订阅已退订：/);
  assert.match(text, /market\.break_board/);
  assert.match(text, /唤醒预算/);
  assert.match(text, /优先级/);
  assert.match(text, /每日唤醒上限/);
  assert.match(text, /静默时段/);
  assert.match(text, /22:00–07:00/);
  assert.match(text, /事件合并窗口/);
  assert.match(text, /1\.5 秒/);
  assert.match(text, /custom_flag/);
  assert.match(html, /data-slot="agent-subscriptions-tab"/);
  assert.equal(findButton(html, "保存"), undefined, "订阅 tab 不开放写入");
});

test("订阅 tab：空态 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=subscriptions`, [
    [
      qk.agents.subscriptions(A1),
      query({
        ...SUBSCRIPTIONS_DATA,
        items: [],
        on: [],
        default_subscriptions: [],
        priority: null,
        budget: {},
      }),
    ],
  ]);
  const emptyText = visibleText(empty.html);
  assert.match(emptyText, /这个 agent 没有订阅任何事件/);
  assert.match(emptyText, /唤醒预算/);
  assert.match(emptyText, /优先级 —/);

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=subscriptions`, [
    [qk.agents.subscriptions(A1), loadingQuery()],
  ]);
  assert.match(loading.html, /data-slot="table-skeleton"|animate-pulse/);

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=subscriptions`, [
    [
      qk.agents.subscriptions(A1),
      errorQuery(httpError("boom", 500, { request_id: "req-sub-1" })),
    ],
  ]);
  assert.match(visibleText(failed.html), /请求 ID：req-sub-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=subscriptions`, [
    [
      qk.agents.subscriptions(A1),
      staleQuery(
        SUBSCRIPTIONS_DATA,
        httpError("boom", 500, { request_id: "req-sub-2" }),
      ),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /market\.limit_up/);
});

// ---------------------------------------------------------------------------
// 产出
// ---------------------------------------------------------------------------

test("产出 tab：?tab=outputs 直达，列表项 + 元信息 + 搜索/类型控件", () => {
  const { html, sink } = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [qk.agents.outputs(A1), query(OUTPUTS_FACT)],
  ]);
  assert.equal(h1Count(html), 1);
  assert.equal(sink.mutations.length, 0, "产出 tab 只读");
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("资产"));
  assert.ok(tabs.includes("产出"));
  const text = visibleText(html);
  assert.match(text, /产出 1 条/);
  assert.match(text, /全部/);
  assert.match(text, /日记/);
  assert.match(text, /计划复盘/);
  assert.match(text, /owner 已确认/);
  assert.match(
    text,
    new RegExp(formatBeijingTime("2026-12-20T07:05:00Z", { date: true, fallback: "—" })),
  );
  assert.match(text, /12-20 复盘/);
  assert.match(text, /今日打板情绪回暖/);
  const search = html.match(/<input\b[^>]*aria-label="搜索产出"[^>]*>/);
  assert.ok(search, "缺产出搜索框");
  assert.equal(attrOf(search![0], "placeholder"), "搜索标题或行内正文");
  assert.ok(findButton(html, "搜索"));
  assert.match(html, /data-slot="agent-outputs-tab"/);
});

test("产出 tab：空态 / limit 提示 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [qk.agents.outputs(A1), query(OUTPUTS_EMPTY_FACT)],
  ]);
  assert.match(visibleText(empty.html), /还没有产出/);

  const truncated = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [qk.agents.outputs(A1), query(OUTPUTS_TRUNCATED_FACT)],
  ]);
  assert.match(
    visibleText(truncated.html),
    /仅显示最近 50 条，可按类型或关键词缩小范围/,
  );

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [qk.agents.outputs(A1), loadingQuery()],
  ]);
  assert.match(visibleText(loading.html), /产出/);
  assert.ok(
    /data-slot="table-skeleton"|animate-pulse/.test(loading.html),
    "首载应显示骨架",
  );

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [
      qk.agents.outputs(A1),
      errorQuery(httpError("boom", 500, { request_id: "req-out-1" })),
    ],
  ]);
  const failedText = visibleText(failed.html);
  assert.match(failedText, /请求 ID：req-out-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=outputs`, [
    [
      qk.agents.outputs(A1),
      staleQuery(OUTPUTS_FACT, httpError("boom", 500, { request_id: "req-out-2" })),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /12-20 复盘/);
});

test("产出详情：正文 + 下载/复制 / 正文为空 / gap 空态 / 加载 / 错误", () => {
  const renderDetailView = (result: QueryStubResult<unknown>) => {
    resetConfigTabsTest();
    return renderSsr(
      createElement(OutputDetailView, {
        agentId: A1,
        slug: "2026-12-20-diary",
        onBack: () => {},
      }),
      {
        router: false,
        queries: [[qk.agents.output(A1, "2026-12-20-diary"), result]],
      },
    );
  };

  const ok = renderDetailView(query({ fact: OUTPUT_DETAIL, gap: null }));
  assert.match(ok, /data-slot="agent-output-detail"/);
  const okText = visibleText(ok);
  assert.match(okText, /12-20 复盘/);
  assert.match(okText, /返回产出列表/);
  assert.match(okText, /下载 MD/);
  assert.match(okText, /复制全文/);
  assert.match(okText, /今日复盘/);
  assert.match(okText, /涨停梯队完整。/);
  assert.match(ok, /data-slot="markdown"/);

  const empty = renderDetailView(
    query({ fact: { ...OUTPUT_DETAIL, content_md: "" }, gap: null }),
  );
  assert.match(visibleText(empty), /正文为空/);
  assert.ok(findButton(empty, "返回产出列表"));

  const gap = renderDetailView(query({ fact: null, gap: "原始文件已清理" }));
  const gapText = visibleText(gap);
  assert.match(gapText, /原始文件已清理/);
  assert.ok(findButton(gap, "返回列表"));

  const missing = renderDetailView(query({ fact: null, gap: null }));
  assert.match(visibleText(missing), /产出不存在/);

  const loading = renderDetailView(loadingQuery());
  assert.ok(
    /data-slot="table-skeleton"|animate-pulse/.test(loading),
    "详情首载应显示骨架",
  );

  const failed = renderDetailView(
    errorQuery(httpError("boom", 500, { request_id: "req-out-detail" })),
  );
  assert.match(visibleText(failed), /请求 ID：req-out-detail/);
  assert.ok(findButton(failed, "重试"));

  const stale = renderDetailView(
    staleQuery(
      { fact: OUTPUT_DETAIL, gap: null },
      httpError("boom", 500, { request_id: "req-out-stale" }),
    ),
  );
  const staleText = visibleText(stale);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /非最新/);
});

// ---------------------------------------------------------------------------
// 承诺
// ---------------------------------------------------------------------------

test("承诺 tab：?tab=commitments 直达，承诺卡 + 到期实例表", () => {
  const { html, sink } = renderDetail(`/admin-v2/agents/${A1}?tab=commitments`, [
    [qk.agents.commitments(A1), query(COMMITMENTS_DATA)],
  ]);
  assert.equal(h1Count(html), 1);
  assert.equal(sink.mutations.length, 0, "承诺 tab 只读");
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("资产"));
  assert.ok(tabs.includes("承诺"));
  const text = visibleText(html);
  assert.match(text, /每日复盘涨停梯队/);
  assert.match(
    text,
    new RegExp(
      `每个交易日 · 下次 ${formatBeijingTime("2026-12-22T01:30:00Z", {
        date: true,
        fallback: "—",
      })}`,
    ),
  );
  assert.match(text, /已兑现/);
  assert.match(text, /原话：\s*每天收盘后复盘涨停梯队/);
  assert.match(text, /当时的答复：\s*好，每个交易日 09:30 复盘/);
  assert.match(text, /工具 market\.limit_up/);
  assert.match(text, /产物 diary/);
  assert.match(text, /自称：已写完复盘/);
  assert.match(text, /run 7 · 工具 call_1 · 产物 note:12/);
  assert.match(text, /周度代码整理/);
  assert.match(text, /一次 · 已被改期替代/);
  assert.match(text, /尚无执行时点/);
  assert.match(text, /原话（已撤回）：\s*周末整理一下自选池/);
  assert.match(text, /执行窗口已过/);
  assert.match(text, /还没到过执行时点/);
  assert.match(text, /每周三读盘/);
  assert.match(text, /每周周三 · 已取消/);
  assert.match(html, /data-slot="agent-commitments-tab"/);
});

test("承诺 tab：空态 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=commitments`, [
    [qk.agents.commitments(A1), query({ items: [], count: 0 })],
  ]);
  assert.match(visibleText(empty.html), /这个 agent 还没有跨轮承诺/);

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=commitments`, [
    [qk.agents.commitments(A1), loadingQuery()],
  ]);
  assert.ok(
    /data-slot="table-skeleton"|animate-pulse/.test(loading.html),
    "首载应显示骨架",
  );

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=commitments`, [
    [
      qk.agents.commitments(A1),
      errorQuery(httpError("boom", 500, { request_id: "req-com-1" })),
    ],
  ]);
  const failedText = visibleText(failed.html);
  assert.match(failedText, /请求 ID：req-com-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=commitments`, [
    [
      qk.agents.commitments(A1),
      staleQuery(COMMITMENTS_DATA, httpError("boom", 500, { request_id: "req-com-2" })),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-com-2/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /每日复盘涨停梯队/);
});

// ---------------------------------------------------------------------------
// 自主活动
// ---------------------------------------------------------------------------

test("自主活动 tab：?tab=autonomy 直达，禁用入口 + 时间线 + gaps", () => {
  const { html } = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), query(AUTONOMY_DATA)],
  ]);
  assert.equal(h1Count(html), 1);
  const tabs = activeTabText(html);
  assert.ok(tabs.includes("配置"));
  assert.ok(tabs.includes("自主活动"));
  const text = visibleText(html);
  assert.match(text, /禁用入口/);
  assert.match(text, /1 项已禁用/);
  assert.match(text, /联网访问/);
  assert.match(text, /策略写入/);
  assert.match(text, /已禁用/);
  assert.match(text, /允许改策略/);
  assert.match(text, /管住 记忆/);
  assert.match(text, /没有可禁用项：计划（无开关）/);
  assert.ok(html.includes('id="autonomy-switch-web_access"'));
  assert.ok(html.includes('id="autonomy-switch-strategy_write"'));
  assert.match(text, /时间线/);
  assert.match(text, /全部 2/);
  assert.match(text, /记忆 1/);
  assert.match(text, /写入交易复盘记忆/);
  assert.match(text, /memory_write/);
  assert.match(text, /定时唤醒/);
  assert.match(text, /wake · failed/);
  assert.match(text, /这条时间线覆盖不到/);
  assert.match(text, /站内信投递记录未纳入/);
  assert.match(html, /data-slot="agent-autonomy-tab"/);
  assert.ok(html.includes('aria-label="查看 写入交易复盘记忆"'));
});

test("自主活动 tab：空态 / 首载骨架 / 首载错误 / 非最新", () => {
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), query(AUTONOMY_EMPTY_DATA)],
  ]);
  assert.match(visibleText(empty.html), /这个 agent 还没有自主活动记录/);

  const loading = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), loadingQuery()],
  ]);
  assert.ok(
    /data-slot="table-skeleton"|animate-pulse/.test(loading.html),
    "首载应显示骨架",
  );

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), errorQuery(httpError("boom", 500, { request_id: "req-auto-1" }))],
  ]);
  const failedText = visibleText(failed.html);
  assert.match(failedText, /请求 ID：req-auto-1/);
  assert.ok(findButton(failed.html, "重试"));

  const stale = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [
      AUTONOMY_KEY(),
      staleQuery(AUTONOMY_DATA, httpError("boom", 500, { request_id: "req-auto-2" })),
    ],
  ]);
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-auto-2/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /写入交易复盘记忆/);
});

test("自主活动 tab mutation：启用/禁用 toast + 失效 autonomy 前缀，失败不弹 toast", async () => {
  const { sink } = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), query(AUTONOMY_DATA)],
  ]);
  assert.equal(sink.mutations.length, 1);
  await runMutationSuccess(
    sink,
    0,
    {
      agent_id: A1,
      key: "web_access",
      enabled: false,
      capabilities_override: null,
    },
    { key: "web_access", enabled: false },
  );
  assert.deepEqual(sink.toasts, [
    { level: "success", message: "已禁用「web_access」，相关入口会立即被拦住" },
  ]);
  assert.ok(hasInvalidation(sink, qk.agents.list()), "应失效列表");
  assert.ok(hasInvalidation(sink, qk.audit.all()), "应失效审计");
  assert.ok(hasInvalidation(sink, qk.agents.tabPrefix(A1, "autonomy")), "应失效 autonomy 前缀");

  const failed = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    [AUTONOMY_KEY(), query(AUTONOMY_DATA)],
  ]);
  runMutationError(failed.sink, 0, httpError("denied", 403), {
    key: "web_access",
    enabled: true,
  });
  assert.equal(failed.sink.toasts.length, 0, "失败不弹 toast（就地报错）");
});

test("配置类 tab：只读账号隐藏写入口、禁用控件并标明缺的权限", () => {
  const meQuery = [["admin", "me"], query(AGENT_READER_ME)] as const;

  const tools = renderDetail(`/admin-v2/agents/${A1}?tab=tools`, [
    meQuery,
    [qk.agents.tools(A1), query(TOOLS_OVERRODE_DATA)],
  ]);
  assert.equal(findButton(tools.html, "恢复跟随角色"), undefined);
  assert.match(visibleText(tools.html), /只读：缺少 agent:agent:write 权限。/);
  assert.ok(tools.html.includes('id="agent-trading-readonly"'));
  const tradingSwitch = tools.html.match(/<button\b[^>]*\bid="agent-trading"[^>]*>/);
  assert.ok(tradingSwitch);
  assert.equal(hasDisabledAttr(tradingSwitch![0]), true);

  const channels = renderDetail(`/admin-v2/agents/${A1}?tab=channels`, [
    meQuery,
    [qk.agents.channels(A1), query(CHANNELS_DATA)],
  ]);
  assert.equal(findButton(channels.html, "新增绑定"), undefined);
  assert.ok(!channels.html.includes('aria-label="解绑"'), "只读不渲染解绑列");
  assert.match(
    visibleText(channels.html),
    /只读：缺少 notification:notification:write 权限。/,
  );
  assert.ok(visibleText(channels.html).includes("去配置"), "未配置渠道仍可跳转查看");
  const notifySwitch = channels.html.match(
    /<button\b[^>]*aria-label="关闭通知"[^>]*>/,
  );
  assert.ok(notifySwitch);
  assert.equal(hasDisabledAttr(notifySwitch![0]), true);

  const autonomy = renderDetail(`/admin-v2/agents/${A1}?tab=autonomy`, [
    meQuery,
    [AUTONOMY_KEY(), query(AUTONOMY_DATA)],
  ]);
  assert.match(visibleText(autonomy.html), /只读：缺少 agent:agent:write 权限。/);
  for (const key of ["web_access", "strategy_write"]) {
    const match = autonomy.html.match(
      new RegExp(`<button\\b[^>]*\\bid="autonomy-switch-${key}"[^>]*>`),
    );
    assert.ok(match, `缺开关 ${key}`);
    assert.equal(hasDisabledAttr(match![0]), true, `${key} 只读时应禁用`);
  }
});
