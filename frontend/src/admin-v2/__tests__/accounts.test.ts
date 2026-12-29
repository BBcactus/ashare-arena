/**
 * 管理后台 T2.1 账户管理页（`/admin-v2/accounts`）测试。
 *
 * 覆盖验收（plan §1 T2.1 / §3 parity #2）：
 * - 纯逻辑：筛选/搜索/分页、动作禁用原因、新建/改名/规则校验与换算、选择器搜索、
 *   影响面文案、明细条件文案；
 * - SSR 展示：列表列与金额、四类筛选与关键词走 URL、分页进 URL、只读权限收敛、
 *   空态/错误（`adminErrorMessage` + request_id）/加载、比赛与归档账户菜单禁用原因可见；
 * - 新建/改名/绑定/解绑 FormDialog：可搜索选择、pending 禁用、失败保留弹窗并显示统一错误；
 * - 归档/恢复 ConfirmDialog `requireReason`、删除 ConfirmDialog `requireText`；
 * - 规则编辑 FormSheet（≥3 字段）回填、板块 `aria-pressed`、已归档提示、pending/error；
 * - 交易明细 DetailSheet 五 tab（持仓/委托/成交/条件单/流水）内容、空态、分 tab 统一错误；
 * - 旧 `admin-mutation-feedback` 对应账户写操作的成功 toast 语义在 v2 保留（捕获 mutation 回调）；
 * - 分享文件：`qk.accounts.principals()` 已登记、页面列表查询含 30s 轮询。
 *
 * 桩：`@tanstack/react-query` 捕获 useQuery/useMutation 选项与 invalidateQueries、
 * `sonner` 记 toast、`@/lib/admin-api` 记调用、dialog/sheet/popover/dropdown/tabs 静态渲染。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";

import {
  renderSsr,
  query,
  queryKeyId,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import { FAKE_QUERY_MODULE_SOURCE } from "./helpers/query-stub.ts";

import type {
  AdminAccount,
  AdminAgentOption,
  AdminLedgerEntry,
  AdminPrincipalOption,
  PlatformUser,
} from "@/lib/admin-api";
import type { AccountRules } from "@/lib/account-types";
import type { OrderItem, PositionItem, TradeItem, TriggerItem } from "@/lib/types";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

const QUERY_CAPTURE_SOURCE = FAKE_QUERY_MODULE_SOURCE.replace(
  "export const useQuery = (options) => lookup(options.queryKey);",
  `export const useQuery = (options) => {
  const sink = globalThis.__accountsTest;
  if (sink && options) sink.queries.push(options);
  return lookup(options.queryKey);
};`,
)
  .replace(
    "export const useMutation = () => mutationResult();",
    `export const useMutation = (options) => {
  const sink = globalThis.__accountsTest;
  if (sink && options) sink.mutations.push(options);
  const base = mutationResult();
  const state = (sink && sink.mutationState) || {};
  return Object.assign({}, base, state);
};`,
  )
  .replace(
    `  invalidateQueries() {
    return Promise.resolve();
  },`,
    `  invalidateQueries(filters) {
    const sink = globalThis.__accountsTest;
    if (sink) sink.invalidations.push(filters ? filters.queryKey : null);
    return Promise.resolve();
  },`,
  );

stubSsrModule("@tanstack/react-query", QUERY_CAPTURE_SOURCE);
stubSsrModule(
  "sonner",
  `
const sink = () => (globalThis.__accountsTest ||= { mutations: [], toasts: [], calls: [], queries: [], invalidations: [], api: {} });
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
const sink = () => (globalThis.__accountsTest ||= { mutations: [], toasts: [], calls: [], queries: [], invalidations: [], api: {} });
const call = (name, args) => {
  const s = sink();
  s.calls.push([name, ...args]);
  const result = s.api && Object.prototype.hasOwnProperty.call(s.api, name) ? s.api[name] : {};
  if (result instanceof Error) return Promise.reject(result);
  return Promise.resolve(result);
};
export const adminMeQueryOptions = { queryKey: ["admin", "me"], queryFn: () => Promise.reject(new Error("ssr")), retry: false, staleTime: 30000 };
export const fetchAdminMe = () => Promise.reject(new Error("ssr"));
export const listAdminAccounts = (...args) => call("listAdminAccounts", args);
export const listAdminPrincipals = (...args) => call("listAdminPrincipals", args);
export const listAdminAgents = (...args) => call("listAdminAgents", args);
export const listPlatformUsers = (...args) => call("listPlatformUsers", args);
export const createAdminAccount = (...args) => call("createAdminAccount", args);
export const renameAdminAccount = (...args) => call("renameAdminAccount", args);
export const updateAdminAccountRules = (...args) => call("updateAdminAccountRules", args);
export const archiveAdminAccount = (...args) => call("archiveAdminAccount", args);
export const unarchiveAdminAccount = (...args) => call("unarchiveAdminAccount", args);
export const bindAdminAccount = (...args) => call("bindAdminAccount", args);
export const unbindAdminAccount = (...args) => call("unbindAdminAccount", args);
export const deleteAdminAccount = (...args) => call("deleteAdminAccount", args);
export const listAdminAccountPositions = (...args) => call("listAdminAccountPositions", args);
export const listAdminAccountOrders = (...args) => call("listAdminAccountOrders", args);
export const listAdminAccountTrades = (...args) => call("listAdminAccountTrades", args);
export const listAdminAccountTriggers = (...args) => call("listAdminAccountTriggers", args);
export const listAdminAccountLedger = (...args) => call("listAdminAccountLedger", args);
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
  const { onOpenAutoFocus, onCloseAutoFocus, onEscapeKeyDown, onPointerDownOutside, onInteractOutside, ...dom } = rest;
  return h("div", { "data-stub": "dialog-content", ...dom }, children);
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
`,
);
stubSsrModule(
  "@/components/ui/sheet",
  `import React from ${reactUrl};
const h = React.createElement;
const strip = (props, names) => {
  const out = {};
  for (const key of Object.keys(props)) if (!names.includes(key)) out[key] = props[key];
  return out;
};
export function Sheet({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function SheetContent({ children, ...rest }) {
  const dom = strip(rest, ["side", "onOpenAutoFocus", "onCloseAutoFocus", "onEscapeKeyDown", "onPointerDownOutside", "onInteractOutside"]);
  return h("div", { "data-stub": "sheet-content", ...dom }, children);
}
export function SheetHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function SheetDescription({ children, asChild, ...rest }) {
  if (asChild && React.isValidElement(children)) {
    return React.cloneElement(children, rest);
  }
  return h("p", rest, children);
}
`,
);
stubSsrModule(
  "@/components/ui/popover",
  `import React from ${reactUrl};
const h = React.createElement;
export function Popover({ children }) {
  return h(React.Fragment, null, children);
}
export function PopoverTrigger({ asChild, children }) {
  if (asChild && React.isValidElement(children)) return children;
  return h("button", { type: "button" }, children);
}
export function PopoverContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, collisionPadding, ...dom } = rest;
  return h("div", dom, children);
}
`,
);
stubSsrModule(
  "@/components/ui/dropdown-menu",
  `import React from ${reactUrl};
const h = React.createElement;
export function DropdownMenu({ children }) {
  return h(React.Fragment, null, children);
}
export function DropdownMenuTrigger({ asChild, children }) {
  if (asChild && React.isValidElement(children)) return children;
  return h("button", { type: "button" }, children);
}
export function DropdownMenuContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, collisionPadding, ...dom } = rest;
  return h("div", { "data-slot": "dropdown-menu-content", ...dom }, children);
}
export function DropdownMenuItem({ children, disabled, onSelect, inset, ...rest }) {
  return h(
    "div",
    {
      role: "menuitem",
      "data-slot": "dropdown-menu-item",
      "aria-disabled": disabled ? "true" : undefined,
      "data-disabled": disabled ? "true" : undefined,
      ...rest,
    },
    children,
  );
}
export function DropdownMenuSeparator(props) {
  return h("hr", props);
}
export function DropdownMenuLabel({ children, ...rest }) {
  return h("div", rest, children);
}
`,
);
stubSsrModule(
  "@/components/ui/tabs",
  `import React from ${reactUrl};
const h = React.createElement;
const TabsCtx = React.createContext("");
export function Tabs({ value, defaultValue, onValueChange, children }) {
  return h(TabsCtx.Provider, { value: value ?? defaultValue ?? "" }, h("div", { "data-slot": "tabs" }, children));
}
export function TabsList({ children, ...rest }) {
  return h("div", rest, children);
}
export function TabsTrigger({ value, children, ...rest }) {
  const active = React.useContext(TabsCtx);
  const { disabled, ...dom } = rest;
  return h(
    "button",
    {
      type: "button",
      role: "tab",
      "aria-selected": value === active ? "true" : "false",
      "data-value": value,
      disabled,
      ...dom,
    },
    children,
  );
}
export function TabsContent({ value, forceMount, children, ...rest }) {
  const active = React.useContext(TabsCtx);
  if (!forceMount && active !== value) return null;
  return h("div", { role: "tabpanel", "data-value": value, ...rest }, children);
}
`,
);

const { qk } = await import("../api/query-keys.ts");
const { AccountsPage, ArchiveAccountDialog, DeleteAccountDialog } = await import(
  "../pages/accounts/AccountsPage.tsx"
);
const { CreateAccountDialog } = await import("../pages/accounts/CreateAccountDialog.tsx");
const { RenameAccountDialog } = await import("../pages/accounts/RenameAccountDialog.tsx");
const { BindAgentDialog, UnbindAgentDialog } = await import(
  "../pages/accounts/AgentBindingDialogs.tsx"
);
const { AccountRulesSheet } = await import("../pages/accounts/AccountRulesSheet.tsx");
const { AccountTradeSheet } = await import("../pages/accounts/AccountTradeSheet.tsx");
const model = await import("../pages/accounts/account-model.ts");

/* ---------------- 测试桩与夹具 ---------------- */

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface AccountsSink {
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  queries: Array<Record<string, any>>;
  invalidations: unknown[];
  api: Record<string, unknown>;
  mutationState: Record<string, unknown>;
}

