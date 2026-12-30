/**
 * 管理后台 T2.6 Agent 列表 + 详情壳 + 第一组 tab（`/admin-v2/agents`、`/admin-v2/agents/:agentId`）。
 *
 * 覆盖验收（plan §1 T2.6 / §3 parity #7、#8）：
 * - 列表：存活 / 资产 / 今日盈亏、状态筛选、分页、搜索进 URL、只读隐藏操作列；
 * - 绑定角色与打法（PATCH `updateAdminAgent`，只提交变化字段）与停用 ConfirmDialog（终态）；
 * - 详情壳：6 组一级 Tab + 二级 Tab、`?tab=...` 直达（T2.6 的概览/风控/规则/凭据/审计 +
 *   T2.7 的 tools/autonomy/subscriptions/outputs/commitments/channels）、
 *   T2.8 已全部迁完（`runs/cost/context/memory` 归「凭据与账单」组，`?tab=` 直达，
 *   含 `prompts` → context 别名）、
 *   未知值回落概览、空白 / 非法 agentId 报「Agent 编号无效。」且不发请求；
 * - 概览、风控（权限边界 PATCH + toast / 就地失败）、规则（交易规则 + 纪律与习惯）、
 *   凭据（吊销）、审计 五 tab 的渲染与 mutation 语义；
 * - 六态：首屏骨架、刷新保留旧数据 + 非最新、首载错误含 request id 与重试、筛选空态。
 *
 * 静态 import helper 触发解析钩子；被测页面 / 组件用动态 import。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { Route, Routes } from "react-router";

import {
  query,
  renderSsr,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import type {
  AdminAgentApiKey,
  AdminAgentDetail,
  AdminAgentRow,
  AdminAuditRow,
} from "@/lib/admin-api";
import type {
  DisciplinesPayload,
  DisciplineItem,
} from "@/lib/disciplines";
import type { TradeRule, TradeRulesPayload } from "@/lib/trade-rule-format";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface AgentsSink {
  queries: Array<Record<string, any>>;
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  invalidations: unknown[];
  mutationPending: boolean;
}

function resetAgentsTest(mutationPending = false): AgentsSink {
  const sink: AgentsSink = {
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
// T2.7 配置类 tab 依赖（详情壳静态 import 六个 tab，缺一个都会让模块解析失败）。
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
const {
  adminErrorMessage,
} = await import("../../lib/admin-errors.ts");
const { formatAmount, formatSignedAmount } = await import(
  "../../lib/format.ts"
);
const { formatBeijingTime } = await import("../../lib/time.ts");
const { describeRule } = await import("../../lib/trade-rule-format.ts");
const {
  disciplineStanding,
  formatDisciplineSummary,
} = await import("../../lib/discipline-status.ts");
const { AgentsPage } = await import("../pages/agents/AgentsPage.tsx");
const { AgentDetailPage } = await import(
  "../pages/agents/AgentDetailPage.tsx"
);
const { AgentBindingDialog, AgentDisableDialog } = await import(
  "../pages/agents/agent-dialogs.tsx"
);
const { OverviewTab } = await import(
  "../pages/agents/tabs/Overview.tsx"
);
const { MandateTab } = await import("../pages/agents/tabs/Mandate.tsx");
const { RulesTab } = await import("../pages/agents/tabs/Rules.tsx");
const { ApiKeysTab } = await import("../pages/agents/tabs/ApiKeys.tsx");
const { AuditTab } = await import("../pages/agents/tabs/Audit.tsx");
const model = await import("../pages/agents/agent-model.ts");

// ---------------------------------------------------------------------------
// fixture 与 DOM 探针
// ---------------------------------------------------------------------------

const A1 = "11111111-1111-4111-8111-111111111111";
const A2 = "22222222-2222-4222-8222-222222222222";
const A3 = "33333333-3333-4333-8333-333333333333";

const PRINCIPAL_RW = {
  role: { name: "admin" },
  permissions: ["agent:agent:read", "agent:agent:write"],
};
const PRINCIPAL_RO = {
  role: { name: "auditor" },
  permissions: ["agent:agent:read"],
};

const SUPER_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["*"],
  session_id: "sess-1",
};

const ROLES_PAYLOAD = {
  fact: {
    items: [
      {
        id: 1,
        name: "游资",
        tags: ["短线"],
        brief: { persona: "专注首板与强势股" },
      },
    ],
    count: 1,
    as_of: null,
  },
  gap: null,
  evidence: null,
  as_of: null,
};

const PLAYBOOKS_PAYLOAD = {
  fact: {
    items: [
      {
        id: 11,
        key: "short",
        name: "短线打板",
        version: 1,
        description: null,
        source: "builtin",
        status: "active",
      },
    ],
    count: 1,
    as_of: null,
  },
  gap: null,
  evidence: null,
  as_of: null,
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

function baseRow(overrides: Partial<AdminAgentRow> = {}): AdminAgentRow {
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
    account: {
      account_id: "acc1",
      name: "主力账户",
      is_default: true,
      cash: 50000,
      market_value: 70000,
      equity: 120000,
      day_pnl: 1500,
      day_start_date: "2026-12-19",
      unpriced: 1,
    },
    contest: { contest_id: 1, name: "冬季赛", status: "active" },
    last_wake_at: "2026-12-20T03:04:05Z",
    pending_events: 2,
    dead_events: 1,
    created_at: null,
    ...overrides,
  };
}

const ROW_PAUSED = baseRow({
  id: A2,
  agent_id: A2,
  name: "Beta",
  role: "价值",
  playbook_id: null,
  status: "paused",
  liveness: "offline",
  owner_username: null,
  account: null,
  contest: null,
  last_wake_at: null,
  pending_events: 0,
  dead_events: 0,
});

const ROW_DISABLED = baseRow({
  id: A3,
  agent_id: A3,
  name: "Gamma",
  role: "",
  playbook_id: null,
  status: "disabled",
  liveness: "offline",
  account: null,
  contest: null,
});

function baseDetail(
  overrides: Partial<AdminAgentDetail> = {},
): AdminAgentDetail {
  return {
    ...baseRow(),
    permission_mode: {
      supported: true,
      provider: "claude",
      options: [
        { value: "full", label: "完全权限", description: "", risk: "" },
      ],
      default_mode: "full",
      status: "default",
      reason: "",
      value: "full",
      configured: false,
      source: "default",
      enforced_by: "bridge",
    },
    memory_namespace: "agent:a1",
    mandate: {
      max_position_pct: 0.2,
      max_gross_pct: 0.6,
      max_daily_loss_pct: 0.03,
      max_trades_per_day: 8,
      autoexec_enabled: true,
    },
    wake_policy: { on: ["event"], where: {}, priority: null, budget: {} },
    memory: {
      notes: 0,
      open_agenda: 0,
      open_plans: 0,
      thesis: "",
      last_review: null,
    },
    ...overrides,
  };
}

const RULES_PAYLOAD: TradeRulesPayload = {
  agent_id: A1,
  rules: [
    {
      id: 1,
      agent_id: A1,
      rule_type: "max_position_pct",
      label: "单票仓位上限",
      params: { max_pct: 20 },
      enabled: true,
      source: "owner",
      note: "控制回撤",
      created_at: null,
    },
    {
      id: 2,
      agent_id: A1,
      rule_type: "forbid_board_buy",
      label: "板块禁买",
      params: { boards: ["gem"] },
      enabled: false,
      source: "agent",
      note: "",
      created_at: null,
    },
  ],
  count: 2,
  enabled_count: 1,
  supported_types: [],
};

const DISCIPLINE_RULE: TradeRule = {
  id: 9,
  agent_id: A1,
  rule_type: "stop_loss",
  label: "止损线",
  params: { pct: 8 },
  enabled: false,
  source: "owner",
  note: "",
  created_at: null,
};

const DISCIPLINE_ITEM: DisciplineItem = {
  id: "d1",
  version: 2,
  kind: "active_constraint",
  kind_label: "有效约束",
  category: "constraint",
  category_label: "硬规则",
  title: "单票不过 20%",
  status: "active",
  source: "owner",
  source_ref: "对话 #12",
  scenes: ["buy"],
  scene_labels: ["买入"],
  scope: { account: "acc1" },
  reason: "避免重仓单票",
  counterexample: "",
  counterexamples: ["2024-01 追高亏损", "另一个反例"],
  evidence: ["a", "b"],
  evidence_refs: ["e1"],
  confidence: 0.9,
  confirmation_level: "owner_confirmed",
  confirmation_label: "用户确认",
  invalid_when: "策略改变",
  check: null,
  check_params: {},
  rule_id: "r9",
  supersedes: [],
  expires_on: "2026-12-31",
  confirmed_by: "alice",
  updated_at: null,
  effective: true,
  pending: false,
  suspended: false,
  expired: false,
  rule: DISCIPLINE_RULE,
  rule_missing: false,
  recent_checks: [
    {
      checked_at: "2026-12-20T02:00:00Z",
      scene: "buy",
      code: "c1",
      status: "hit",
      reason: null,
      gap: "缺一天数据",
      hit_dates: [],
      automatic: true,
      trigger: "automatic",
    },
  ],
  recent_preparations: [],
};

const DISCIPLINES_PAYLOAD: DisciplinesPayload = {
  agent_id: A1,
  items: [DISCIPLINE_ITEM],
  count: 1,
  active_count: 1,
  by_kind: {},
  by_category: {},
  category_labels: {},
  kind_labels: {},
  preparation_failures: [
    {
      prepared_at: "2026-12-20T03:00:00Z",
      scene: "buy",
      automatic: true,
      trigger: "auto",
      error_type: "timeout",
    },
  ],
};

const API_KEYS: AdminAgentApiKey[] = [
  {
    id: 7,
    name: "量化终端",
    status: "active",
    expires_at: null,
    last_used_at: "2026-12-20T03:00:00Z",
    created_at: "2026-12-01T00:00:00Z",
    revoked_at: null,
  },
  {
    id: 8,
    name: "旧脚本",
    status: "revoked",
    expires_at: null,
    last_used_at: null,
    created_at: null,
    revoked_at: "2026-12-10T00:00:00Z",
  },
];

const AUDIT_ROWS: AdminAuditRow[] = [
  {
    id: 1,
    actor_type: "admin",
    actor_id: "admin1",
    action: "agent.update_status",
    action_label: "修改 Agent 状态",
    subject_type: "agent",
    subject_id: A1,
    result: "success",
    trace_id: "0123456789abcdef999",
    detail: {},
    created_at: "2026-12-20T02:00:00Z",
    client_ip: null,
    user_agent: null,
  },
  {
    id: 2,
    actor_type: "admin",
    actor_id: "admin1",
    action: "agent.update_mandate",
    subject_type: "agent",
    subject_id: A1,
    result: "failed",
    trace_id: null,
    detail: {},
    created_at: null,
    client_ip: null,
    user_agent: null,
  },
];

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

function findButtons(html: string, text: string): string[] {
  return (stripComments(html).match(/<button\b[\s\S]*?<\/button>/g) ?? []).filter(
    (button) => visibleText(button) === text,
  );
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

function labelFor(html: string, id: string): string | null {
  const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = html.match(
    new RegExp(`<label[^>]*\\bfor="${escaped}"[^>]*>([\\s\\S]*?)</label>`),
  );
  if (!match) return null;
  return stripComments(match[1]).replace(/<[^>]+>/g, "").trim();
}

function inputById(html: string, id: string): string | null {
  const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = html.match(new RegExp(`<input\\b[^>]*\\bid="${escaped}"[^>]*>`));
  return match ? match[0] : null;
}

function attrOf(tag: string, name: string): string | null {
  const match = tag.match(new RegExp(`\\b${name}="([^"]*)"`));
  return match ? match[1] : null;
}

async function runMutationSuccess(
  sink: AgentsSink,
  index: number,
  data: unknown,
  variables: unknown,
): Promise<void> {
  const mutation = sink.mutations[index];
  assert.ok(mutation, `未捕获第 ${index} 个 mutation`);
  await mutation.onSuccess(data, variables);
}

function runMutationError(
  sink: AgentsSink,
  index: number,
  error: unknown,
  variables: unknown,
): void {
  const mutation = sink.mutations[index];
  assert.ok(mutation, `未捕获第 ${index} 个 mutation`);
  mutation.onError(error, variables);
}

// ---------------------------------------------------------------------------
// 纯模型
// ---------------------------------------------------------------------------

test("详情 16 个 tab 按 6 组归属，T2.6/T2.7/T2.8 全部已迁", () => {
  assert.deepEqual(
    model.AGENT_DETAIL_GROUPS.map((group) => [
      group.key,
      group.label,
      group.leaves.map((leaf) => leaf.value),
    ]),
    [
      ["overview", "概览", ["overview"]],
      [
        "config",
        "配置",
        ["mandate", "tools", "rules", "autonomy"],
      ],
      [
        "assets",
        "资产",
        ["subscriptions", "outputs", "commitments", "style"],
      ],
      ["messaging", "消息", ["channels"]],
      [
        "credentials",
        "凭据与账单",
        ["apikeys", "runs", "cost", "context", "memory"],
      ],
      ["audit", "审计", ["audit"]],
    ],
  );
  assert.deepEqual(
    model.AGENT_DETAIL_TABS.map((tab) => tab.value),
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
  assert.deepEqual(
    model.AGENT_DETAIL_TABS.filter((tab) => tab.migrated).map((tab) => tab.value),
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
  assert.deepEqual(
    model.AGENT_LIVENESS_FILTERS.map((item) => [item.value, item.label]),
    [
      ["", "全部"],
      ["online", "在线"],
      ["idle", "空闲"],
      ["offline", "离线"],
    ],
  );
});

test("resolveAgentDetailTab：16 个已迁 tab 直达、prompts→context、未知回落概览", () => {
  for (const tab of [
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
  ]) {
    const resolved = model.resolveAgentDetailTab(tab);
    assert.equal(resolved.tab, tab, tab);
    assert.equal(resolved.migrated, true, tab);
    assert.equal(resolved.fallback, false, tab);
    assert.equal(resolved.aliased, false, tab);
    assert.equal(
      resolved.group.leaves.some((leaf) => leaf.value === tab),
      true,
      tab,
    );
  }

  const asset: Array<[string, string]> = [
    ["runs", "credentials"],
    ["cost", "credentials"],
    ["context", "credentials"],
    ["memory", "credentials"],
  ];
  for (const [tab, groupKey] of asset) {
    const resolved = model.resolveAgentDetailTab(tab);
    assert.equal(resolved.tab, tab, tab);
    assert.equal(resolved.migrated, true, tab);
    assert.equal(resolved.fallback, false, tab);
    assert.equal(resolved.group.key, groupKey, tab);
  }

  const prompts = model.resolveAgentDetailTab("prompts");
  assert.equal(prompts.tab, "context");
  assert.equal(prompts.raw, "prompts");
  assert.equal(prompts.aliased, true);
  assert.equal(prompts.fallback, false);
  assert.equal(prompts.migrated, true);
  assert.equal(prompts.group.key, "credentials");

  const unknown = model.resolveAgentDetailTab("nope");
  assert.equal(unknown.tab, "overview");
  assert.equal(unknown.raw, "nope");
  assert.equal(unknown.fallback, true);
  assert.equal(unknown.migrated, true);
  assert.equal(unknown.group.key, "overview");

  for (const raw of [null, undefined, "", "   "]) {
    const fallback = model.resolveAgentDetailTab(raw);
    assert.equal(fallback.tab, "overview");
    assert.equal(fallback.raw, null);
    assert.equal(fallback.fallback, false);
    assert.equal(fallback.aliased, false);
  }

  const trimmed = model.resolveAgentDetailTab(" mandate ");
  assert.equal(trimmed.tab, "mandate");
  assert.equal(trimmed.raw, "mandate");
});

test("切组默认 leaf：概览→overview、配置→mandate、资产→subscriptions、凭据与账单→apikeys", () => {
  const byKey = new Map(
    model.AGENT_DETAIL_GROUPS.map((group) => [group.key, group]),
  );
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("overview")!), "overview");
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("config")!), "mandate");
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("assets")!), "subscriptions");
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("messaging")!), "channels");
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("credentials")!), "apikeys");
  assert.equal(model.agentGroupDefaultLeaf(byKey.get("audit")!), "audit");
});

test("状态机口径不变：disabled 终态、paused 可恢复/停用、active 可暂停/停用", () => {
  assert.deepEqual(model.agentStatusTransitions("active"), {
    canPause: true,
    canResume: false,
    canDisable: true,
  });
  assert.deepEqual(model.agentStatusTransitions("paused"), {
    canPause: false,
    canResume: true,
    canDisable: true,
  });
  assert.deepEqual(model.agentStatusTransitions("disabled"), {
    canPause: false,
    canResume: false,
    canDisable: false,
  });
  assert.deepEqual(model.agentStatusTransitions("weird"), {
    canPause: false,
    canResume: false,
    canDisable: false,
  });
});

test("列表空态区分「还没有 Agent」与搜索/筛选排空", () => {
  assert.equal(model.agentListEmptyMessage("", ""), "还没有 Agent");
  assert.equal(model.agentListEmptyMessage("  ", ""), "还没有 Agent");
  assert.equal(model.agentListEmptyMessage("", "online"), "没有在线的 Agent");
  assert.equal(
    model.agentListEmptyMessage("", "offline"),
    "没有离线的 Agent",
  );
  assert.equal(
    model.agentListEmptyMessage("alpha", ""),
    "没有匹配「alpha」的 Agent",
  );
  assert.equal(
    model.agentListEmptyMessage("alpha", "online"),
    "没有匹配「alpha」且在线的 Agent",
  );
  assert.equal(model.agentListEmptyMessage("alpha", "bogus"), "没有匹配「alpha」的 Agent");
});

test("绑定表单：只提交变化字段，清空打法传 null，无变化返回 null", () => {
  const row = baseRow({ role: "游资", playbook_id: 11 });
  assert.deepEqual(
    model.agentBindingFormFromRow({ role: "", playbook_id: null }),
    { role: "", playbookId: "" },
  );
  assert.deepEqual(model.agentBindingFormFromRow(row), {
    role: "游资",
    playbookId: "11",
  });

  assert.equal(
    model.agentBindingDirty(row, { role: "游资", playbookId: "11" }),
    false,
  );
  assert.equal(
    model.agentBindingDirty(row, { role: " 游资 ", playbookId: "11" }),
    false,
  );
  assert.equal(
    model.agentBindingDirty(row, { role: "游资", playbookId: "" }),
    true,
  );

  assert.equal(
    model.buildAgentBindingInput(row, { role: "游资", playbookId: "11" }),
    null,
  );
  assert.deepEqual(
    model.buildAgentBindingInput(row, { role: "新角色", playbookId: "11" }),
    { role: "新角色" },
  );
  assert.deepEqual(
    model.buildAgentBindingInput(row, { role: "游资", playbookId: "" }),
    { playbook_id: null },
  );
  assert.deepEqual(
    model.buildAgentBindingInput(row, { role: "新角色", playbookId: "12" }),
    { role: "新角色", playbook_id: 12 },
  );
  assert.equal(
    model.buildAgentBindingInput(
      baseRow({ role: "游资", playbook_id: null }),
      { role: "游资", playbookId: "" },
    ),
    null,
  );
  assert.equal(
    model.buildAgentBindingInput(row, { role: "游资", playbookId: "abc" }),
    null,
  );

  assert.equal(
    model.agentBindingSavedToast("Alpha"),
    "已更新 Alpha 的策略绑定",
  );
  assert.equal(model.agentBindingSavedToast(null), "已更新 Agent 的策略绑定");
});

test("角色 / 打法过滤不区分大小写、标签命中，persona 截断", () => {
  const roles = [
    { name: "游资", tags: ["短线", "打板"] },
    { name: "Value", tags: ["长线"] },
  ];
  assert.deepEqual(
    model.filterRoleOptions(roles, "短线").map((item) => item.name),
    ["游资"],
  );
  assert.deepEqual(
    model.filterRoleOptions(roles, "value").map((item) => item.name),
    ["Value"],
  );
  assert.equal(model.filterRoleOptions(roles, " ").length, 2);

  const playbooks = [
    { key: "short", name: "短线打板" },
    { key: "value", name: "价值投资" },
  ];
  assert.deepEqual(
    model.filterPlaybookOptions(playbooks, "SHORT").map((item) => item.key),
    ["short"],
  );
  assert.deepEqual(
    model.filterPlaybookOptions(playbooks, "价值").map((item) => item.key),
    ["value"],
  );

  const map = new Map<string, { brief?: { persona?: string | null } | null }>([
    ["游资", { brief: { persona: "专注首板" } }],
    ["空", { brief: { persona: "  " } }],
    ["长", { brief: { persona: "长".repeat(100) } }],
  ]);
  assert.equal(model.agentRolePersona("游资", map), "专注首板");
  assert.equal(model.agentRolePersona("空", map), null);
  assert.equal(model.agentRolePersona("缺", map), null);
  assert.equal(model.agentRolePersona("长", map), `${"长".repeat(80)}…`);
});

test("权限边界表单：比例↔百分比、校验、错误字段与展示读数", () => {
  assert.equal(model.ratioToPercentInput(0.2), "20");
  assert.equal(model.ratioToPercentInput(0.125), "12.5");
  assert.equal(model.ratioToPercentInput(0.035), "3.5");
  assert.equal(model.ratioToPercentInput(1), "100");

  const form = model.mandateFormFromDetail({
    max_position_pct: 0.2,
    max_gross_pct: 0.6,
    max_daily_loss_pct: 0.03,
    max_trades_per_day: 8,
  });
  assert.deepEqual(form, {
    positionPct: "20",
    grossPct: "60",
    dailyLossPct: "3",
    trades: "8",
  });
  assert.equal(model.mandateFormEquals(form, { ...form }), true);
  assert.equal(model.mandateFormEquals(form, { ...form, trades: "9" }), false);

  const ok = model.validateMandateForm(form);
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.ok ? ok.input : null, {
    max_position_pct: 0.2,
    max_gross_pct: 0.6,
    max_daily_loss_pct: 0.03,
    max_trades_per_day: 8,
  });

  const zeroTrades = model.validateMandateForm({ ...form, trades: "0" });
  assert.equal(zeroTrades.ok, true);
  assert.equal(
    zeroTrades.ok ? zeroTrades.input.max_trades_per_day : -1,
    0,
  );

  const bad = model.validateMandateForm({
    positionPct: "101",
    grossPct: "",
    dailyLossPct: "-1",
    trades: "1.5",
  });
  assert.equal(bad.ok, false);
  if (!bad.ok) {
    assert.ok(bad.errors.positionPct);
    assert.ok(bad.errors.grossPct);
    assert.ok(bad.errors.dailyLossPct);
    assert.ok(bad.errors.trades);
  }

  assert.deepEqual(
    model.agentMandateDisplay({
      max_position_pct: 0.2,
      max_gross_pct: 0.6,
      max_daily_loss_pct: 0.035,
      max_trades_per_day: 12,
    }),
    { position: "20%", gross: "60%", dailyLoss: "3.5%", trades: "12 笔" },
  );
});

test("权限档位 / 打法展示口径：default 注明 full，不支持不猜", () => {
  assert.equal(model.agentPermissionModeLabel(undefined), "—");
  assert.equal(model.agentPermissionModeLabel(null), "—");
  const base = {
    supported: true,
    provider: "claude",
    options: [{ value: "full", label: "完全权限", description: "", risk: "" }],
    reason: "",
    value: "full",
    configured: false,
    enforced_by: "bridge",
  };
  assert.equal(
    model.agentPermissionModeLabel({ ...base, source: "default" }),
    "完全权限（默认 full）",
  );
  assert.equal(
    model.agentPermissionModeLabel({ ...base, source: "agent" }),
    "完全权限",
  );
  assert.equal(
    model.agentPermissionModeLabel({ ...base, value: "weird", source: "agent" }),
    "weird",
  );
  assert.equal(
    model.agentPermissionModeLabel({ ...base, value: null, source: "agent" }),
    "未提供",
  );
  assert.equal(
    model.agentPermissionModeLabel({
      ...base,
      supported: false,
      status: "partial",
    }),
    "部分权限（逐请求 allow）",
  );
  assert.equal(
    model.agentPermissionModeLabel({
      ...base,
      supported: false,
      status: "unsupported",
    }),
    "不支持权限档位",
  );

  const names = new Map([[11, "短线打板"]]);
  assert.equal(model.agentPlaybookText(11, names), "短线打板");
  assert.equal(model.agentPlaybookText(null, names), "—");
  assert.equal(model.agentPlaybookText(99, names), "#99");
  assert.equal(model.agentListPlaybookText(null, names), "未绑定打法");
  assert.equal(model.agentListPlaybookText(11, names), "短线打板");
  assert.equal(model.agentListPlaybookText(99, names), "#99");
});

test("toast 与失败文案走 adminErrorMessage（不裸吐 error.message）", () => {
  assert.equal(
    model.agentStatusChangedToast("Alpha", "disabled"),
    "已停用 Alpha：它不再被唤醒，也不会再下单",
  );
  assert.equal(
    model.agentStatusChangedToast("Alpha", "active"),
    "已启用 Alpha：会按订阅重新被唤醒",
  );
  assert.equal(
    model.agentMandateSavedToast("Alpha"),
    "已保存 Alpha 的权限边界，下一次判断按新值生效",
  );
  assert.equal(
    model.agentApiKeyRevokedToast(7),
    "已吊销 API key #7，使用它的请求会立即失败",
  );

  const serverError = httpError("internal raw detail", 500);
  assert.equal(
    model.agentStatusFailureMessage(serverError),
    "操作失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    model.agentBindingFailureMessage(serverError),
    "保存失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    model.agentMandateFailureMessage(serverError),
    "保存失败：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    model.agentApiKeyRevokeFailureMessage(serverError),
    "吊销失败：服务暂时不可用，请稍后重试",
  );
  const forbidden = httpError("forbidden", 403);
  assert.match(
    model.agentStatusFailureMessage(forbidden),
    /操作失败：当前管理员没有这个操作的权限/,
  );
  assert.equal(
    model.agentStatusFailureMessage(httpError("用户名已存在", 400)),
    "操作失败：用户名已存在",
  );
  assert.equal(adminErrorMessage(serverError), "服务暂时不可用，请稍后重试");
});

// ---------------------------------------------------------------------------
// 列表页 SSR
// ---------------------------------------------------------------------------

function listKeyFor(entry: string) {
  const params = new URLSearchParams(entry.split("?")[1] ?? "");
  const rawPage = Number(params.get("page"));
  const page = Number.isInteger(rawPage) && rawPage > 0 ? rawPage : 1;
  return qk.agents.list({
    keyword: params.get("q") ?? "",
    status: params.get("status") ?? "",
    page,
    pageSize: model.AGENT_LIST_PAGE_SIZE,
  });
}

function renderAgentsPage(
  options: {
    entry?: string;
    list?: QueryStubResult<unknown>;
    me?: QueryStubResult<unknown>;
    roles?: QueryStubResult<unknown>;
    playbooks?: QueryStubResult<unknown>;
  } = {},
): { html: string; sink: AgentsSink } {
  const entry = options.entry ?? "/admin-v2/agents";
  const sink = resetAgentsTest();
  const listResult =
    options.list ??
    query({ items: [baseRow(), ROW_PAUSED, ROW_DISABLED], count: 3 });
  const html = renderSsr(createElement(AgentsPage), {
    initialEntries: [entry],
    queries: [
      [["admin", "me"], options.me ?? query(PRINCIPAL_RW)],
      [listKeyFor(entry), listResult],
      [qk.strategy.roles(), options.roles ?? query(ROLES_PAYLOAD)],
      [qk.strategy.playbooks(), options.playbooks ?? query(PLAYBOOKS_PAYLOAD)],
    ],
  });
  return { html, sink };
}

test("列表：存活/状态/资产/盈亏/待处理/在赛 + 详情链接 + 操作按钮按状态收敛", () => {
  const { html, sink } = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: query({ items: [baseRow(), ROW_PAUSED, ROW_DISABLED], count: 3 }),
  });
  assert.equal(h1Count(html), 1);
  const text = visibleText(html);
  assert.match(text, /Agent 管理/);
  assert.match(text, /Alpha/);
  assert.match(text, /Beta/);
  assert.match(text, /Gamma/);
  assert.match(text, /游资/);
  assert.match(text, /短线打板/);
  assert.match(text, /未绑定打法/);
  assert.match(text, /在线/);
  assert.match(text, /离线/);
  assert.match(text, /暂停/);
  assert.match(text, /停用/);
  assert.match(text, /L2 · 已退役/);
  assert.match(text, new RegExp(formatAmount(120000).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, new RegExp(formatSignedAmount(1500).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, /1 只缺价/);
  assert.match(text, /1 死信/);
  assert.match(text, /冬季赛/);
  assert.match(text, /alice/);
  assert.match(text, /平台/);
  assert.match(html, new RegExp(`href="/admin-v2/agents/${A1}"`));
  assert.match(html, new RegExp(`href="/admin-v2/agents/${A2}"`));

  // 操作列：绑定按钮（图标按钮 aria-label）+ 状态动作。
  assert.match(html, /aria-label="绑定角色与打法"/);
  assert.equal(findButtons(html, "暂停").length, 2); // 桌面 + 移动卡片
  assert.equal(findButtons(html, "恢复").length, 2);
  assert.equal(findButtons(html, "停用").length, 4);
  assert.ok(findButton(html, "终态") === undefined);
  assert.match(visibleText(html), /终态/); // disabled 行的终态说明

  // 查询不上轮询；刷新保留旧数据；me 权限查询参与。
  const listOptions = sink.queries.find(
    (options) =>
      JSON.stringify(options.queryKey) === JSON.stringify(listKeyFor("/admin-v2/agents")),
  );
  assert.ok(listOptions);
  assert.equal(listOptions.refetchOnWindowFocus, true);
  assert.equal(listOptions.refetchInterval, undefined);
  assert.equal(listOptions.retry, false);
});

test("列表：只读管理员看不到操作列与绑定/停用入口", () => {
  const { html } = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: query({ items: [baseRow(), ROW_PAUSED], count: 2 }),
    me: query(PRINCIPAL_RO),
  });
  assert.doesNotMatch(html, /aria-label="绑定角色与打法"/);
  assert.equal(findButton(html, "停用"), undefined);
  assert.equal(findButton(html, "暂停"), undefined);
  assert.equal(findButton(html, "恢复"), undefined);
  assert.doesNotMatch(visibleText(html), /操作/);
  assert.match(visibleText(html), /Alpha/);
});

test("列表：q / status / page 进 URL 并进查询键；筛选排空带清除入口", () => {
  const entry = "/admin-v2/agents?q=alpha&status=online&page=2";
  const { html, sink } = renderAgentsPage({
    entry,
    list: query({ items: [], count: 45 }),
  });
  const wanted = listKeyFor(entry);
  assert.ok(
    sink.queries.some(
      (options) => JSON.stringify(options.queryKey) === JSON.stringify(wanted),
    ),
  );
  const searchInput = html.match(/<input\b[^>]*value="alpha"[^>]*>/);
  assert.ok(searchInput, "搜索框应回显 URL 中的 q");
  assert.match(visibleText(html), /没有匹配「alpha」且在线的 Agent/);
  assert.ok(findButton(html, "清除筛选"));
  assert.ok(findButton(html, "重置"));
});

test("列表：无筛选的空态不显示清除筛选", () => {
  const { html } = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: query({ items: [], count: 0 }),
  });
  assert.match(visibleText(html), /还没有 Agent/);
  assert.equal(findButton(html, "清除筛选"), undefined);
});

test("列表：首载骨架、刷新保留旧数据 + 非最新、首载错误带 request id 与重试", () => {
  const loading = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: loadingQuery(),
  });
  assert.match(loading.html, /data-slot="table-skeleton"/);
  assert.match(visibleText(loading.html), /加载中/);

  const staleError = httpError("boom", 500, { request_id: "req-list-1" });
  const stale = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: query(
      { items: [baseRow()], count: 1 },
      { error: staleError, isError: true, isFetching: false },
    ),
  });
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-list-1/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /Alpha/);

  const failed = renderAgentsPage({
    entry: "/admin-v2/agents",
    list: errorQuery(httpError("boom", 500, { request_id: "req-list-2" })),
  });
  const failedText = visibleText(failed.html);
  assert.match(failedText, /服务暂时不可用，请稍后重试/);
  assert.match(failedText, /请求 ID：req-list-2/);
  assert.ok(findButton(failed.html, "重试"));
});

// ---------------------------------------------------------------------------
// 绑定 / 停用对话框
// ---------------------------------------------------------------------------

test("绑定角色与打法：角色/打法选项可回显，提交成功 toast + 失效详情", async () => {
  const sink = resetAgentsTest();
  const html = renderSsr(
    createElement(AgentBindingDialog, {
      open: true,
      agent: baseRow(),
      onOpenChange: () => {},
    }),
    {
      queries: [
        [qk.strategy.roles(), query(ROLES_PAYLOAD)],
        [qk.strategy.playbooks(), query(PLAYBOOKS_PAYLOAD)],
      ],
    },
  );
  const text = visibleText(html);
  assert.match(text, /绑定 · Alpha/);
  assert.match(text, /游资/);
  assert.match(text, /short — 短线打板/);
  assert.equal((text.match(/short — 短线打板/g) ?? []).length >= 2, true);
  assert.match(text, /专注首板与强势股/);
  assert.ok(findButton(html, "不绑定角色"));
  assert.ok(findButton(html, "不绑定"));
  const roleButton = findButton(html, "游资");
  assert.ok(roleButton);
  assert.match(openTag(roleButton), /aria-pressed="true"/);

  assert.equal(sink.mutations.length, 1);
  await runMutationSuccess(
    sink,
    0,
    { agent_id: A1, role: "新角色", playbook_id: 11 },
    { agentId: A1, input: { role: "新角色" } },
  );
  assert.deepEqual(
    sink.toasts.map((item) => [item.level, item.message]),
    [["success", "已更新 Alpha 的策略绑定"]],
  );
  assert.ok(
    sink.invalidations.some(
      (key) => JSON.stringify(key) === JSON.stringify(qk.agents.detail(A1)),
    ),
  );
  assert.ok(
    sink.invalidations.some(
      (key) => JSON.stringify(key) === JSON.stringify(qk.agents.list()),
    ),
  );
});

test("停用确认框：终态后果写清、提交中禁用两键、错误就地保留", () => {
  const open = renderSsr(
    createElement(AgentDisableDialog, {
      open: true,
      agent: baseRow(),
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const text = visibleText(open);
  assert.match(text, /停用 · Alpha/);
  assert.match(text, /停用后不再唤醒，且不能改回。账户、持仓与记忆保留。/);
  const confirm = findButton(open, "停用");
  assert.ok(confirm);
  assert.equal(hasDisabledAttr(openTag(confirm)), false);
  assert.match(openTag(confirm), /bg-destructive|variant/);

  const pending = renderSsr(
    createElement(AgentDisableDialog, {
      open: true,
      agent: baseRow(),
      isPending: true,
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const pendingConfirm = findButton(pending, "停用中…");
  assert.ok(pendingConfirm);
  assert.equal(hasDisabledAttr(openTag(pendingConfirm)), true);
  const cancel = findButton(pending, "取消");
  assert.ok(cancel);
  assert.equal(hasDisabledAttr(openTag(cancel)), true);

  const failed = renderSsr(
    createElement(AgentDisableDialog, {
      open: true,
      agent: baseRow(),
      error: "停用失败：服务暂时不可用，请稍后重试",
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  assert.match(visibleText(failed), /停用失败：服务暂时不可用，请稍后重试/);
  assert.match(failed, /role="alert"/);

  const closed = renderSsr(
    createElement(AgentDisableDialog, {
      open: false,
      agent: baseRow(),
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

// ---------------------------------------------------------------------------
// 详情页 SSR
// ---------------------------------------------------------------------------

function renderDetail(
  entry: string,
  queries: ReadonlyArray<readonly [unknown, unknown]>,
  mutationPending = false,
  me: { role: { name: string }; permissions: readonly string[] } = SUPER_ME,
): { html: string; sink: AgentsSink } {
  const sink = resetAgentsTest(mutationPending);
  const hasMe = queries.some(
    ([key]) => JSON.stringify(key) === JSON.stringify(["admin", "me"]),
  );
  const capKey = JSON.stringify(["admin", "agent", A1, "capability-upgrades"]);
  const hasCap = queries.some(([key]) => JSON.stringify(key) === capKey);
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
        ...(hasMe ? [] : [[["admin", "me"], query(me)]]),
        ...(hasCap
          ? []
          : [[["admin", "agent", A1, "capability-upgrades"], query({ agent_id: A1, items: [], count: 0 })]]),
        ...queries,
      ] as Array<readonly [unknown, unknown]>,
    },
  );
  return { html, sink };
}

function detailQueries(
  overrides: Partial<AdminAgentDetail> = {},
): Array<readonly [unknown, unknown]> {
  return [
    [qk.agents.detail(A1), query(baseDetail(overrides))],
    [["admin", "agent", A1, "capability-upgrades"], query({ agent_id: A1, items: [], count: 0 })],
    [qk.strategy.roles(), query(ROLES_PAYLOAD)],
    [qk.strategy.playbooks(), query(PLAYBOOKS_PAYLOAD)],
  ];
}

function activeTabText(html: string): string[] {
  return (stripComments(html).match(/<button\b[^>]*\brole="tab"[^>]*>[\s\S]*?<\/button>/g) ?? [])
    .filter((button) => /data-state="active"|aria-selected="true"/.test(openTag(button)))
    .map((button) => visibleText(button));
}

test("详情壳：6 组一级 Tab + 概览概览内容 + 唯一 h1", () => {
  const { html } = renderDetail(
    `/admin-v2/agents/${A1}?tab=overview`,
    detailQueries(),
  );
  assert.equal(h1Count(html), 1);
  const text = visibleText(html);
  for (const label of ["概览", "配置", "资产", "消息", "凭据与账单", "审计"]) {
    assert.match(text, new RegExp(label), `一级 Tab 缺 ${label}`);
  }
  assert.ok(activeTabText(html).includes("概览"));
  assert.match(text, /基本/);
  assert.match(text, /Agent ID/);
  assert.match(text, new RegExp(A1));
  assert.match(text, /alice/);
  assert.match(text, /游资/);
  assert.match(text, /短线打板/);
  assert.match(text, /claude/);
  assert.match(text, /完全权限（默认 full）/);
  assert.match(text, /L2（已退役）/);
  assert.match(text, /活跃/);
  assert.match(text, /冬季赛/);
  assert.match(text, /主力账户/);
  assert.match(text, new RegExp(formatAmount(120000).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, new RegExp(formatSignedAmount(1500).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, /1 只/);
  assert.match(text, /单票上限/);
  assert.match(text, /20%/);
  assert.match(text, /60%/);
  assert.match(text, /3%/);
  assert.match(text, /8 笔/);
  assert.match(text, /自动执行/);
  assert.match(text, /开启/);
  // 组内只有概览一个 leaf，不显示二级 Tab。
  assert.deepEqual(activeTabText(html), ["概览"]);
});

test("详情壳：?tab=mandate 直达，配置组二级 Tab 与首屏表单回显", () => {
  const { html } = renderDetail(
    `/admin-v2/agents/${A1}?tab=mandate`,
    detailQueries(),
  );
  const active = activeTabText(html);
  assert.ok(active.includes("配置"), `活动一级组应为配置，实际 ${active}`);
  assert.ok(active.includes("风控"), `活动二级 leaf 应为风控，实际 ${active}`);
  const text = visibleText(html);
  assert.match(text, /权限边界/);
  for (const label of ["风控", "工具", "规则", "自主活动"]) {
    assert.match(text, new RegExp(label));
  }
  assert.match(labelFor(html, "agent-mandate-position") ?? "", /单票上限（%）/);
  assert.match(labelFor(html, "agent-mandate-gross") ?? "", /总仓位上限（%）/);
  assert.match(labelFor(html, "agent-mandate-daily-loss") ?? "", /日亏损上限（%）/);
  assert.match(labelFor(html, "agent-mandate-trades") ?? "", /每日最多交易（笔）/);
  assert.equal(attrOf(inputById(html, "agent-mandate-position") ?? "", "value"), "20");
  assert.equal(attrOf(inputById(html, "agent-mandate-gross") ?? "", "value"), "60");
  assert.equal(attrOf(inputById(html, "agent-mandate-daily-loss") ?? "", "value"), "3");
  assert.equal(attrOf(inputById(html, "agent-mandate-trades") ?? "", "value"), "8");
  const save = findButton(html, "保存");
  assert.ok(save);
  assert.equal(hasDisabledAttr(openTag(save)), true, "未改动时保存按钮应禁用");
});

test("详情壳：runs / cost / context / memory 已迁入凭据与账单，可 ?tab= 直达", () => {
  const cases: Record<string, [unknown, QueryStubResult<unknown>][]> = {
    runs: [[qk.agents.runs(A1, { page: 1, pageSize: 20 }), loadingQuery()]],
    cost: [[qk.agents.cost(A1), loadingQuery()]],
    context: [[["admin", "me"], loadingQuery()]],
    memory: [
      [qk.agents.memoryDigests(A1), loadingQuery()],
      [qk.agents.memory(A1), loadingQuery()],
      [["memory-graph", A1, null], loadingQuery()],
    ],
  };
  for (const [tab, queries] of Object.entries(cases)) {
    const { html } = renderDetail(
      `/admin-v2/agents/${A1}?tab=${tab}`,
      [...detailQueries(), ...queries],
    );
    const text = visibleText(html);
    assert.doesNotMatch(text, /该分区尚未迁移/, tab);
    assert.match(text, /Agent 详情|Alpha/, tab);
    assert.doesNotMatch(text, /单票上限/, tab);
    assert.doesNotMatch(text, /基本/, tab);
    const active = activeTabText(html);
    assert.ok(active.includes("凭据与账单"), `${tab} 应在凭据与账单组，实际 ${active}`);
  }
  // 一级组归属仍正确（channels 已迁入消息组，直达渲染绑定区）。
  const channels = renderDetail(
    `/admin-v2/agents/${A1}?tab=channels`,
    [
      ...detailQueries(),
      [
        qk.agents.channels(A1),
        query({
          agent_id: A1,
          bindings: [],
          identities: [],
          providers: [],
          reply_modes: ["mirror", "mention_only", "off"],
          target_types: ["user", "group"],
          as_of: "2026-01-01T00:00:00Z",
        }),
      ],
    ],
  );
  assert.ok(activeTabText(channels.html).includes("消息"));
  assert.match(visibleText(channels.html), /还没绑渠道/);
  assert.doesNotMatch(visibleText(channels.html), /该分区尚未迁移/);
  assert.equal(h1Count(channels.html), 1);
});

test("详情壳：?tab=prompts 别名映射到上下文（归入凭据与账单，已迁）", () => {
  const { html } = renderDetail(
    `/admin-v2/agents/${A1}?tab=prompts`,
    [
      ...detailQueries(),
      [["admin", "me"], loadingQuery()],
    ],
  );
  const active = activeTabText(html);
  assert.ok(active.includes("凭据与账单"), `实际 ${active}`);
  assert.ok(active.includes("上下文"), `实际 ${active}`);
  assert.doesNotMatch(visibleText(html), /该分区尚未迁移/);
});

test("详情壳：未知 tab 回落概览，不显示未迁提示", () => {
  const { html } = renderDetail(
    `/admin-v2/agents/${A1}?tab=wat`,
    detailQueries(),
  );
  const text = visibleText(html);
  assert.match(text, /基本/);
  assert.match(text, /权限边界/);
  assert.doesNotMatch(text, /该分区尚未迁移/);
  assert.ok(activeTabText(html).includes("概览"));
});

test("详情壳：非法 agentId 报「Agent 编号无效。」且不发请求", () => {
  const { html, sink } = renderDetail(
    "/admin-v2/agents/not-a-uuid?tab=mandate",
    [],
  );
  assert.equal(h1Count(html), 1);
  const text = visibleText(html);
  assert.match(text, /Agent 编号无效。/);
  assert.match(text, /返回 Agent 管理/);
  assert.equal(sink.queries.length, 0);
  assert.match(html, new RegExp(`href="/admin-v2/agents"`));
});

test("详情壳：首载骨架、首载错误带 request_id 与重试、刷新失败保留旧数据", () => {
  const loading = renderDetail(
    `/admin-v2/agents/${A1}?tab=overview`,
    [[qk.agents.detail(A1), loadingQuery()]],
  );
  assert.match(loading.html, /data-slot="table-skeleton"/);
  assert.equal(h1Count(loading.html), 1);
  assert.match(visibleText(loading.html), /Agent 详情/);

  const failed = renderDetail(
    `/admin-v2/agents/${A1}?tab=overview`,
    [
      [
        qk.agents.detail(A1),
        errorQuery(httpError("boom", 500, { request_id: "req-detail-1" })),
      ],
    ],
  );
  const failedText = visibleText(failed.html);
  assert.match(failedText, /服务暂时不可用，请稍后重试/);
  assert.match(failedText, /请求 ID：req-detail-1/);
  assert.ok(findButton(failed.html, "重试"));
  assert.equal(h1Count(failed.html), 1);

  const stale = renderDetail(
    `/admin-v2/agents/${A1}?tab=overview`,
    [
      [
        qk.agents.detail(A1),
        query(baseDetail(), {
          error: httpError("boom", 500, { request_id: "req-detail-2" }),
          isError: true,
        }),
      ],
      [qk.strategy.roles(), query(ROLES_PAYLOAD)],
      [qk.strategy.playbooks(), query(PLAYBOOKS_PAYLOAD)],
    ],
  );
  const staleText = visibleText(stale.html);
  assert.match(staleText, /刷新失败，下面仍是上次的结果/);
  assert.match(staleText, /请求 ID：req-detail-2/);
  assert.match(staleText, /非最新/);
  assert.match(staleText, /单票上限/);

  const missing = renderDetail(
    `/admin-v2/agents/${A1}?tab=overview`,
    [
      [
        qk.agents.detail(A1),
        query(undefined, { status: "pending", isLoading: false, isPending: false, isSuccess: false }),
      ],
    ],
  );
  assert.match(visibleText(missing.html), /找不到这个 Agent/);
});

test("详情壳：?tab=rules 直达，交易规则 + 纪律与习惯两卡与空态", () => {
  const { html } = renderDetail(`/admin-v2/agents/${A1}?tab=rules`, [
    [qk.agents.detail(A1), query(baseDetail())],
    [qk.agents.tab(A1, "rules"), query(RULES_PAYLOAD)],
    [qk.agents.tab(A1, "disciplines"), query(DISCIPLINES_PAYLOAD)],
  ]);
  assert.ok(activeTabText(html).includes("规则"));
  const text = visibleText(html);
  assert.match(text, /交易规则/);
  assert.match(text, /1\/2 生效/);
  assert.match(text, new RegExp(describeRule(RULES_PAYLOAD.rules[0]).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, new RegExp(describeRule(RULES_PAYLOAD.rules[1]).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, /控制回撤/);
  assert.match(text, /生效/);
  assert.match(text, /已停用/);

  assert.match(text, /纪律与习惯/);
  assert.match(text, new RegExp(formatDisciplineSummary([DISCIPLINE_ITEM])));
  assert.match(text, /该?单票不过 20%/);
  assert.match(text, /有效约束/);
  assert.match(text, /用户设置 · 对话 #12 · 硬规则 · 用户确认 · 置信度 90% · v2/);
  assert.match(text, /避免重仓单票/);
  assert.match(text, /作用范围 买入 · account=acc1 · 到期 2026-12-31 · 失效：策略改变/);
  assert.match(text, /止损线/);
  assert.match(text, /（已停用）/);
  assert.match(text, /证据 2 条 · 运行引用 1/);
  assert.match(text, /反例 2 条/);
  assert.match(text, /2024-01 追高亏损/);
  const review = `自动 · ${formatBeijingTime("2026-12-20T02:00:00Z", { date: true })} · c1 · 命中（缺一天数据）`;
  assert.match(text, new RegExp(review.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(text, new RegExp(disciplineStanding(DISCIPLINE_ITEM).label));
  const failure = `最近自动准备失败：${formatBeijingTime("2026-12-20T03:00:00Z", { date: true })} · 买入 · timeout`;
  assert.match(text, new RegExp(failure.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));

  // 空态
  const empty = renderDetail(`/admin-v2/agents/${A1}?tab=rules`, [
    [qk.agents.detail(A1), query(baseDetail())],
    [
      qk.agents.tab(A1, "rules"),
      query({ ...RULES_PAYLOAD, rules: [], count: 0, enabled_count: 0 }),
    ],
    [
      qk.agents.tab(A1, "disciplines"),
      query({ ...DISCIPLINES_PAYLOAD, items: [], count: 0, active_count: 0, preparation_failures: [] }),
    ],
  ]);
  const emptyText = visibleText(empty.html);
  assert.match(emptyText, /这个 agent 还没给自己立规则/);
  assert.match(emptyText, /这个 agent 还没有纪律或习惯记录/);
});

test("详情壳：?tab=apikeys 直达，列表掩码/状态/禁用吊销 + 吊销成功 toast 与失效", async () => {
  const { html, sink } = renderDetail(`/admin-v2/agents/${A1}?tab=apikeys`, [
    [qk.agents.detail(A1), query(baseDetail())],
    [qk.agents.apiKeys(A1), query({ items: API_KEYS, count: 2 })],
  ]);
  assert.ok(activeTabText(html).includes("凭据"));
  const text = visibleText(html);
  assert.match(text, /API key/);
  assert.match(text, /量化终端/);
  assert.match(text, /旧脚本/);
  assert.match(text, /#7/);
  assert.match(text, /#8/);
  assert.match(text, /使用中/);
  assert.match(text, /已吊销/);
  assert.match(text, /从未/);
  assert.match(
    text,
    new RegExp(formatBeijingTime("2026-12-20T03:00:00Z", { date: true }).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")),
  );

  const revokeButtons = findButtons(html, "吊销");
  assert.equal(revokeButtons.length, 4); // 2 行 × 桌面/移动两套
  assert.equal(
    revokeButtons.filter((button) => hasDisabledAttr(openTag(button))).length,
    2,
  );

  assert.equal(sink.mutations.length, 1);
  await runMutationSuccess(
    sink,
    0,
    { key_id: 7, status: "revoked", changed: true },
    { keyId: 7 },
  );
  assert.deepEqual(
    sink.toasts.map((item) => [item.level, item.message]),
    [["success", "已吊销 API key #7，使用它的请求会立即失败"]],
  );
  assert.ok(
    sink.invalidations.some(
      (key) => JSON.stringify(key) === JSON.stringify(qk.agents.detail(A1)),
    ),
  );
  assert.ok(
    sink.invalidations.some(
      (key) => JSON.stringify(key) === JSON.stringify(qk.agents.list()),
    ),
  );
});

test("详情壳：只读账号看 mandate / apikeys 无写入口并标明缺的权限", () => {
  const mandate = renderDetail(
    `/admin-v2/agents/${A1}?tab=mandate`,
    detailQueries(),
    false,
    PRINCIPAL_RO,
  );
  const mandateText = visibleText(mandate.html);
  assert.match(mandateText, /只读：缺少 risk:mandate:write 权限。/);
  assert.equal(findButton(mandate.html, "保存"), undefined);
  for (const id of [
    "agent-mandate-position",
    "agent-mandate-gross",
    "agent-mandate-daily-loss",
    "agent-mandate-trades",
  ]) {
    const input = inputById(mandate.html, id);
    assert.ok(input, `缺输入框 ${id}`);
    assert.equal(hasDisabledAttr(input!), true, `${id} 只读时应禁用`);
  }

  const writable = renderDetail(`/admin-v2/agents/${A1}?tab=mandate`, detailQueries());
  assert.ok(findButton(writable.html, "保存"), "有权限时应有保存按钮");
  assert.equal(
    hasDisabledAttr(inputById(writable.html, "agent-mandate-position") ?? ""),
    false,
    "有权限时输入框可编辑",
  );

  const keys = renderDetail(
    `/admin-v2/agents/${A1}?tab=apikeys`,
    [
      [qk.agents.detail(A1), query(baseDetail())],
      [qk.agents.apiKeys(A1), query({ items: API_KEYS, count: 2 })],
    ],
    false,
    PRINCIPAL_RO,
  );
  assert.equal(findButtons(keys.html, "吊销").length, 0, "只读不渲染吊销按钮");
  assert.match(visibleText(keys.html), /只读：缺少 agent:credential:rotate 权限。/);
  assert.match(visibleText(keys.html), /量化终端/);
});

test("详情壳：?tab=audit 直达，动作标签/结果/trace 截断/分页", () => {
  const { html, sink } = renderDetail(`/admin-v2/agents/${A1}?tab=audit`, [
    [qk.agents.detail(A1), query(baseDetail())],
    [
      qk.agents.audit(A1, { page: 1, pageSize: 20 }),
      query({ items: AUDIT_ROWS, count: 25 }),
    ],
  ]);
  assert.ok(activeTabText(html).includes("审计"));
  const text = visibleText(html);
  assert.match(text, /审计记录/);
  assert.match(text, /25/);
  assert.match(text, /修改 Agent 状态/);
  assert.match(text, /agent\.update_mandate/);
  assert.match(text, /成功/);
  assert.match(text, /失败/);
  assert.match(text, /0123456789ab/);
  assert.doesNotMatch(text, /0123456789abcdef999/);
  assert.match(text, /第 1\/2 页/);
  assert.match(
    text,
    new RegExp(formatBeijingTime("2026-12-20T02:00:00Z", { date: true }).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")),
  );
  assert.ok(
    sink.queries.some(
      (options) =>
        JSON.stringify(options.queryKey) ===
        JSON.stringify(qk.agents.audit(A1, { page: 1, pageSize: 20 })),
    ),
  );
});

// ---------------------------------------------------------------------------
// 权限边界 mutation 语义（MandateTab 单独渲染）
// ---------------------------------------------------------------------------

test("权限边界 tab：保存中禁用并显示「保存中…」，成功 toast + 失效，失败不弹 toast", async () => {
  const detail = baseDetail();
  const pendingSink = resetAgentsTest(true);
  const pendingHtml = renderSsr(createElement(MandateTab, { detail }), {
    router: false,
  });
  assert.match(pendingHtml, /data-slot="agent-mandate-tab"/);
  const pendingButton = findButton(pendingHtml, "保存中…");
  assert.ok(pendingButton);
  assert.equal(hasDisabledAttr(openTag(pendingButton)), true);
  assert.equal(pendingSink.mutations.length, 1);
  assert.equal(pendingSink.toasts.length, 0);

  const sink = resetAgentsTest();
  renderSsr(createElement(MandateTab, { detail }), { router: false });
  assert.equal(sink.mutations.length, 1);
  const variables = {
    max_position_pct: 0.25,
    max_gross_pct: 0.6,
    max_daily_loss_pct: 0.03,
    max_trades_per_day: 8,
  };
  await runMutationSuccess(
    sink,
    0,
    {
      max_position_pct: 0.25,
      max_gross_pct: 0.6,
      max_daily_loss_pct: 0.03,
      max_trades_per_day: 8,
      autoexec_enabled: true,
    },
    variables,
  );
  assert.deepEqual(
    sink.toasts.map((item) => [item.level, item.message]),
    [["success", "已保存 Alpha 的权限边界，下一次判断按新值生效"]],
  );
  for (const expected of [
    qk.agents.detail(A1),
    qk.agents.list(),
    qk.audit.all(),
  ]) {
    assert.ok(
      sink.invalidations.some(
        (key) => JSON.stringify(key) === JSON.stringify(expected),
      ),
      `应失效 ${JSON.stringify(expected)}`,
    );
  }

  // 409 冲突：不弹 toast（就地保存错误由 onError 状态展示）。
  const noToastSink = resetAgentsTest();
  renderSsr(createElement(MandateTab, { detail }), { router: false });
  runMutationError(
    noToastSink,
    0,
    httpError("权限边界被其他管理员修改", 409),
    variables,
  );
  assert.equal(noToastSink.toasts.length, 0);
});

// ---------------------------------------------------------------------------
// 子组件直测（OverviewTab / RulesTab / ApiKeysTab / AuditTab）
// ---------------------------------------------------------------------------

test("OverviewTab：未绑定账户走空态；不显示权限档位时用 —", () => {
  const detail = baseDetail({
    account: null,
    permission_mode: undefined,
    mandate: {
      max_position_pct: 0.2,
      max_gross_pct: 0.6,
      max_daily_loss_pct: 0.03,
      max_trades_per_day: 8,
    },
  });
  const html = renderSsr(createElement(OverviewTab, { detail }), {
    queries: [
      [["admin", "agent", A1, "capability-upgrades"], query({ agent_id: A1, items: [], count: 0 })],
      [qk.strategy.roles(), query(ROLES_PAYLOAD)],
      [qk.strategy.playbooks(), query(PLAYBOOKS_PAYLOAD)],
    ],
  });
  const text = visibleText(html);
  assert.match(text, /未绑定账户/);
  assert.match(text, /权限档位/);
  assert.doesNotMatch(text, /自动执行/);
});

test("OverviewTab：展示 listener 上报的本机自建工具、记忆冲突与多 listener 提示", () => {
  const detail = baseDetail({
    memory_conflicts: ["MEMORY.md"],
    local_tools: [
      { name: "tools/pull.py", size: 12, updated_at: "2026-12-24T10:00:00+08:00" },
    ],
    local_state_reported_at: "2026-12-24T10:00:00+08:00",
    listener_conflict_at: "2026-12-24T10:00:00+08:00",
    listener_conflict_peers: ["pid-b"],
  });
  const html = renderSsr(createElement(OverviewTab, { detail }), {
    queries: [
      [["admin", "agent", A1, "capability-upgrades"], query({ agent_id: A1, items: [], count: 0 })],
      [qk.strategy.roles(), query(ROLES_PAYLOAD)],
      [qk.strategy.playbooks(), query(PLAYBOOKS_PAYLOAD)],
    ],
  });
  const text = visibleText(html);
  assert.match(text, /检测到多个 listener 同时认领/);
  assert.match(text, /pid-b/);
  assert.match(text, /1 个记忆冲突副本待合并/);
  assert.match(text, /MEMORY\.md/);
  assert.match(text, /本机工具 1 个/);
});

test("RulesTab：未迁页内仍不 import 旧 admin（卡片直渲染空态）", () => {
  const html = renderSsr(createElement(RulesTab, { agentId: A1 }), {
    router: false,
    queries: [
      [
        qk.agents.tab(A1, "rules"),
        query({ ...RULES_PAYLOAD, rules: [], count: 0, enabled_count: 0 }),
      ],
      [
        qk.agents.tab(A1, "disciplines"),
        query({ ...DISCIPLINES_PAYLOAD, items: [], count: 0, active_count: 0, preparation_failures: [] }),
      ],
    ],
  });
  const text = visibleText(html);
  assert.match(text, /交易规则/);
  assert.match(text, /这个 agent 还没给自己立规则/);
  assert.match(text, /这个 agent 还没有纪律或习惯记录/);
});

test("ApiKeysTab：吊销失败走就地错误不弹 toast", () => {
  const sink = resetAgentsTest();
  renderSsr(createElement(ApiKeysTab, { agentId: A1 }), {
    router: false,
    queries: [
      [qk.agents.apiKeys(A1), query({ items: API_KEYS, count: 2 })],
    ],
  });
  runMutationError(
    sink,
    0,
    httpError("boom", 500),
    { keyId: 7 },
  );
  assert.equal(sink.toasts.length, 0);
});

test("AuditTab：空态与独立渲染", () => {
  const html = renderSsr(createElement(AuditTab, { agentId: A1 }), {
    router: false,
    queries: [
      [
        qk.agents.audit(A1, { page: 1, pageSize: 20 }),
        query({ items: [], count: 0 }),
      ],
    ],
  });
  const text = visibleText(html);
  assert.match(text, /审计记录/);
  assert.match(text, /还没有审计记录/);
});