function resetAccountsTest(
  options: { readonly mutationState?: Record<string, unknown>; readonly api?: Record<string, unknown> } = {},
): AccountsSink {
  const sink: AccountsSink = {
    mutations: [],
    toasts: [],
    calls: [],
    queries: [],
    invalidations: [],
    api: options.api ?? {},
    mutationState: options.mutationState ?? {},
  };
  (globalThis as any).__accountsTest = sink;
  return sink;
}

function httpError(message: string, status: number, extra: Record<string, unknown> = {}) {
  return Object.assign(new Error(message), { status, ...extra });
}

function stripComments(html: string): string {
  return html.replace(/<!-- -->/g, "");
}

function plainText(html: string): string {
  return stripComments(html)
    .replace(/<[^>]+>/g, "")
    .replace(/\s+/g, " ");
}

/** 真 disabled 属性（Button 的 class 里也含 `disabled:` 前缀，不能只看子串）。 */
function hasDisabledAttr(tagOrAttrs: string): boolean {
  return /\sdisabled(?:=""|(?=\s|$))/.test(tagOrAttrs);
}

function buttonAttrs(html: string, text: string): string {
  const match = stripComments(html).match(
    new RegExp(`<button([^>]*)>(?:(?!</button>)[\\s\\S])*?${text}</button>`),
  );
  assert.ok(match, `未找到文案为「${text}」的按钮`);
  return match[1];
}

function labelFor(html: string, id: string): string | null {
  const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = html.match(
    new RegExp(`<label[^>]*\\bfor="${escaped}"[^>]*>([\\s\\S]*?)</label>`),
  );
  return match ? stripComments(match[1]).replace(/<[^>]+>/g, "").trim() : null;
}

function inputAttrs(html: string, id: string): string {
  const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = html.match(new RegExp(`<input([^>]*\\bid="${escaped}"[^>]*)>`));
  assert.ok(match, `未找到 id=${id} 的输入框`);
  return match[1];
}

/** 菜单项禁用（Radix 菜单项是 div：`aria-disabled="true"` / `data-disabled="true"`）。 */
function isMenuItemDisabled(attrs: string): boolean {
  return hasDisabledAttr(attrs) || /aria-disabled="true"/.test(attrs);
}

/** 可选列表候选项：文案 + 是否禁用（按渲染顺序）。 */
function optionPickerItems(html: string): Array<{ text: string; disabled: boolean }> {
  const items: Array<{ text: string; disabled: boolean }> = [];
  const re = /<button([^>]*data-slot="option-picker-item"[^>]*)>([\s\S]*?)<\/button>/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(html)) !== null) {
    items.push({
      text: stripComments(match[2]).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim(),
      disabled: hasDisabledAttr(match[1]),
    });
  }
  return items;
}

/** 页面上所有含指定文案的菜单项的属性串（按渲染顺序）。 */
function menuItemAttrs(html: string, label: string): string[] {
  const attrs: string[] = [];
  const re =
    /<div([^>]*data-slot="dropdown-menu-item"[^>]*)>((?:(?!<\/div>)[\s\S])*?)<\/div>/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(html)) !== null) {
    // 只看菜单项主文案，不看行内禁用原因（原因里可能复述别的菜单名）
    const content = stripComments(match[2])
      .replace(/<span[^>]*data-slot="account-action-reason"[^>]*>[\s\S]*?<\/span>/g, "")
      .replace(/<[^>]+>/g, " ")
      .replace(/\s+/g, " ");
    if (content.includes(label)) {
      attrs.push(match[1]);
    }
  }
  return attrs;
}

const RULES: AccountRules = {
  mandate: {
    max_position_pct: 0.3,
    max_gross_pct: 0.8,
    max_daily_loss_pct: 0.05,
    max_trades_per_day: 20,
  },
  allowed_boards: ["main", "gem"],
  allowed_playbooks: ["trend", "breakout"],
  forbidden: ["chase"],
};

const PERSONAL: AdminAccount = {
  account_id: "acc-personal-001",
  name: "稳健一号",
  principal_id: "p-user-1",
  source: "user",
  currency: "CNY",
  initial_capital: 1000000,
  cash: 250000,
  available_cash: 240000,
  archived: false,
  archived_at: null,
  bound_agent_ids: [],
  contest_id: null,
  owner_agent_id: null,
  rules: RULES,
};

const CONTEST: AdminAccount = {
  account_id: "acc-contest-002",
  name: "比赛冲锋",
  principal_id: "p-agent-1",
  source: "contest",
  currency: "CNY",
  initial_capital: 500000,
  cash: 500000,
  available_cash: 500000,
  archived: false,
  archived_at: null,
  bound_agent_ids: ["agent-1"],
  contest_id: 12,
  owner_agent_id: "agent-1",
  rules: {
    ...RULES,
    allowed_boards: ["main", "gem", "star", "bse"],
  },
};

const ARCHIVED: AdminAccount = {
  account_id: "acc-archived-003",
  name: "旧账户",
  principal_id: "p-user-1",
  source: "user",
  currency: "CNY",
  initial_capital: 100000,
  cash: 0,
  available_cash: 0,
  archived: true,
  archived_at: "2026-12-01T10:00:00+08:00",
  bound_agent_ids: ["agent-2"],
  contest_id: null,
  owner_agent_id: null,
  rules: {
    ...RULES,
    allowed_boards: [],
    allowed_playbooks: [],
    forbidden: [],
  },
};

const ALL_ACCOUNTS = [PERSONAL, CONTEST, ARCHIVED];

const AGENTS: AdminAgentOption[] = [
  { agent_id: "agent-1", name: "猎手一号", status: "active", principal_id: "p-agent-1" },
  { agent_id: "agent-2", name: "守门员", status: "paused", principal_id: "p-agent-2" },
];

const PRINCIPALS: AdminPrincipalOption[] = [
  { principal_id: "p-user-1", kind: "user", display_name: "Alice" },
  { principal_id: "p-agent-1", kind: "agent", display_name: "猎手一号" },
];

const USERS: PlatformUser[] = [
  {
    id: "u-1",
    principal_id: "p-user-1",
    username: "alice",
    display_name: "Alice",
    status: "active",
    last_login_at: null,
    created_at: null,
    agent_count: 0,
    account_count: 2,
    trades: 0,
    positions: 0,
    ledger: 0,
    entries: 0,
    deletable: true,
  },
];

const SUPER_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["*"],
  session_id: "sess-1",
};

const READ_ONLY_ME = {
  admin: { id: 2, username: "auditor", role: "auditor" },
  role: { name: "auditor" },
  permissions: ["account:account:read"],
  session_id: "sess-2",
};

function pageQueries(
  options: {
    readonly accounts?: QueryStubResult<{ items: AdminAccount[]; count: number }>;
    readonly principals?: QueryStubResult<{ items: AdminPrincipalOption[] }>;
    readonly agents?: QueryStubResult<{ items: AdminAgentOption[] }>;
    readonly users?: QueryStubResult<{ items: PlatformUser[]; count: number }>;
    readonly me?: QueryStubResult<typeof SUPER_ME | typeof READ_ONLY_ME>;
  } = {},
): Array<readonly [unknown, unknown]> {
  return [
    [
      qk.accounts.list(),
      options.accounts ?? query({ items: ALL_ACCOUNTS, count: ALL_ACCOUNTS.length }),
    ],
    [qk.accounts.principals(), options.principals ?? query({ items: PRINCIPALS })],
    [qk.agents.list(), options.agents ?? query({ items: AGENTS })],
    [qk.users.list(), options.users ?? query({ items: USERS, count: USERS.length })],
    [["admin", "me"], options.me ?? query(SUPER_ME)],
  ];
}

function renderPage(
  options: {
    readonly initialEntries?: readonly string[];
    readonly accounts?: QueryStubResult<{ items: AdminAccount[]; count: number }>;
    readonly me?: QueryStubResult<typeof SUPER_ME | typeof READ_ONLY_ME>;
    readonly principals?: QueryStubResult<{ items: AdminPrincipalOption[] }>;
    readonly agents?: QueryStubResult<{ items: AdminAgentOption[] }>;
    readonly users?: QueryStubResult<{ items: PlatformUser[]; count: number }>;
  } = {},
): string {
  return renderSsr(createElement(AccountsPage), {
    initialEntries: options.initialEntries ?? ["/admin-v2/accounts"],
    queries: pageQueries(options),
  });
}

const NOOP = () => {};

/* ---------------- 纯逻辑：列表筛选 / 搜索 / 分页 ---------------- */

test("账户纯逻辑：归属人映射、板块文案与绑定 Agent 文案对齐旧页", () => {
  const owners = model.accountOwnerMap(USERS, AGENTS);
  assert.equal(model.ownerLabel("p-user-1", owners), "alice");
  assert.equal(model.ownerLabel("p-agent-1", owners), "猎手一号");
  assert.equal(model.ownerLabel("p-unknown-12345678", owners), "#p-unknow");
  assert.equal(model.boardsText([]), "禁止买入");
  assert.equal(model.boardsText(["main", "gem"]), "主板、创业板");
  assert.equal(model.boardsText(["main", "gem", "star", "bse"]), "全部");
  assert.equal(model.boundAgentText(PERSONAL, AGENTS), "未绑定 Agent");
  assert.equal(model.boundAgentText(CONTEST, AGENTS), "猎手一号");
  assert.equal(model.accountKind(PERSONAL), "个人");
  assert.equal(model.accountKind(CONTEST), "比赛");
  assert.equal(model.normalizeAccountFilter("contest"), "contest");
  assert.equal(model.normalizeAccountFilter("bogus"), "all");
});

test("账户纯逻辑：筛选（全部/个人/比赛/已归档）与关键词匹配字段", () => {
  const owners = model.accountOwnerMap(USERS, AGENTS);
  const names = (status: any, keyword = "") =>
    model
      .filterAccounts(ALL_ACCOUNTS, { keyword, status, owners })
      .map((item) => item.name);

  assert.deepEqual(names("all"), ["稳健一号", "比赛冲锋"]);
  assert.deepEqual(names("personal"), ["稳健一号"]);
  assert.deepEqual(names("contest"), ["比赛冲锋"]);
  assert.deepEqual(names("archived"), ["旧账户"]);

  // 关键词匹配账户名 / account_id / 归属人名 / 绑定 agent id（大小写不敏感）
  assert.deepEqual(names("all", "稳健"), ["稳健一号"]);
  assert.deepEqual(names("all", "ACC-CONTEST"), ["比赛冲锋"]);
  assert.deepEqual(names("all", "alice"), ["稳健一号"]);
  assert.deepEqual(names("all", "猎手"), ["比赛冲锋"]);
  assert.deepEqual(names("archived", "agent-2"), ["旧账户"]);
  // 归档账户不在默认列表里，要切到已归档才搜得到
  assert.deepEqual(names("all", "旧账户"), []);
  assert.deepEqual(names("all", "没有这个"), []);
});

test("账户纯逻辑：客户端分页越界钳到首/尾页", () => {
  const items = Array.from({ length: 21 }, (_, index) => `acc-${index + 1}`);
  const paged = model.paginateAccounts(items, 2);
  assert.equal(model.ACCOUNTS_PAGE_SIZE, 20);
  assert.deepEqual(paged.items, ["acc-21"]);
  assert.equal(paged.page, 2);
  assert.equal(paged.pageCount, 2);
  assert.equal(paged.total, 21);

  assert.equal(model.paginateAccounts(items, 99).page, 2);
  assert.equal(model.paginateAccounts(items, 0).page, 1);
  assert.equal(model.paginateAccounts([], 3).page, 1);
  assert.equal(model.paginateAccounts([], 3).total, 0);
});

/* ---------------- 纯逻辑：禁用原因 / 校验 / 规则换算 ---------------- */

test("账户纯逻辑：比赛账户锁规则/归档/删除，已归档账户锁绑定，未绑定锁解绑", () => {
  assert.deepEqual(model.canEditRules(PERSONAL), { allowed: true, reason: null });
  assert.deepEqual(model.canEditRules(CONTEST), {
    allowed: false,
    reason: "比赛账户的交易规则由赛制指定",
  });
  assert.equal(model.canArchiveOrRestore(CONTEST).allowed, false);
  assert.equal(model.canDeleteAccount(CONTEST).allowed, false);
  assert.equal(model.canEditRules(ARCHIVED).allowed, true);
  assert.equal(model.canArchiveOrRestore(ARCHIVED).allowed, true);
  assert.equal(model.canDeleteAccount(ARCHIVED).allowed, true);
  assert.equal(model.canBindAgent(PERSONAL).allowed, true);
  assert.equal(model.canBindAgent(CONTEST).allowed, true);
  assert.deepEqual(model.canBindAgent(ARCHIVED), {
    allowed: false,
    reason: "已归档账户不能绑定 Agent",
  });
  assert.equal(model.canUnbindAgent(PERSONAL).allowed, false);
  assert.equal(model.canUnbindAgent(PERSONAL).reason, "这个账户还没有绑定 Agent");
  assert.equal(model.canUnbindAgent(ARCHIVED).allowed, true);
});

test("账户纯逻辑：新建账户校验（归属人必选、账户名可空且 ≤32、本金 ≥1）", () => {
  assert.deepEqual(model.validateNewAccount({ principalId: null, name: "", capital: "1000000" }), {
    ok: false,
    field: "principal",
    error: "请选择归属人",
  });
  assert.equal(
    model.validateNewAccount({ principalId: "p1", name: "x".repeat(33), capital: "100" }).error,
    "账户名最多 32 个字符",
  );
  for (const bad of ["", "0", "-5", "abc"]) {
    const result = model.validateNewAccount({ principalId: "p1", name: "", capital: bad });
    assert.equal(result.ok, false, `本金 ${bad} 应被拒`);
    assert.equal(result.field, "capital");
    assert.equal(result.error, "初始本金要不少于 1 元");
  }
  const valid = model.validateNewAccount({
    principalId: "p1",
    name: "  新账户  ",
    capital: "500000",
  });
  assert.equal(valid.ok, true);
  assert.deepEqual(valid.value, {
    principal_id: "p1",
    name: "新账户",
    initial_capital: 500000,
  });
  const autoName = model.validateNewAccount({ principalId: "p1", name: "   ", capital: "1" });
  assert.equal(autoName.ok, true);
  assert.equal("name" in (autoName.value ?? {}), false);
  assert.equal(autoName.value?.initial_capital, 1);
});

test("账户纯逻辑：改名校验（trim 后非空、≤32）", () => {
  assert.deepEqual(model.validateRename("   "), { ok: false, error: "账户名不能为空" });
  assert.equal(model.validateRename("x".repeat(33)).ok, false);
  assert.deepEqual(model.validateRename("  稳健二号 "), { ok: true, value: "稳健二号" });
});

test("账户纯逻辑：可搜索选择器过滤归属人与 Agent（名称/id/kind/状态）", () => {
  assert.equal(model.filterPrincipals(PRINCIPALS, "").length, 2);
  assert.deepEqual(
    model.filterPrincipals(PRINCIPALS, "ali").map((item) => item.principal_id),
    ["p-user-1"],
  );
  assert.deepEqual(
    model.filterPrincipals(PRINCIPALS, "AGENT").map((item) => item.principal_id),
    ["p-agent-1"],
  );
  assert.deepEqual(
    model.filterPrincipals(PRINCIPALS, "p-user").map((item) => item.principal_id),
    ["p-user-1"],
  );
  assert.equal(model.principalOptionLabel({ principal_id: "p1", kind: "user", display_name: "" }), "#p1");

  const statusLabel = (agent: AdminAgentOption) => (agent.status === "active" ? "活跃" : "暂停");
  assert.equal(model.filterAgents(AGENTS, "", statusLabel).length, 2);
  assert.deepEqual(
    model.filterAgents(AGENTS, "守门", statusLabel).map((item) => item.agent_id),
    ["agent-2"],
  );
  assert.deepEqual(
    model.filterAgents(AGENTS, "暂停", statusLabel).map((item) => item.agent_id),
    ["agent-2"],
  );
  assert.deepEqual(
    model.filterAgents(AGENTS, "AGENT-1", statusLabel).map((item) => item.agent_id),
    ["agent-1"],
  );
});

test("账户纯逻辑：规则表单回填/换算/校验与打分割", () => {
  const form = model.rulesFormFromAccount(PERSONAL);
  assert.deepEqual(form, {
    maxPositionPct: "30",
    maxGrossPct: "80",
    maxDailyLossPct: "5",
    maxTradesPerDay: "20",
    allowedBoards: ["main", "gem"],
    allowedPlaybooks: "trend, breakout",
    forbidden: "chase",
  });
  assert.equal(model.rulesFormIsDirty(PERSONAL, form), false);
  assert.equal(model.rulesFormIsDirty(PERSONAL, { ...form, maxPositionPct: "31" }), true);
  assert.equal(model.boardsHint(form.allowedBoards), "只允许买入选中板块，卖出不受限。");
  assert.equal(model.boardsHint([]), "未选任何板块：禁止全部板块买入。");
  assert.deepEqual(model.splitRuleKeys("trend, 突破，打板  回调 "), [
    "trend",
    "突破",
    "打板",
    "回调",
  ]);

  const validation = model.validateRulesForm({
    ...form,
    maxPositionPct: "25.5",
    maxGrossPct: "60",
    maxDailyLossPct: "3.5",
    maxTradesPerDay: "30",
    allowedPlaybooks: "trend 突破",
    forbidden: "chase, 打板",
  });
  assert.equal(validation.ok, true);
  assert.deepEqual(validation.value, {
    max_position_pct: 0.255,
    max_gross_pct: 0.6,
    max_daily_loss_pct: 0.035,
    max_trades_per_day: 30,
    allowed_boards: ["main", "gem"],
    allowed_playbooks: ["trend", "突破"],
    forbidden: ["chase", "打板"],
  });

  for (const bad of ["0", "100.01", "-3", "", "abc"]) {
    const result = model.validateRulesForm({ ...form, maxPositionPct: bad });
    assert.equal(result.ok, false, `单票上限 ${bad} 应被拒`);
    assert.equal(result.field, "maxPositionPct");
    assert.equal(result.error, "百分比要在 0 到 100 之间");
  }
  assert.equal(
    model.validateRulesForm({ ...form, maxGrossPct: "0" }).field,
    "maxGrossPct",
  );
  assert.equal(
    model.validateRulesForm({ ...form, maxDailyLossPct: "101" }).field,
    "maxDailyLossPct",
  );
  for (const bad of ["-1", "1001", "1.5", ""]) {
    const result = model.validateRulesForm({ ...form, maxTradesPerDay: bad });
    assert.equal(result.ok, false, `每日笔数 ${bad} 应被拒`);
    assert.equal(result.field, "maxTradesPerDay");
    assert.equal(result.error, "每日笔数要在 0 到 1000 之间");
  }
  assert.equal(model.validateRulesForm({ ...form, maxTradesPerDay: "0" }).ok, true);
  assert.equal(model.validateRulesForm({ ...form, maxPositionPct: "100" }).ok, true);
});

test("账户纯逻辑：明细条件文案、五 tab 顺序与影响面/成功提示文案", () => {
  assert.deepEqual([...model.ACCOUNT_DETAIL_TABS], [
    "positions",
    "orders",
    "trades",
    "triggers",
    "ledger",
  ]);
  assert.deepEqual(
    model.ACCOUNT_DETAIL_TABS.map((key) => model.ACCOUNT_DETAIL_TAB_LABEL[key]),
    ["持仓", "委托", "成交", "条件单", "流水"],
  );
  assert.equal(model.triggerConditionText({ stop_price: "9.5", take_profit_price: null, trigger_price: null }), "≤ 9.50");
  assert.equal(model.triggerConditionText({ stop_price: null, take_profit_price: "12.3", trigger_price: null }), "≥ 12.30");
  assert.equal(model.triggerConditionText({ stop_price: null, take_profit_price: null, trigger_price: "10" }), "触及 10.00");
  assert.equal(model.triggerConditionText({ stop_price: null, take_profit_price: null, trigger_price: null }), "—");
  assert.equal(model.ledgerQtyText(0), "—");
  assert.equal(model.ledgerQtyText(-300), "-300");

  assert.equal(
    model.archiveImpact(PERSONAL),
    "归档「稳健一号」后不能再下单、绑定 Agent 或修改规则；现金、持仓与流水保留，可随时恢复。",
  );
  assert.equal(
    model.restoreImpact(PERSONAL),
    "恢复「稳健一号」后可重新下单与绑定 Agent；恢复的账户回到未归档列表。",
  );
  assert.equal(
    model.deleteImpact(PERSONAL),
    "「稳健一号」删除后不可恢复；有交易记录的账户只能归档。",
  );
  assert.equal(model.createSuccessToast("新账户"), "已创建账户「新账户」");
  assert.equal(model.createSuccessToast(""), "已创建账户");
  assert.equal(model.renameSuccessToast("稳健二号"), "已改名为「稳健二号」");
  assert.equal(model.archiveSuccessToast("稳健一号"), "已归档「稳健一号」");
  assert.equal(model.restoreSuccessToast("稳健一号"), "已恢复「稳健一号」");
  assert.equal(model.deleteSuccessToast("稳健一号"), "已删除「稳健一号」");
  assert.equal(model.bindSuccessToast("猎手一号"), "已绑定 Agent「猎手一号」");
  assert.equal(model.unbindSuccessToast("猎手一号"), "已解绑 Agent「猎手一号」");
  assert.equal(model.rulesSuccessToast("稳健一号"), "已更新「稳健一号」的执行边界");
});

/* ---------------- AccountsPage SSR ---------------- */

test("账户页 SSR：列表列、金额、归属人、绑定 Agent 与操作列；只拉未归档（URL 默认全部）", () => {
  const sink = resetAccountsTest();
  const html = renderPage();
  const text = plainText(html);

  // 页头唯一 h1 + 新建主按钮
  assert.equal((html.match(/<h1\b/g) ?? []).length, 1);
  assert.ok(text.includes("账户管理"));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "新建账户")));

  // 默认「全部」不含已归档
  assert.ok(text.includes("稳健一号"));
  assert.ok(text.includes("比赛冲锋"));
  assert.ok(!text.includes("旧账户"));

  // 列内容：编号、类型徽章、归属人、板块、金额
  assert.ok(text.includes("#acc-personal-001"));
  assert.ok(text.includes("个人"));
  assert.ok(text.includes("比赛 #12"));
  assert.ok(text.includes("alice"));
  assert.ok(text.includes("猎手一号"));
  assert.ok(text.includes("主板、创业板"));
  assert.ok(text.includes("全部"));
  assert.ok(text.includes("未绑定 Agent"));
  assert.ok(text.includes("¥100.00万"));
  assert.ok(text.includes("¥25.00万"));
  assert.ok(text.includes("¥24.00万"));
  assert.ok(text.includes("¥50.00万"));
  // 归档账户在默认视图下不出现其归属/现金特征
  assert.ok(!text.includes("¥10.00万"));

  // 行操作：明细主按钮 + ⋯ 菜单
  const detail = stripComments(html).match(
    /<button[^>]*aria-label="查看「稳健一号」的交易明细"[^>]*>[\s\S]*?<\/button>/,
  );
  assert.ok(detail, "应有查看交易明细按钮");
  const more = stripComments(html).match(
    /<button[^>]*aria-label="「稳健一号」的更多操作"[^>]*>[\s\S]*?<\/button>/,
  );
  assert.ok(more, "应有更多操作菜单按钮");

  // 菜单项：归档账户（非恢复），无「恢复账户」
  assert.ok(text.includes("改名"));
  assert.ok(text.includes("归档账户"));
  assert.ok(!text.includes("恢复账户"));
  assert.ok(text.includes("删除账户"));

  // 列表查询走 30s 轮询 + includeArchived=true
  const accountsQuery = sink.queries.find(
    (options) => queryKeyId(options.queryKey) === queryKeyId(qk.accounts.list()),
  );
  assert.ok(accountsQuery, "应发起账户列表查询");
  assert.equal(accountsQuery.refetchInterval, 30_000);
  assert.equal(typeof accountsQuery.queryFn, "function");
  return Promise.resolve(accountsQuery.queryFn()).then(() => {
    const call = sink.calls.find((entry) => entry[0] === "listAdminAccounts");
    assert.deepEqual(call, ["listAdminAccounts", true]);
  });
});

test("账户页 SSR：筛选/搜索走 URL，空态区分搜索无结果与无账户", () => {
  resetAccountsTest();
  const contestHtml = plainText(renderPage({ initialEntries: ["/admin-v2/accounts?status=contest"] }));
  assert.ok(contestHtml.includes("比赛冲锋"));
  assert.ok(!contestHtml.includes("稳健一号"));

  const archivedHtml = plainText(renderPage({ initialEntries: ["/admin-v2/accounts?status=archived"] }));
  assert.ok(archivedHtml.includes("旧账户"));
  assert.ok(!archivedHtml.includes("稳健一号"));
  assert.ok(archivedHtml.includes("已归档"));

  const personalHtml = plainText(renderPage({ initialEntries: ["/admin-v2/accounts?status=personal"] }));
  assert.ok(personalHtml.includes("稳健一号"));
  assert.ok(!personalHtml.includes("比赛冲锋"));

  const searchHtml = plainText(renderPage({ initialEntries: ["/admin-v2/accounts?q=稳健"] }));
  assert.ok(searchHtml.includes("稳健一号"));
  assert.ok(!searchHtml.includes("比赛冲锋"));

  const noMatch = renderPage({ initialEntries: ["/admin-v2/accounts?q=不存在"] });
  const noMatchText = plainText(noMatch);
  assert.ok(noMatchText.includes("没有匹配「不存在」的账户"));
  assert.ok(noMatchText.includes("清除筛选"));

  const emptySink = resetAccountsTest();
  void emptySink;
  const empty = renderSsr(createElement(AccountsPage), {
    initialEntries: ["/admin-v2/accounts"],
    queries: pageQueries({ accounts: query({ items: [], count: 0 }) }),
  });
  assert.ok(plainText(empty).includes("还没有账户"));
  assert.ok(plainText(empty).includes("新建账户"));
});

test("账户页 SSR：分页进 URL（?page=2），越界页码钳到最后一页", () => {
  resetAccountsTest();
  const many = Array.from({ length: 21 }, (_, index) => ({
    ...PERSONAL,
    account_id: `acc-page-${String(index + 1).padStart(2, "0")}`,
    name: `分页账户 ${String(index + 1).padStart(2, "0")}`,
  }));
  const queries = pageQueries({ accounts: query({ items: many, count: many.length }) });

  const page2 = renderSsr(createElement(AccountsPage), {
    initialEntries: ["/admin-v2/accounts?page=2"],
    queries,
  });
  const page2Text = plainText(page2);
  assert.ok(page2Text.includes("分页账户 21"));
  assert.ok(!page2Text.includes("分页账户 01"));
  assert.ok(page2Text.includes("第 21–21 条"));
  assert.ok(page2Text.includes("共 21 条"));
  assert.ok(page2Text.includes("第 2/2 页"));

  const clamp = renderSsr(createElement(AccountsPage), {
    initialEntries: ["/admin-v2/accounts?page=99"],
    queries,
  });
  assert.ok(plainText(clamp).includes("分页账户 21"));
  assert.ok(plainText(clamp).includes("第 2/2 页"));
});

test("账户页 SSR：只读权限隐藏新建与菜单，仅保留明细", () => {
  resetAccountsTest();
  const html = renderPage({ me: query(READ_ONLY_ME) });
  const text = plainText(html);
  assert.ok(!text.includes("新建账户"));
  assert.ok(!stripComments(html).includes("的更多操作"));
  assert.ok(text.includes("稳健一号"));
  assert.ok(stripComments(html).includes('aria-label="查看「稳健一号」的交易明细"'));
});

test("账户页 SSR：加载态骨架、错误态经 adminErrorMessage + request_id、重试按钮", () => {
  resetAccountsTest();
  const loading = renderSsr(createElement(AccountsPage), {
    initialEntries: ["/admin-v2/accounts"],
    queries: pageQueries({
      accounts: query(undefined as any, {
        status: "pending",
        isLoading: true,
        isPending: true,
        isSuccess: false,
        isError: false,
        data: undefined,
      }),
    }),
  });
  assert.ok(loading.includes('data-slot="table-skeleton"'));
  assert.ok(!plainText(loading).includes("还没有账户"));

  const errorHtml = renderSsr(createElement(AccountsPage), {
    initialEntries: ["/admin-v2/accounts"],
    queries: pageQueries({
      accounts: query(undefined as any, {
        status: "error",
        isLoading: false,
        isPending: false,
        isSuccess: false,
        isError: true,
        data: undefined,
        error: httpError("上游炸了", 500, { request_id: "req-acc-9" }),
      }),
    }),
  });
  const errText = plainText(errorHtml);
  assert.ok(errText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(!errText.includes("上游炸了"));
  assert.ok(errText.includes("请求 ID：req-acc-9"));
  assert.ok(errText.includes("重试"));
  assert.ok(!errText.includes("稳健一号"));
});

test("账户页 SSR：比赛账户的规则/归档/删除菜单项禁用并直接露出原因", () => {
  resetAccountsTest();
  const html = stripComments(renderPage());
  const text = plainText(html);

  // 普通账户（个人）与比赛账户各在桌面表 + 移动卡片渲染一次，共 4 份（每组按行序：个人、比赛）
  const rulesItems = menuItemAttrs(html, "编辑规则");
  assert.equal(rulesItems.length, 4);
  assert.deepEqual(rulesItems.map(isMenuItemDisabled), [false, true, false, true]);
  assert.ok(text.includes("比赛账户的交易规则由赛制指定"));

  const archiveItems = menuItemAttrs(html, "归档账户");
  assert.equal(archiveItems.length, 4);
  assert.deepEqual(archiveItems.map(isMenuItemDisabled), [false, true, false, true]);
  assert.ok(text.includes("比赛账户由赛制统一管理，不能归档、恢复或删除"));

  const deleteItems = menuItemAttrs(html, "删除账户");
  assert.equal(deleteItems.length, 4);
  assert.deepEqual(deleteItems.map(isMenuItemDisabled), [false, true, false, true]);

  // 个人账户未绑定 → 解绑禁用并露出原因；比赛账户已绑定 → 解绑可用
  const unbindItems = menuItemAttrs(html, "解绑 Agent");
  assert.equal(unbindItems.length, 4);
  assert.deepEqual(unbindItems.map(isMenuItemDisabled), [true, false, true, false]);
  assert.ok(text.includes("这个账户还没有绑定 Agent"));

  // 绑定入口对两者都可用（比赛未归档）
  const bindItems = menuItemAttrs(html, "绑定 Agent");
  assert.equal(bindItems.length, 4);
  assert.deepEqual(bindItems.map(isMenuItemDisabled), [false, false, false, false]);
});

test("账户页 SSR：已归档账户菜单显示恢复账户，绑定禁用并写明已归档原因", () => {
  resetAccountsTest();
  const html = stripComments(renderPage({ initialEntries: ["/admin-v2/accounts?status=archived"] }));
  const text = plainText(html);
  assert.ok(text.includes("旧账户"));
  assert.ok(text.includes("恢复账户"));
  // 「已归档账户不能绑定 Agent」里也含「归档账户」子串，去掉该原因后再确认没有归档入口
  assert.ok(!text.replace(/已归档账户不能绑定 Agent/g, "").includes("归档账户"));
  assert.ok(text.includes("已归档账户不能绑定 Agent"));

  // 已归档单行在桌面表 + 移动卡片各渲染一次
  const bindItems = menuItemAttrs(html, "绑定 Agent");
  assert.equal(bindItems.length, 2);
  assert.deepEqual(bindItems.map(isMenuItemDisabled), [true, true]);
  const restoreItems = menuItemAttrs(html, "恢复账户");
  assert.equal(restoreItems.length, 2);
  assert.deepEqual(restoreItems.map(isMenuItemDisabled), [false, false]);
  const deleteItems = menuItemAttrs(html, "删除账户");
  assert.equal(deleteItems.length, 2);
  assert.deepEqual(deleteItems.map(isMenuItemDisabled), [false, false]);
});

/* ---------------- 新建账户 FormDialog ---------------- */

test("新建账户弹窗 SSR：可搜索归属人列表、默认本金与字段关联", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      principals: PRINCIPALS,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("新建账户"));
  assert.ok(text.includes("指定归属人，账户由管理员统一开通。"));
  assert.ok(html.includes('aria-label="搜索归属人"'));
  assert.ok(html.includes('placeholder="搜索归属人"'));
  assert.ok(text.includes("Alice"));
  assert.ok(text.includes("#p-user-1 · user"));
  assert.ok(text.includes("猎手一号"));
  assert.ok(text.includes("#p-agent-1 · agent"));

  const nameInput = inputAttrs(html, "create-account-name");
  assert.ok(nameInput.includes('placeholder="留空自动编号"'));
  assert.ok(nameInput.includes('maxlength="32"') || nameInput.includes('maxLength="32"'));
  assert.equal(labelFor(html, "create-account-name"), "账户名");

  const capitalInput = inputAttrs(html, "create-account-capital");
  assert.ok(capitalInput.includes('type="number"'));
  assert.ok(capitalInput.includes('min="1"'));
  assert.ok(capitalInput.includes('value="1000000"'));
  assert.equal(labelFor(html, "create-account-capital"), "初始本金（元）");

  assert.equal(labelFor(html, "create-account-principal-search"), "归属人*（必填）");
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "创建")));
});

test("新建账户弹窗 SSR：提交中禁用取消/提交并显示创建中…", () => {
  resetAccountsTest({ mutationState: { isPending: true } });
  const html = renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      principals: PRINCIPALS,
    }),
  );
  assert.ok(hasDisabledAttr(buttonAttrs(html, "创建中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "取消")));
});

test("新建账户弹窗 SSR：归属人加载/为空/错误与创建失败统一错误留在弹窗", () => {
  resetAccountsTest();
  const loading = renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      principals: [],
      principalsLoading: true,
    }),
  );
  assert.ok(plainText(loading).includes("加载中…"));

  const empty = renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      principals: [],
    }),
  );
  assert.ok(plainText(empty).includes("没有可归属的用户"));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("上游炸了", 500) },
  });
  const errored = renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      principals: PRINCIPALS,
    }),
  );
  const errText = plainText(errored);
  assert.ok(errText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(!errText.includes("上游炸了"));
  assert.ok(errored.includes('data-slot="form-dialog-error"'));
  assert.ok(errText.includes("新建账户"));
});

test("新建账户提交：mutationFn 传参与成功 toast/关窗，失败不 toast 不关窗", async () => {
  const sink = resetAccountsTest({ api: { createAdminAccount: { name: "新账户" } } });
  const closed: boolean[] = [];
  renderSsr(
    createElement(CreateAccountDialog, {
      open: true,
      onOpenChange: (next: boolean) => closed.push(next),
      principals: PRINCIPALS,
    }),
  );
  assert.equal(sink.mutations.length, 1);
  const mutation = sink.mutations[0];
  const vars = { principal_id: "p-user-1", name: "新账户", initial_capital: 500000 };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "createAdminAccount"),
    ["createAdminAccount", vars],
  );
  await mutation.onSuccess({ name: "新账户" }, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已创建账户「新账户」" }]);
  assert.deepEqual(closed, [false]);
  assert.ok(
    sink.invalidations.some((key) => queryKeyId(key) === queryKeyId(qk.accounts.all())),
  );
  assert.ok(sink.invalidations.some((key) => queryKeyId(key) === queryKeyId(qk.overview())));

  mutation.onError(httpError("炸了", 500), vars);
  assert.equal(sink.toasts.length, 1);
  assert.deepEqual(closed, [false]);
});

/* ---------------- 改名 FormDialog ---------------- */

test("改名弹窗 SSR：回填账户名；提交中禁用按钮，失败留弹窗并显示错误", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(RenameAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  assert.ok(plainText(html).includes("改名"));
  const input = inputAttrs(html, "rename-account-name");
  assert.ok(input.includes('value="稳健一号"'));
  assert.ok(input.includes('maxlength="32"') || input.includes('maxLength="32"'));
  assert.equal(labelFor(html, "rename-account-name"), "账户名*（必填）");
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "保存")));

  resetAccountsTest({ mutationState: { isPending: true } });
  const pending = renderSsr(
    createElement(RenameAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  assert.ok(plainText(pending).includes("保存中…"));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "保存中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "取消")));
  // 回填内容仍在，不丢输入
  assert.ok(inputAttrs(pending, "rename-account-name").includes('value="稳健一号"'));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("冲突了", 409) },
  });
  const errored = renderSsr(
    createElement(RenameAccountDialog, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  const errText = plainText(errored);
  assert.ok(errText.includes("冲突了"));
  assert.ok(errored.includes('data-slot="form-dialog-error"'));
  // 弹窗不关闭，标题与输入仍在
  assert.ok(errText.includes("改名"));
  assert.ok(inputAttrs(errored, "rename-account-name").includes('value="稳健一号"'));
});

test("改名提交：mutationFn 传参、成功 toast/关窗/失效，失败不关窗且不 toast", async () => {
  const sink = resetAccountsTest();
  const closed: boolean[] = [];
  renderSsr(
    createElement(RenameAccountDialog, {
      open: true,
      onOpenChange: (next: boolean) => closed.push(next),
      account: PERSONAL,
    }),
  );
  const mutation = sink.mutations[0];
  const vars = { accountId: "acc-personal-001", name: "稳健二号" };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "renameAdminAccount"),
    ["renameAdminAccount", "acc-personal-001", "稳健二号"],
  );
  await mutation.onSuccess({ name: "稳健二号" }, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已改名为「稳健二号」" }]);
  assert.deepEqual(closed, [false]);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.accounts.detail("acc-personal-001")),
    ),
  );

  mutation.onError(httpError("服务错误", 500), vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已改名为「稳健二号」" }]);
  assert.deepEqual(closed, [false]);
});

/* ---------------- 绑定 / 解绑 Agent FormDialog ---------------- */

test("绑定弹窗 SSR：可搜索 Agent、已绑定置灰并显示原因、说明首个绑定成为默认", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(BindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("绑定 Agent"));
  assert.ok(text.includes("一个账户同时只能绑一个 Agent，第一个绑定自动成为默认。"));
  assert.ok(html.includes('aria-label="搜索 Agent"'));
  assert.ok(html.includes('placeholder="搜索 Agent"'));
  assert.ok(text.includes("猎手一号"));
  assert.ok(text.includes("#agent-1 · 活跃 状态"));
  assert.ok(text.includes("守门员"));
  assert.ok(text.includes("#agent-2 · 暂停 状态"));
  assert.ok(text.includes("已绑定"));

  // 已绑定 agent-1 的候选项禁用且旁边露出「已绑定」；agent-2 可选
  const options = optionPickerItems(html);
  assert.equal(options.length, 2);
  assert.ok(options[0].text.includes("猎手一号"));
  assert.equal(options[0].disabled, true);
  assert.ok(options[1].text.includes("守门员"));
  assert.equal(options[1].disabled, false);
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "绑定")));

  resetAccountsTest({ mutationState: { isPending: true } });
  const pending = renderSsr(
    createElement(BindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "绑定中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "取消")));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("权限不足", 403) },
  });
  const errored = renderSsr(
    createElement(BindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  assert.ok(
    plainText(errored).includes("当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号"),
  );
  assert.ok(errored.includes('data-slot="form-dialog-error"'));
});

test("绑定提交：mutationFn 传参、成功 toast（Agent 名）/关窗/失效 agent 详情", async () => {
  const sink = resetAccountsTest();
  const closed: boolean[] = [];
  renderSsr(
    createElement(BindAgentDialog, {
      open: true,
      onOpenChange: (next: boolean) => closed.push(next),
      account: PERSONAL,
      agents: AGENTS,
    }),
  );
  const mutation = sink.mutations[0];
  const vars = { accountId: "acc-personal-001", agentId: "agent-2" };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "bindAdminAccount"),
    ["bindAdminAccount", "acc-personal-001", "agent-2"],
  );
  await mutation.onSuccess({}, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已绑定 Agent「守门员」" }]);
  assert.deepEqual(closed, [false]);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.agents.detail("agent-2")),
    ),
  );
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.accounts.detail("acc-personal-001")),
    ),
  );

  mutation.onError(httpError("x", 500), vars);
  assert.equal(sink.toasts.length, 1);
  assert.deepEqual(closed, [false]);
});

test("解绑弹窗 SSR：只列已绑定 Agent，写清保留/失去，空绑定有空态", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(UnbindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("解绑 Agent"));
  assert.ok(
    text.includes("解绑后该 Agent 不能再操作「比赛冲锋」；账户资金、持仓与流水保留，之后可重新绑定。"),
  );
  assert.ok(text.includes("猎手一号"));
  assert.ok(!text.includes("守门员"));
  assert.ok(html.includes('aria-label="搜索已绑定 Agent"'));
  assert.ok(html.includes('placeholder="搜索已绑定 Agent"'));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "解绑")));

  const empty = renderSsr(
    createElement(UnbindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
      agents: AGENTS,
    }),
  );
  assert.ok(plainText(empty).includes("这个账户还没有绑定 Agent"));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("没权限", 403) },
  });
  const errored = renderSsr(
    createElement(UnbindAgentDialog, {
      open: true,
      onOpenChange: NOOP,
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  assert.ok(
    plainText(errored).includes("当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号"),
  );
});

test("解绑提交：mutationFn 传参、成功 toast/关窗/失效；失败保留", async () => {
  const sink = resetAccountsTest();
  const closed: boolean[] = [];
  renderSsr(
    createElement(UnbindAgentDialog, {
      open: true,
      onOpenChange: (next: boolean) => closed.push(next),
      account: CONTEST,
      agents: AGENTS,
    }),
  );
  const mutation = sink.mutations[0];
  const vars = { accountId: "acc-contest-002", agentId: "agent-1" };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "unbindAdminAccount"),
    ["unbindAdminAccount", "acc-contest-002", "agent-1"],
  );
  await mutation.onSuccess({}, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已解绑 Agent「猎手一号」" }]);
  assert.deepEqual(closed, [false]);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.agents.detail("agent-1")),
    ),
  );

  mutation.onError(httpError("x", 500), vars);
  assert.equal(sink.toasts.length, 1);
  assert.deepEqual(closed, [false]);
});

/* ---------------- 归档 / 恢复 ConfirmDialog ---------------- */

test("归档确认框 SSR：requireReason 未填不可确认、影响面写清保留与失去", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: PERSONAL, mode: "archive" },
      onClose: NOOP,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("归档「稳健一号」"));
  assert.ok(text.includes("归档「稳健一号」后不能再下单、绑定 Agent 或修改规则；现金、持仓与流水保留，可随时恢复。"));
  assert.ok(html.includes('placeholder="为什么归档这个账户"'));
  assert.ok(text.includes("归档原因"));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "归档")));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "取消")));

  resetAccountsTest({ mutationState: { isPending: true } });
  const pending = renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: PERSONAL, mode: "archive" },
      onClose: NOOP,
    }),
  );
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "归档中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "取消")));
  assert.match(pending, /<textarea[^>]*disabled/);

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("不能归档", 409) },
  });
  const errored = renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: PERSONAL, mode: "archive" },
      onClose: NOOP,
    }),
  );
  assert.ok(plainText(errored).includes("不能归档"));
  assert.ok(errored.includes('data-slot="confirm-dialog-error"'));
});

test("恢复确认框 SSR：标题/影响面/文案切换为恢复，同样 requireReason", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: ARCHIVED, mode: "restore" },
      onClose: NOOP,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("恢复「旧账户」"));
  assert.ok(text.includes("恢复「旧账户」后可重新下单与绑定 Agent；恢复的账户回到未归档列表。"));
  assert.ok(text.includes("恢复原因"));
  assert.ok(html.includes('placeholder="为什么恢复这个账户"'));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "恢复")));
});

test("归档/恢复提交：mutationFn 不把 reason 透传给后端，成功 toast/关窗/失效", async () => {
  const sink = resetAccountsTest();
  let closed = 0;
  renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: PERSONAL, mode: "archive" },
      onClose: () => {
        closed += 1;
      },
    }),
  );
  const mutation = sink.mutations[0];
  const vars = { accountId: "acc-personal-001", reason: "长期不用" };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "archiveAdminAccount"),
    ["archiveAdminAccount", "acc-personal-001"],
  );
  assert.equal(sink.calls.some((entry) => entry[0] === "unarchiveAdminAccount"), false);
  await mutation.onSuccess({}, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已归档「稳健一号」" }]);
  assert.equal(closed, 1);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.accounts.detail("acc-personal-001")),
    ),
  );

  sink.mutations.length = 0;
  sink.calls.length = 0;
  closed = 0;
  renderSsr(
    createElement(ArchiveAccountDialog, {
      action: { account: ARCHIVED, mode: "restore" },
      onClose: () => {
        closed += 1;
      },
    }),
  );
  const restore = sink.mutations[0];
  const restoreVars = { accountId: "acc-archived-003", reason: "重新启用" };
  await restore.mutationFn(restoreVars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "unarchiveAdminAccount"),
    ["unarchiveAdminAccount", "acc-archived-003"],
  );
  await restore.onSuccess({}, restoreVars);
  assert.equal(sink.toasts[sink.toasts.length - 1]?.message, "已恢复「旧账户」");
  assert.equal(closed, 1);
});

/* ---------------- 删除 ConfirmDialog requireText ---------------- */

test("删除确认框 SSR：requireText 输入账户名、影响面与确认按钮初始禁用", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(DeleteAccountDialog, {
      account: PERSONAL,
      onClose: NOOP,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("删除「稳健一号」"));
  assert.ok(text.includes("「稳健一号」删除后不可恢复；有交易记录的账户只能归档。"));
  assert.ok(text.includes("输入 稳健一号 确认"));
  assert.ok(html.includes('placeholder="稳健一号"'));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "确认删除")));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "取消")));

  resetAccountsTest({ mutationState: { isPending: true } });
  const pending = renderSsr(
    createElement(DeleteAccountDialog, {
      account: PERSONAL,
      onClose: NOOP,
    }),
  );
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "删除中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "取消")));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("有交易记录", 409) },
  });
  const errored = renderSsr(
    createElement(DeleteAccountDialog, {
      account: PERSONAL,
      onClose: NOOP,
    }),
  );
  assert.ok(plainText(errored).includes("有交易记录"));
  assert.ok(errored.includes('data-slot="confirm-dialog-error"'));
});

test("删除提交：mutationFn 传账户 id，成功 toast/关窗/失效，失败不 toast", async () => {
  const sink = resetAccountsTest();
  let closed = 0;
  renderSsr(
    createElement(DeleteAccountDialog, {
      account: PERSONAL,
      onClose: () => {
        closed += 1;
      },
    }),
  );
  const mutation = sink.mutations[0];
  const vars = { accountId: "acc-personal-001" };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "deleteAdminAccount"),
    ["deleteAdminAccount", "acc-personal-001"],
  );
  await mutation.onSuccess({}, vars);
  assert.deepEqual(sink.toasts, [{ level: "success", message: "已删除「稳健一号」" }]);
  assert.equal(closed, 1);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.accounts.detail("acc-personal-001")),
    ),
  );

  mutation.onError(httpError("x", 500), vars);
  assert.equal(sink.toasts.length, 1);
  assert.equal(closed, 1);
});

/* ---------------- 规则编辑 FormSheet ---------------- */

test("规则抽屉 SSR：回填百分数/笔数/板块 aria-pressed/打法，字段 label 关联", () => {
  resetAccountsTest();
  const html = renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  const text = plainText(html);
  assert.ok(text.includes("执行边界 · 稳健一号"));
  assert.equal(inputAttrs(html, "rules-max-position").match(/value="([^"]*)"/)?.[1], "30");
  assert.equal(inputAttrs(html, "rules-max-gross").match(/value="([^"]*)"/)?.[1], "80");
  assert.equal(inputAttrs(html, "rules-max-daily-loss").match(/value="([^"]*)"/)?.[1], "5");
  assert.equal(inputAttrs(html, "rules-max-trades").match(/value="([^"]*)"/)?.[1], "20");
  assert.equal(
    inputAttrs(html, "rules-allowed-playbooks").match(/value="([^"]*)"/)?.[1],
    "trend, breakout",
  );
  assert.equal(inputAttrs(html, "rules-forbidden").match(/value="([^"]*)"/)?.[1], "chase");
  assert.equal(labelFor(html, "rules-max-position"), "单票上限（%）*（必填）");
  assert.equal(labelFor(html, "rules-max-trades"), "每日最多笔数*（必填）");
  assert.equal(labelFor(html, "rules-allowed-playbooks"), "允许打法");
  assert.equal(labelFor(html, "rules-forbidden"), "禁买打法");

  assert.ok(text.includes("只允许买入选中板块，卖出不受限。"));
  const boards = [...stripComments(html).matchAll(/<button([^>]*data-slot="rules-board"[^>]*)>([\s\S]*?)<\/button>/g)];
  assert.equal(boards.length, 4);
  const boardState = Object.fromEntries(
    boards.map((match) => [
      stripComments(match[2]).replace(/<[^>]+>/g, "").trim(),
      match[1].includes('aria-pressed="true"'),
    ]),
  );
  assert.deepEqual(boardState, {
    主板: true,
    创业板: true,
    科创板: false,
    北交所: false,
  });
  // 未选任何板块时给出全禁说明
  const archived = renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: NOOP,
      account: ARCHIVED,
    }),
  );
  assert.ok(plainText(archived).includes("未选任何板块：禁止全部板块买入。"));
});

test("规则抽屉 SSR：已归档账户显示规则不参与下单；pending/错误保留抽屉", () => {
  resetAccountsTest();
  const archived = renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: NOOP,
      account: ARCHIVED,
    }),
  );
  assert.ok(plainText(archived).includes("已归档账户的规则不参与下单"));

  resetAccountsTest({ mutationState: { isPending: true } });
  const pending = renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "保存中…")));
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "取消")));

  resetAccountsTest({
    mutationState: { isError: true, error: httpError("上游炸了", 500) },
  });
  const errored = renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: NOOP,
      account: PERSONAL,
    }),
  );
  const errText = plainText(errored);
  assert.ok(errText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(!errText.includes("上游炸了"));
  assert.ok(errText.includes("执行边界 · 稳健一号"));
  assert.ok(errored.includes('data-slot="form-sheet-error"'));
});

test("规则提交：mutationFn 载荷换算、成功 toast/关窗/失效；失败不 toast 不关窗", async () => {
  const sink = resetAccountsTest();
  const closed: boolean[] = [];
  renderSsr(
    createElement(AccountRulesSheet, {
      open: true,
      onOpenChange: (next: boolean) => closed.push(next),
      account: PERSONAL,
    }),
  );
  const mutation = sink.mutations[0];
  const input = {
    max_position_pct: 0.25,
    max_gross_pct: 0.6,
    max_daily_loss_pct: 0.035,
    max_trades_per_day: 30,
    allowed_boards: ["main"],
    allowed_playbooks: ["trend"],
    forbidden: [],
  };
  const vars = { accountId: "acc-personal-001", input };
  await mutation.mutationFn(vars);
  assert.deepEqual(
    sink.calls.find((entry) => entry[0] === "updateAdminAccountRules"),
    ["updateAdminAccountRules", "acc-personal-001", input],
  );
  await mutation.onSuccess({ name: "稳健一号" }, vars);
  assert.deepEqual(sink.toasts, [
    { level: "success", message: "已更新「稳健一号」的执行边界" },
  ]);
  assert.deepEqual(closed, [false]);
  assert.ok(
    sink.invalidations.some(
      (key) => queryKeyId(key) === queryKeyId(qk.accounts.detail("acc-personal-001")),
    ),
  );

  mutation.onError(httpError("服务错误", 500), vars);
  assert.equal(sink.toasts.length, 1);
  assert.deepEqual(closed, [false]);
});

/* ---------------- 交易明细 DetailSheet 五 tab ---------------- */

const POSITION: PositionItem = {
  code: "600519",
  name: "贵州茅台",
  qty_total: 100,
  qty_available: 100,
  frozen_qty: 0,
  sellable_qty: 100,
  cost_price: "1600",
  last_price: "1650",
  market_value: "165000",
  pnl: "5000",
  pnl_pct: "3.1",
  quote_as_of: "2026-12-21T10:00:00+08:00",
};

const ORDER: OrderItem = {
  id: 101,
  account_id: "acc-personal-001",
  code: "600519",
  name: "贵州茅台",
  side: "buy",
  price: "12.5",
  qty: 100,
  filled_qty: 100,
  remaining_qty: 0,
  avg_fill_price: "12.5",
  status: "filled",
  reason: "",
  submitted_at: "2026-12-21T09:35:00+08:00",
  filled_at: "2026-12-21T09:36:00+08:00",
  cancelled_at: null,
  expired_at: null,
};

const TRADE: TradeItem = {
  id: 201,
  order_id: 101,
  code: "600519",
  name: "贵州茅台",
  side: "sell",
  price: "12.5",
  qty: 4000,
  amount: "50000",
  fee: "12.5",
  commission: "12.5",
  stamp_tax: "0",
  transfer_fee: "0",
  traded_at: "2026-12-21T09:36:00+08:00",
};

const TRIGGER: TriggerItem = {
  trigger_id: 301,
  account_id: "acc-personal-001",
  agent_id: "agent-1",
  code: "600519",
  side: "sell",
  kind: "stop_loss",
  status: "armed",
  qty: 100,
  reserved_qty: 100,
  oco_group: null,
  oco_role: null,
  parent_order_id: null,
  child_order_id: null,
  fire_seq: 0,
  retry_count: 0,
  stop_price: "9.5",
  take_profit_price: null,
  trigger_price: null,
  action: { type: "order" },
  last_block_reason: "盘口未就绪",
  last_block_at: "2026-12-21T09:40:00+08:00",
  armed_at: "2026-12-21T09:39:00+08:00",
  triggered_at: null,
  valid_until: null,
  expires_reason: null,
  reason: "",
  created_at: "2026-12-21T09:38:00+08:00",
};

const LEDGER_ENTRY: AdminLedgerEntry = {
  id: 401,
  trade_date: "2026-12-21",
  type: "capital_in",
  delta_cash: "1000.5",
  delta_qty: 0,
  balance_after: "260000",
  ref_id: null,
  note: "",
};

function tradeQueries(
  accountId: string,
  overrides: {
    readonly positions?: QueryStubResult<unknown>;
    readonly orders?: QueryStubResult<unknown>;
    readonly trades?: QueryStubResult<unknown>;
    readonly triggers?: QueryStubResult<unknown>;
    readonly ledger?: QueryStubResult<unknown>;
  } = {},
): Array<readonly [unknown, unknown]> {
  const fact = (items: unknown[]) => ({
    fact: { items, count: items.length, account_id: accountId, account_name: PERSONAL.name },
  });
  return [
    [qk.accounts.positions(accountId), overrides.positions ?? query(fact([POSITION]))],
    [qk.accounts.orders(accountId), overrides.orders ?? query(fact([ORDER]))],
    [qk.accounts.trades(accountId), overrides.trades ?? query(fact([TRADE]))],
    [qk.accounts.triggers(accountId), overrides.triggers ?? query(fact([TRIGGER]))],
    [
      qk.accounts.ledger(accountId),
      overrides.ledger ?? query({ entries: [LEDGER_ENTRY], account_id: accountId }),
    ],
  ];
}

function renderTradeSheet(
  initialTab: string,
  overrides: Parameters<typeof tradeQueries>[1] = {},
  account: AdminAccount = PERSONAL,
): string {
  return renderSsr(
    createElement(AccountTradeSheet, {
      open: true,
      onOpenChange: NOOP,
      account,
      initialTab: initialTab as any,
    }),
    { router: false, queries: tradeQueries(account.account_id, overrides) },
  );
}

test("交易明细 SSR：抽屉头部/三列汇总/五 tab 标签齐全，默认持仓表列与金额", () => {
  const sink = resetAccountsTest();
  const html = renderTradeSheet("positions");
  const text = plainText(html);
  assert.ok(html.includes('data-stub="sheet-content"'));
  assert.ok(text.includes("稳健一号"));
  assert.ok(text.includes("#acc-personal-001"));
  assert.ok(text.includes("个人"));
  assert.ok(html.includes('data-slot="account-trade-summary"'));
  assert.ok(text.includes("现金"));
  assert.ok(text.includes("¥25.00万"));
  assert.ok(text.includes("可用"));
  assert.ok(text.includes("¥24.00万"));
  assert.ok(text.includes("初始本金"));
  assert.ok(text.includes("¥100.00万"));

  const tabs = [...stripComments(html).matchAll(/<button([^>]*role="tab"[^>]*)>([\s\S]*?)<\/button>/g)];
  assert.deepEqual(
    tabs.map((match) => stripComments(match[2]).replace(/<[^>]+>/g, "").trim()),
    ["持仓", "委托", "成交", "条件单", "流水"],
  );
  assert.deepEqual(
    tabs.map((match) => match[1].includes('aria-selected="true"')),
    [true, false, false, false, false],
  );

  assert.ok(text.includes("账户持仓"));
  assert.ok(text.includes("600519"));
  assert.ok(text.includes("贵州茅台"));
  assert.ok(text.includes("¥16.50万"));
  assert.ok(text.includes("3.1%"));
  assert.ok(text.includes("5000.00"));

  // 五个明细查询只发一次，key 各自独立
  const keys = sink.queries.map((options) => queryKeyId(options.queryKey));
  for (const key of [
    qk.accounts.positions("acc-personal-001"),
    qk.accounts.orders("acc-personal-001"),
    qk.accounts.trades("acc-personal-001"),
    qk.accounts.triggers("acc-personal-001"),
    qk.accounts.ledger("acc-personal-001"),
  ]) {
    assert.ok(keys.includes(queryKeyId(key)), `应查询 ${JSON.stringify(key)}`);
  }
});

test("交易明细 SSR：委托/成交/条件单/流水四个 tab 的列内容与中文标签", () => {
  resetAccountsTest();
  const orders = plainText(renderTradeSheet("orders"));
  assert.ok(orders.includes("账户委托"));
  assert.ok(orders.includes("已成交"));
  assert.ok(orders.includes("买入"));
  assert.ok(orders.includes("12.50"));

  const trades = plainText(renderTradeSheet("trades"));
  assert.ok(trades.includes("账户成交"));
  assert.ok(trades.includes("卖出"));
  assert.ok(trades.includes("¥5.00万"));
  assert.ok(trades.includes("12.50"));

  const triggers = plainText(renderTradeSheet("triggers"));
  assert.ok(triggers.includes("账户条件单"));
  assert.ok(triggers.includes("止损"));
  assert.ok(triggers.includes("≤ 9.50"));
  assert.ok(triggers.includes("已挂起"));
  assert.ok(triggers.includes("盘口未就绪"));
  assert.ok(triggers.includes("当日"));
  assert.ok(triggers.includes("卖出"));

  const ledger = plainText(renderTradeSheet("ledger"));
  assert.ok(ledger.includes("账户流水"));
  assert.ok(ledger.includes("2026-12-21"));
  assert.ok(ledger.includes("资金转入"));
  assert.ok(ledger.includes("1000.50"));
  assert.ok(ledger.includes("¥26.00万"));
  assert.ok(ledger.includes("—"));
});

test("交易明细 SSR：空态逐 tab 显示「这个账户没有…」", () => {
  resetAccountsTest();
  const emptyFact = { fact: { items: [], count: 0, account_id: "acc-personal-001" } };
  const emptyLedger = { entries: [], account_id: "acc-personal-001" };
  const overrides = {
    positions: query(emptyFact),
    orders: query(emptyFact),
    trades: query(emptyFact),
    triggers: query(emptyFact),
    ledger: query(emptyLedger),
  };
  assert.ok(plainText(renderTradeSheet("positions", overrides)).includes("这个账户没有持仓"));
  assert.ok(plainText(renderTradeSheet("orders", overrides)).includes("这个账户没有委托"));
  assert.ok(plainText(renderTradeSheet("trades", overrides)).includes("这个账户没有成交"));
  assert.ok(plainText(renderTradeSheet("triggers", overrides)).includes("这个账户没有条件单"));
  assert.ok(plainText(renderTradeSheet("ledger", overrides)).includes("这个账户没有流水"));
});

test("交易明细 SSR：per-tab 错误经 adminErrorMessage 并保留「读不到这个账户的…」上下文", () => {
  resetAccountsTest();
  const failed = query(undefined as any, {
    status: "error",
    isLoading: false,
    isPending: false,
    isSuccess: false,
    isError: true,
    data: undefined,
    error: httpError("上游炸了", 500, { request_id: "req-tab-1" }),
  });
  const errors: Array<[string, string, string]> = [
    ["positions", "持仓", "这个账户没有持仓"],
    ["orders", "委托", "这个账户没有委托"],
    ["trades", "成交", "这个账户没有成交"],
    ["triggers", "条件单", "这个账户没有条件单"],
    ["ledger", "流水", "这个账户没有流水"],
  ];
  for (const [tab, label, emptyText] of errors) {
    const html = renderTradeSheet(tab, { [tab]: failed } as any);
    const text = plainText(html);
    assert.ok(
      text.includes(`读不到这个账户的${label}：服务暂时不可用，请稍后重试`),
      `${tab} 应显示统一错误`,
    );
    assert.ok(!text.includes("上游炸了"), `${tab} 不应裸出 error.message`);
    assert.ok(text.includes("请求 ID：req-tab-1"), `${tab} 应带 request_id`);
    assert.ok(!text.includes(emptyText), `${tab} 错误态不应同时显示空态`);
  }
});

test("交易明细 SSR：归档/比赛账户头部徽章沿用账户口径", () => {
  resetAccountsTest();
  const contest = renderTradeSheet("positions", {}, CONTEST);
  const contestText = plainText(contest);
  assert.ok(contestText.includes("比赛"));
  assert.ok(contestText.includes("比赛 #12"));

  const archived = renderTradeSheet("positions", {}, ARCHIVED);
  assert.ok(plainText(archived).includes("已归档"));
});

/* ---------------- 共享：query key 命名空间与目录页注册 ---------------- */

test("共享：qk.accounts.principals() 属于 admin-v2 账户命名空间且与列表 key 不同", () => {
  const principals = qk.accounts.principals();
  assert.equal(principals[0], "admin-v2");
  assert.equal(principals[1], "accounts");
  assert.notEqual(queryKeyId(principals), queryKeyId(qk.accounts.list()));
  assert.notEqual(queryKeyId(principals), queryKeyId(qk.accounts.all()));
});
