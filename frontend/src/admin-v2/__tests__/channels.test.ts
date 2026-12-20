/**
 * T3.2 渠道连接页（`/admin-v2/channels`，parity #18 / item 610）测试。
 *
 * 覆盖验收（plan §1 T3.2 / §3 parity #18；设计文档 §4.1 / §4.2 / §5.1 / §5.2 / §5.3）：
 * - 纯逻辑：三 tab 解析、筛选白名单、标签/tone 映射、`shortId`、`deliveryReason`、
 *   缺凭据字段、凭据草稿构造（只提交非空 trim 值）、env 来源必填校验、占位文案、
 *   启停/测试禁用原因、解除身份映射影响面；
 * - 路由/注册表：`channels` 已 `implemented: true`、权限 `notification:notification:read`、
 *   `loadAdminPage("channels")` 默认导出 `ChannelsPage`；
 * - 共享 key / 失效：`qk.channels.*` 根隔离，六个 `channels.*` mutation 失效
 *   `[qk.channels.all(), qk.audit.all()]`；
 * - SSR 展示：Provider 卡（来源/状态/缺字段/内网回调/禁用原因可见/无回读输入框）、
 *   投递状态条（挂载/最近投递/绑定数/身份数）、默认绑定表 9 列 + `mobileLayout="cards"`
 *   降级 + 「去配置」v2 内链（仅 Agent 目标）、外部身份 tab、投递 tab（两组筛选、7 列、重投）；
 * - 权限收敛：只读管理员看到可见只读原因、无写操作列；`notification:notification:write`
 *   有身份/投递写但没有平台凭据写；`notification:*` 有全部；
 * - 六态：首屏骨架 / 刷新保留旧数据 + 非最新 + UpdatingNotice / 首载错误走
 *   `adminErrorMessage` + `请求 ID` + 重试 / 空态（筛选空态带清除）/ 部分失败隔离；
 * - 凭据只写不回读：SSR 不渲染凭据输入（抽屉关闭）、不出现明文、查询 key 不带凭据；
 * - mutation 语义：捕获 `useMutation` 选项直接调 `mutationFn` / `onSuccess` / `onError`，
 *   核对 API 调用参数、失效 key、成功/失败 toast（失败走 `adminErrorMessage`）。
 *
 * 桩：`@tanstack/react-query` 捕获 useQuery/useMutation 选项与 invalidateQueries、
 * `sonner` 记 toast、`@/lib/admin-api` 记调用并回放 `sink.api`、dialog/sheet/tabs/switch 静态渲染。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";

import {
  query,
  queryKeyId,
  renderSsr,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import { FAKE_QUERY_MODULE_SOURCE } from "./helpers/query-stub.ts";

import type {
  AdminChannelApp,
  AdminChannelAppList,
  AdminChannelAppTestResult,
  AdminChannelBinding,
  AdminChannelDelivery,
  AdminChannelIdentity,
  AdminChannelIdentityWrite,
  AdminChannelStatus,
} from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

// ---------------------------------------------------------------------------
// 桩
// ---------------------------------------------------------------------------

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess?: (data: unknown, variables?: unknown) => Promise<void>;
  onError?: (error: unknown, variables?: unknown) => void;
}

interface ChannelsSink {
  queries: Array<Record<string, any>>;
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  invalidations: unknown[];
  api: Record<string, unknown>;
  mutationState: Record<string, unknown>;
}

function resetChannelsTest(): ChannelsSink {
  const sink: ChannelsSink = {
    queries: [],
    mutations: [],
    toasts: [],
    calls: [],
    invalidations: [],
    api: {},
    mutationState: {},
  };
  (globalThis as any).__channelsTest = sink;
  return sink;
}

const QUERY_CAPTURE_SOURCE = FAKE_QUERY_MODULE_SOURCE.replace(
  "export const useQuery = (options) => lookup(options.queryKey);",
  `export const useQuery = (options) => {
  const sink = globalThis.__channelsTest;
  if (sink && options) sink.queries.push(options);
  return lookup(options.queryKey);
};`,
)
  .replace(
    "export const useMutation = () => mutationResult();",
    `export const useMutation = (options) => {
  const sink = globalThis.__channelsTest;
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
    const sink = globalThis.__channelsTest;
    if (sink) sink.invalidations.push(filters ? filters.queryKey : null);
    return Promise.resolve();
  },`,
  );

stubSsrModule("@tanstack/react-query", QUERY_CAPTURE_SOURCE);

stubSsrModule(
  "sonner",
  `
const sink = () => (globalThis.__channelsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], api: {}, mutationState: {} });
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
const sink = () => (globalThis.__channelsTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [], api: {}, mutationState: {} });
const call = (name, args) => {
  const s = sink();
  s.calls.push([name, ...args]);
  const result = s.api && Object.prototype.hasOwnProperty.call(s.api, name) ? s.api[name] : {};
  if (result instanceof Error) return Promise.reject(result);
  return Promise.resolve(result);
};
export const adminMeQueryOptions = { queryKey: ["admin", "me"], queryFn: () => Promise.reject(new Error("ssr")), retry: false, staleTime: 30000 };
export const fetchAdminChannelApps = (...args) => call("fetchAdminChannelApps", args);
export const fetchAdminChannelStatus = (...args) => call("fetchAdminChannelStatus", args);
export const fetchAdminChannelBindings = (...args) => call("fetchAdminChannelBindings", args);
export const fetchAdminChannelIdentities = (...args) => call("fetchAdminChannelIdentities", args);
export const fetchAdminChannelDeliveries = (...args) => call("fetchAdminChannelDeliveries", args);
export const updateAdminChannelApp = (...args) => call("updateAdminChannelApp", args);
export const importAdminChannelAppEnv = (...args) => call("importAdminChannelAppEnv", args);
export const testAdminChannelApp = (...args) => call("testAdminChannelApp", args);
export const updateAdminChannelIdentity = (...args) => call("updateAdminChannelIdentity", args);
export const deleteAdminChannelIdentity = (...args) => call("deleteAdminChannelIdentity", args);
export const retryAdminChannelDelivery = (...args) => call("retryAdminChannelDelivery", args);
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
`,
);

stubSsrModule(
  "@/components/ui/switch",
  `import React from ${reactUrl};
const h = React.createElement;
export function Switch({ checked, onCheckedChange, ...rest }) {
  return h("input", {
    type: "checkbox",
    role: "switch",
    checked: Boolean(checked),
    readOnly: true,
    onChange() {},
    ...rest,
  });
}
`,
);

// ---------------------------------------------------------------------------
// 动态加载被测模块（必须在桩注册之后）
// ---------------------------------------------------------------------------

const { ADMIN_V2_QUERY_ROOT, qk } = await import("../api/query-keys.ts");
const { adminInvalidationKeys } = await import("../api/invalidate.ts");
const { adminErrorMessage } = await import("../../lib/admin-errors.ts");
const { formatBeijingTime } = await import("../../lib/time.ts");
const model = await import("../pages/channels/channels-model.ts");
const { ChannelsPage } = await import("../pages/channels/ChannelsPage.tsx");
const { ProviderCard } = await import("../pages/channels/ProviderCard.tsx");
const { BindingsTab } = await import("../pages/channels/BindingsTab.tsx");
const { IdentitiesTab } = await import("../pages/channels/IdentitiesTab.tsx");
const { DeliveriesTab } = await import("../pages/channels/DeliveriesTab.tsx");
const { findAdminRouteByName } = await import("../routes.tsx");
const { loadAdminPage } = await import("../page-registry.ts");

// ---------------------------------------------------------------------------
// fixture
// ---------------------------------------------------------------------------

const NOW = Date.now();

const PRINCIPAL_FULL = {
  role: { name: "ops-admin" },
  permissions: ["notification:*"],
};
const PRINCIPAL_WRITE = {
  role: { name: "operator" },
  permissions: ["notification:notification:read", "notification:notification:write"],
};
const PRINCIPAL_READ = {
  role: { name: "auditor" },
  permissions: ["notification:notification:read"],
};

const FEISHU_ENV: AdminChannelApp = {
  provider: "feishu",
  label: "飞书",
  app_id: "cli_masked_1234",
  secret_hint: null,
  source: "env",
  state: "configured",
  enabled: false,
  configured: false,
  missing: ["app_secret", "verification_token"],
  callback_path: "/api/v1/channels/feishu/callback",
  callback_url: "http://127.0.0.1:8700/api/v1/channels/feishu/callback",
  callback_url_is_internal: true,
  capabilities: ["inbound", "room"],
  credential_fields: [
    { name: "app_id", label: "App ID", secret: false, required: true, present: true },
    { name: "app_secret", label: "App Secret", secret: true, required: true, present: false },
    {
      name: "verification_token",
      label: "Verification Token",
      secret: true,
      required: true,
      present: false,
    },
    { name: "encrypt_key", label: "Encrypt Key", secret: true, required: false, present: false },
  ],
};

const WECOM_DB: AdminChannelApp = {
  provider: "wecom",
  label: "企微",
  app_id: "ww_masked_9876",
  secret_hint: "…ab12",
  source: "database",
  state: "enabled",
  enabled: true,
  configured: true,
  missing: [],
  callback_path: "/api/v1/channels/wecom/callback",
  callback_url: "https://arena.example.com/api/v1/channels/wecom/callback",
  callback_url_is_internal: false,
  capabilities: [],
  credential_fields: [
    { name: "corp_id", label: "Corp ID", secret: false, required: true, present: true },
    { name: "agent_id", label: "Agent ID", secret: false, required: true, present: true },
    { name: "secret", label: "Secret", secret: true, required: true, present: true },
    { name: "token", label: "Token", secret: true, required: true, present: true },
    {
      name: "encoding_aes_key",
      label: "EncodingAESKey",
      secret: true,
      required: true,
      present: true,
    },
  ],
};

const APPS_LIST: AdminChannelAppList = {
  items: [FEISHU_ENV, WECOM_DB],
  count: 2,
  callback_base: "http://127.0.0.1:8700",
  callback_base_is_internal: true,
};

const STATUS: AdminChannelStatus = {
  providers: [FEISHU_ENV, WECOM_DB],
  dispatch: { consumer: "channel_delivery", mounted: true, interval_seconds: 5, batch_size: 20 },
  counts: { bindings: 12, identities: 3 },
  last_inbound_at: "2026-12-21T03:00:00Z",
  last_delivery_at: "2026-12-21T02:30:00Z",
  gap: "入站回调 45 秒前",
  as_of: "2026-12-21T02:31:00Z",
};

const BINDING_AGENT: AdminChannelBinding = {
  id: 1,
  provider: "feishu",
  owner_user_id: "owner-1234567890",
  owner_username: "trader",
  external_type: "group",
  external_id: "oc_1234567890abcdef",
  external_name: "打板群",
  target_kind: "agent",
  target_id: "agent-abc-12345678",
  direction: "both",
  reply_mode: "mention_only",
  notify: true,
  enabled: true,
  created_at: "2026-12-20T01:00:00Z",
  updated_at: null,
};

const BINDING_ROOM: AdminChannelBinding = {
  id: 2,
  provider: "wecom",
  owner_user_id: "owner-9876543210",
  owner_username: null,
  external_type: "user",
  external_id: "ou_abcdef1234567890",
  external_name: null,
  target_kind: "room",
  target_id: "room-xyz-987654321",
  direction: "inbound",
  reply_mode: "off",
  notify: false,
  enabled: false,
  created_at: null,
  updated_at: null,
};

const IDENTITY_TRUSTED: AdminChannelIdentity = {
  id: 11,
  provider: "feishu",
  external_user_id: "ou_aaaa1111bbbb2222",
  external_name: "张伟",
  user_id: "user-0000111122223333",
  username: "zhangwei",
  trusted: true,
  source: "code",
  created_at: "2026-12-19T02:00:00Z",
};

const IDENTITY_UNTRUSTED: AdminChannelIdentity = {
  id: 12,
  provider: "wecom",
  external_user_id: "wo_cccc3333dddd4444",
  external_name: null,
  user_id: "user-9999888877776666",
  username: null,
  trusted: false,
  source: "manual",
  created_at: null,
};

function makeDelivery(over: Partial<AdminChannelDelivery>): AdminChannelDelivery {
  return {
    id: 21,
    event_id: 9001,
    event_type: "notify.alert",
    subject_type: "agent",
    subject_id: "agent-1",
    provider: "feishu",
    consumer_kind: "group",
    consumer_id: "oc_chat_****cdef",
    mode: "mirror",
    status: "failed",
    gate: null,
    outcome: null,
    attempts: 2,
    max_attempts: 5,
    next_attempt_at: null,
    external_ref: null,
    last_error: "token 失效",
    delivered_at: null,
    claimed_at: null,
    consumed_at: null,
    acked_at: null,
    created_at: "2026-12-21T02:00:00Z",
    updated_at: null,
    retryable: true,
    ...over,
  };
}

const DELIVERY_FAILED = makeDelivery({});
const DELIVERY_SKIPPED = makeDelivery({
  id: 22,
  event_id: 9002,
  event_type: null,
  provider: "wecom",
  consumer_id: "room_42",
  status: "skipped",
  gate: "binding_disabled",
  last_error: "不该展示的旧错",
  attempts: 1,
  max_attempts: 1,
});
const DELIVERY_ACKED = makeDelivery({
  id: 23,
  event_id: 9003,
  event_type: "notify.heartbeat",
  status: "acked",
  last_error: null,
  attempts: 1,
  retryable: false,
});

function paged<T>(items: readonly T[], total = items.length, page = 1) {
  return {
    items,
    pagination: {
      page,
      page_size: model.CHANNEL_PAGE_SIZE,
      total,
      total_pages: Math.max(1, Math.ceil(total / model.CHANNEL_PAGE_SIZE)),
    },
    count: items.length,
    truncated: false,
  };
}

function serverError(message = "boom", requestId = "req-ch"): Error {
  return Object.assign(new Error(message), { status: 500, request_id: requestId });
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

function hasInvalidation(sink: ChannelsSink, expectedKey: unknown): boolean {
  return sink.invalidations.some((key) => queryKeyId(key) === queryKeyId(expectedKey));
}

// ---------------------------------------------------------------------------
// ChannelsPage SSR 渲染工具
// ---------------------------------------------------------------------------

interface RenderChannelsOptions {
  readonly path?: string;
  readonly me?: QueryStubResult<unknown>;
  readonly apps?: QueryStubResult<unknown>;
  readonly status?: QueryStubResult<unknown>;
  readonly bindings?: QueryStubResult<unknown>;
  readonly identities?: QueryStubResult<unknown>;
  readonly deliveries?: QueryStubResult<unknown>;
}

function channelQueries(
  path: string,
  options: RenderChannelsOptions,
): Array<readonly [unknown, unknown]> {
  const url = new URL(`http://arena.local${path}`);
  const rawProvider = url.searchParams.get("provider") ?? undefined;
  const rawStatus = url.searchParams.get("status") ?? undefined;
  const provider = model.normalizeDeliveryProvider(rawProvider);
  const statusFilter = model.normalizeDeliveryStatus(rawStatus);
  const page = Number(url.searchParams.get("page") ?? "1") || 1;

  return [
    [["admin", "me"], options.me ?? query(PRINCIPAL_FULL)],
    [qk.channels.apps(), options.apps ?? query(APPS_LIST, { dataUpdatedAt: NOW })],
    [qk.channels.status(), options.status ?? query(STATUS, { dataUpdatedAt: NOW })],
    [
      qk.channels.bindings({ page, pageSize: model.CHANNEL_PAGE_SIZE }),
      options.bindings ??
        query(paged([BINDING_AGENT, BINDING_ROOM], 2, page), { dataUpdatedAt: NOW }),
    ],
    [
      qk.channels.identities({ page, pageSize: model.CHANNEL_PAGE_SIZE }),
      options.identities ??
        query(paged([IDENTITY_TRUSTED, IDENTITY_UNTRUSTED], 2, page), { dataUpdatedAt: NOW }),
    ],
    [
      qk.channels.deliveries({
        provider: provider || undefined,
        status: statusFilter || undefined,
        page,
        pageSize: model.CHANNEL_PAGE_SIZE,
      }),
      options.deliveries ??
        query(
          paged([DELIVERY_FAILED, DELIVERY_SKIPPED, DELIVERY_ACKED], 3, page),
          { dataUpdatedAt: NOW },
        ),
    ],
  ];
}

function renderChannels(
  options: RenderChannelsOptions = {},
): { html: string; sink: ChannelsSink } {
  const path = options.path ?? "/admin-v2/channels";
  const sink = resetChannelsTest();
  const html = renderSsr(createElement(ChannelsPage), {
    initialEntries: [path],
    queries: channelQueries(path, options),
  });
  return { html, sink };
}

function cardSlice(html: string, slot: string): string {
  const start = html.indexOf(`data-slot="${slot}"`);
  assert.ok(start >= 0, `页面缺少 data-slot="${slot}"`);
  return html.slice(start);
}

// ---------------------------------------------------------------------------
// 纯函数
// ---------------------------------------------------------------------------

test("resolveChannelTab：只认三 tab，缺省/非法回落 bindings；tab 选项文案同旧页", () => {
  assert.equal(model.resolveChannelTab("bindings"), "bindings");
  assert.equal(model.resolveChannelTab("identities"), "identities");
  assert.equal(model.resolveChannelTab("deliveries"), "deliveries");
  for (const bad of [undefined, null, "", "  ", "bindings ", "BINDINGS", "unknown"]) {
    assert.equal(model.resolveChannelTab(bad as string | undefined), "bindings");
  }
  assert.deepEqual(
    model.CHANNEL_TABS.map((tab) => [tab.value, tab.label]),
    [
      ["bindings", "会话绑定"],
      ["identities", "外部身份"],
      ["deliveries", "投递"],
    ],
  );
  assert.equal(model.CHANNEL_DEFAULT_TAB, "bindings");
  assert.equal(model.CHANNEL_PAGE_SIZE, 20);
  assert.equal(model.CHANNEL_POLL_INTERVAL_MS, 30_000);
  assert.deepEqual([...model.CHANNEL_DELIVERY_FILTER_KEYS], ["provider", "status"]);
  // 后端 channel_admin_routes.py:58-70,333 的权限点原样抄录。
  assert.deepEqual(model.CHANNEL_PERMISSIONS, {
    read: "notification:notification:read",
    write: "notification:notification:write",
    apps: "notification:*",
  });
});

test("标签映射：来源 / 状态 / 目标 / 方向 / 回复 / 身份来源 / 投递状态 / 闸门", () => {
  assert.deepEqual(model.CHANNEL_SOURCE_LABEL, {
    env: "来自 .env",
    database: "已入库",
    none: "未配置",
  });
  assert.deepEqual(model.CHANNEL_STATE_LABEL, {
    unconfigured: "未配置",
    configured: "已配置",
    enabled: "已启用",
  });
  assert.deepEqual(model.TARGET_KIND_LABEL, { agent: "Agent", room: "群房间", user: "用户" });
  assert.deepEqual(model.DIRECTION_LABEL, { inbound: "只接收", outbound: "只发送", both: "双向" });
  assert.deepEqual(model.REPLY_MODE_LABEL, {
    mirror: "镜像回复",
    mention_only: "仅被 @ 时",
    off: "不回复",
  });
  assert.deepEqual(model.IDENTITY_SOURCE_LABEL, { manual: "手工", code: "配对码", inbound: "入站" });
  assert.deepEqual(model.DELIVERY_STATUS_LABEL, {
    produced: "待调度",
    delivered: "待投递",
    claimed: "投递中",
    consumed: "已消费",
    acked: "已送达",
    skipped: "已跳过",
    failed: "失败",
  });
  assert.deepEqual(model.GATE_LABEL, {
    binding_disabled: "绑定停用",
    binding_off: "不回复",
    mention_only: "未被 @",
  });
});

test("筛选选项与白名单：合法值保留，未知/空白回落全部", () => {
  assert.deepEqual(
    model.DELIVERY_PROVIDER_OPTIONS.map((option) => [option.value, option.label]),
    [
      ["", "全部渠道"],
      ["feishu", "飞书"],
      ["wecom", "企微"],
    ],
  );
  assert.deepEqual(
    model.DELIVERY_STATUS_OPTIONS.map((option) => [option.value, option.label]),
    [
      ["", "全部状态"],
      ["delivered", "待投递"],
      ["acked", "已送达"],
      ["skipped", "已跳过"],
      ["failed", "失败"],
    ],
  );
  assert.equal(model.normalizeDeliveryProvider("feishu"), "feishu");
  assert.equal(model.normalizeDeliveryProvider(" wecom "), "wecom");
  assert.equal(model.normalizeDeliveryProvider("dingtalk"), "");
  assert.equal(model.normalizeDeliveryProvider(undefined), "");
  assert.equal(model.normalizeDeliveryProvider(null), "");
  assert.equal(model.normalizeDeliveryStatus("failed"), "failed");
  assert.equal(model.normalizeDeliveryStatus("delivered"), "delivered");
  assert.equal(model.normalizeDeliveryStatus("consumed"), "");
  assert.equal(model.normalizeDeliveryStatus("executing"), "");
  assert.equal(model.normalizeDeliveryStatus(undefined), "");
});

test("tone 映射：投递状态 / 渠道来源 / 渠道状态", () => {
  assert.equal(model.deliveryStatusTone("failed"), "danger");
  assert.equal(model.deliveryStatusTone("acked"), "success");
  assert.equal(model.deliveryStatusTone("claimed"), "running");
  assert.equal(model.deliveryStatusTone("delivered"), "info");
  assert.equal(model.deliveryStatusTone("consumed"), "info");
  assert.equal(model.deliveryStatusTone("produced"), "neutral");
  assert.equal(model.deliveryStatusTone("skipped"), "neutral");
  assert.equal(model.channelSourceTone("database"), "success");
  assert.equal(model.channelSourceTone("env"), "info");
  assert.equal(model.channelSourceTone("none"), "neutral");
  assert.equal(model.channelStateTone("enabled"), "success");
  assert.equal(model.channelStateTone("configured"), "info");
  assert.equal(model.channelStateTone("unconfigured"), "neutral");
});

test("shortId / 外部标签 / deliveryReason：长 id 截前 8 位，闸门优先于 last_error", () => {
  assert.equal(model.shortId("short"), "short");
  assert.equal(model.shortId("12345678"), "12345678");
  assert.equal(model.shortId("owner-1234567890"), "owner-12");
  assert.equal(model.shortId("owner-1234567890", 4), "owne");
  assert.equal(model.bindingExternalLabel(BINDING_AGENT), "打板群");
  assert.equal(model.bindingExternalLabel(BINDING_ROOM), "ou_abcdef1234567890");
  assert.equal(model.identityExternalLabel(IDENTITY_TRUSTED), "张伟");
  assert.equal(model.identityExternalLabel(IDENTITY_UNTRUSTED), "wo_cccc3333dddd4444");

  assert.equal(model.deliveryReason({ gate: "binding_disabled", last_error: "x" }), "绑定停用");
  assert.equal(model.deliveryReason({ gate: "binding_off", last_error: null }), "不回复");
  assert.equal(model.deliveryReason({ gate: "mention_only", last_error: null }), "未被 @");
  assert.equal(model.deliveryReason({ gate: "custom_gate", last_error: null }), "custom_gate");
  assert.equal(model.deliveryReason({ gate: null, last_error: "token 失效" }), "token 失效");
  assert.equal(model.deliveryReason({ gate: null, last_error: null }), null);
});

test("凭据校验：只收非空 trim 值、env 来源缺必填不可保存、必填字段判定", () => {
  assert.deepEqual(
    model.missingCredentialLabels({ credential_fields: FEISHU_ENV.credential_fields }),
    ["App Secret", "Verification Token"],
  );
  assert.deepEqual(
    model.missingCredentialLabels({ credential_fields: WECOM_DB.credential_fields }),
    [],
  );

  assert.deepEqual(model.buildCredentialChanges({}), {});
  assert.deepEqual(model.buildCredentialChanges({ app_id: "   " }), {});
  assert.deepEqual(
    model.buildCredentialChanges({ app_id: " cli_new ", app_secret: "", encrypt_key: " k " }),
    { app_id: "cli_new", encrypt_key: "k" },
  );

  assert.equal(model.isEnvIncomplete(FEISHU_ENV, {}), true);
  assert.equal(
    model.isEnvIncomplete(FEISHU_ENV, { app_id: "cli_new", app_secret: "s1" }),
    true,
  );
  assert.equal(model.isEnvIncomplete(FEISHU_ENV, { app_id: "  ", app_secret: "s1" }), true);
  // 必填项填全即可保存：可选字段（Encrypt Key）留空不阻塞。
  assert.equal(
    model.isEnvIncomplete(FEISHU_ENV, {
      app_id: "cli_new",
      app_secret: "s1",
      verification_token: "v1",
    }),
    false,
  );
  // 已入库的来源（有旧值）不要求一次填全，留空 = 不修改。
  assert.equal(model.isEnvIncomplete(WECOM_DB, {}), false);

  assert.equal(model.credentialDraftDirty({}), false);
  assert.equal(model.credentialDraftDirty({ app_id: "", app_secret: " " }), true);
  assert.equal(model.credentialDraftDirty({ app_id: "x" }), true);
});

test("凭据占位文案：从不回显已存值，只按 present/secret/source 提示", () => {
  assert.equal(
    model.credentialFieldPlaceholder(FEISHU_ENV.credential_fields[1], FEISHU_ENV),
    "填写 App Secret",
  );
  assert.equal(
    model.credentialFieldPlaceholder(WECOM_DB.credential_fields[2], WECOM_DB),
    "已设置，留空不修改",
  );
  assert.equal(
    model.credentialFieldPlaceholder(
      { name: "corp_id", label: "Corp ID", secret: false, required: true, present: true },
      WECOM_DB,
    ),
    "留空不修改（当前值已掩码）",
  );
  assert.equal(
    model.credentialFieldPlaceholder(
      { name: "app_id", label: "App ID", secret: false, required: true, present: true },
      FEISHU_ENV,
    ),
    "填写以覆盖 .env 里的值",
  );
  assert.match(model.CHANNEL_CREDENTIAL_SHEET_DESCRIPTION, /只写不回读/);
});

test("禁用原因可见：启停 / 测试连接都有可照做的中文原因", () => {
  assert.equal(
    model.toggleDisabledReason(FEISHU_ENV, { canManageApps: false, pending: false }),
    model.CHANNEL_PROVIDER_READONLY_HINT,
  );
  assert.equal(
    model.toggleDisabledReason(FEISHU_ENV, { canManageApps: true, pending: false }),
    "凭据入库后才能启停（先把 .env 导入或直接编辑凭据）",
  );
  assert.equal(
    model.toggleDisabledReason(WECOM_DB, { canManageApps: true, pending: false }),
    null,
  );
  assert.equal(
    model.toggleDisabledReason(WECOM_DB, { canManageApps: true, pending: true }),
    "保存中…",
  );

  assert.equal(
    model.testDisabledReason(FEISHU_ENV, { canManageApps: true, pending: false }),
    "先补全必填凭据才能测试连接",
  );
  assert.equal(
    model.testDisabledReason(WECOM_DB, { canManageApps: true, pending: false }),
    null,
  );
  assert.equal(
    model.testDisabledReason(WECOM_DB, { canManageApps: false, pending: false }),
    model.CHANNEL_PROVIDER_READONLY_HINT,
  );
});

test("文案：测试连接成功 toast 与解除身份映射影响面", () => {
  assert.equal(
    model.testConnectionSuccessToast("飞书", { latency_ms: 42 }),
    "飞书连接正常 · 42 ms",
  );
  assert.equal(model.testConnectionSuccessToast("飞书", { latency_ms: null }), "飞书连接正常");
  assert.equal(
    model.unlinkIdentityImpact(IDENTITY_TRUSTED),
    "张伟 之后发的消息会被拒收，直到重新配对。会话绑定不受影响。",
  );
  assert.equal(
    model.unlinkIdentityImpact(IDENTITY_UNTRUSTED),
    "wo_cccc3333dddd4444 之后发的消息会被拒收，直到重新配对。会话绑定不受影响。",
  );
});

// ---------------------------------------------------------------------------
// 路由 / 注册表 / 共享 key / 失效映射
// ---------------------------------------------------------------------------

test("路由与注册表：channels 已 implemented，注册表默认导出 ChannelsPage", async () => {
  const route = findAdminRouteByName("channels");
  assert.ok(route, "channels 路由应存在");
  assert.equal(route.name, "channels");
  assert.equal(route.path, "channels");
  assert.equal(route.group, "messaging");
  assert.equal(route.label, "渠道连接");
  assert.equal(route.permission, "notification:notification:read");
  assert.equal(route.implemented, true);

  const mod = await loadAdminPage("channels");
  assert.equal(mod.default, ChannelsPage);
});

test("共享 key：qk.channels.* 根为 admin-v2 且命名空间互不串；六个 mutation 失效 channels + audit", () => {
  const keys: ReadonlyArray<readonly unknown[]> = [
    qk.channels.all(),
    qk.channels.apps(),
    qk.channels.status(),
    qk.channels.bindings({ page: 1, pageSize: 20 }),
    qk.channels.identities({ page: 1, pageSize: 20 }),
    qk.channels.deliveries({ page: 1, pageSize: 20 }),
  ];
  for (const key of keys) {
    assert.equal(key[0], ADMIN_V2_QUERY_ROOT);
    assert.equal(key[1], "channels");
  }
  assert.deepEqual(qk.channels.all(), [ADMIN_V2_QUERY_ROOT, "channels"]);
  assert.deepEqual(qk.channels.apps(), [ADMIN_V2_QUERY_ROOT, "channels", "apps"]);
  assert.deepEqual(qk.channels.status(), [ADMIN_V2_QUERY_ROOT, "channels", "status"]);
  assert.notDeepEqual(qk.channels.apps(), qk.channels.status());
  assert.notDeepEqual(
    qk.channels.bindings({ page: 1 }),
    qk.channels.bindings({ page: 2 }),
  );
  assert.notDeepEqual(
    qk.channels.identities({ page: 1 }),
    qk.channels.identities({ page: 2 }),
  );
  assert.notDeepEqual(
    qk.channels.deliveries({ provider: "feishu" }),
    qk.channels.deliveries({ provider: "wecom" }),
  );
  assert.notDeepEqual(qk.channels.deliveries({ status: "failed" }), qk.channels.deliveries({}));

  const names = [
    "channels.updateApp",
    "channels.importAppEnv",
    "channels.testApp",
    "channels.updateIdentity",
    "channels.deleteIdentity",
    "channels.retryDelivery",
  ] as const;
  for (const name of names) {
    assert.deepEqual(adminInvalidationKeys(name), [qk.channels.all(), qk.audit.all()], name);
  }
  // 既有 notifications.* 占位条目保持不动。
  assert.deepEqual(adminInvalidationKeys("notifications.updateChannelApp"), [
    qk.notifications.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
});

// ---------------------------------------------------------------------------
// ChannelsPage SSR：默认绑定 tab
// ---------------------------------------------------------------------------

test("默认 tab=bindings：标题 / 三 tab / 投递状态条 / Provider 卡 / 9 列绑定表与去配置内链", () => {
  const { html } = renderChannels();
  assert.match(html, /<h1[^>]*>渠道连接<\/h1>/);
  assert.ok(html.includes("飞书 / 企业微信凭据、会话绑定与外部身份映射。"));
  assert.ok(!html.includes(">只读</span>"));

  // 三 tab：默认选中会话绑定。
  for (const label of ["会话绑定", "外部身份", "投递"]) {
    assert.ok(html.includes(`>${label}</button>`), `缺少 tab ${label}`);
  }
  assert.match(html, /aria-selected="true"[^>]*>会话绑定</);
  assert.match(html, /aria-selected="false"[^>]*>外部身份</);
  assert.match(html, /aria-selected="false"[^>]*>投递</);

  // 投递状态条。
  const statusSlice = cardSlice(html, "channels-status");
  assert.ok(statusSlice.includes("投递任务已挂载"));
  assert.ok(!statusSlice.includes("投递任务未挂载"));
  assert.ok(statusSlice.includes(formatBeijingTime(STATUS.last_delivery_at, { date: true })));
  assert.ok(statusSlice.includes("绑定"));
  assert.ok(statusSlice.includes(">12<"));
  assert.ok(statusSlice.includes("身份"));
  assert.ok(statusSlice.includes(">3<"));
  // `gap` 只描述状态条未展示的 last_inbound_at，不把后端内部说明原样铺到界面上。
  assert.ok(!statusSlice.includes("入站回调 45 秒前"));

  // Provider 卡：飞书（.env / 未配齐 / 内网回调）+ 企微（已入库 / 已启用）。
  const providersSlice = cardSlice(html, "channels-providers");
  assert.ok(providersSlice.includes("飞书"));
  assert.ok(providersSlice.includes("来自 .env"));
  assert.ok(providersSlice.includes("已配置"));
  assert.ok(providersSlice.includes("cli_masked_1234"));
  assert.ok(providersSlice.includes("http://127.0.0.1:8700/api/v1/channels/feishu/callback"));
  assert.ok(providersSlice.includes("内网地址，IM 平台回调不进来；先配 PUBLIC_BASE_URL"));
  assert.ok(providersSlice.includes("缺 App Secret、Verification Token"));
  assert.ok(providersSlice.includes("企微"));
  assert.ok(providersSlice.includes("已入库"));
  assert.ok(providersSlice.includes("已启用"));
  assert.ok(providersSlice.includes("…ab12"));

  // 绑定表 9 列：桌面表（md 以上）+ 卡片降级（md 以下，全部列都带）。
  const bindingsSlice = cardSlice(html, "channels-bindings-card");
  assert.match(bindingsSlice, /data-slot="data-table-table"[^>]*hidden md:block/);
  assert.match(bindingsSlice, /data-slot="data-table-cards"[^>]*md:hidden/);
  for (const header of [
    "外部会话",
    "渠道",
    "归属",
    "目标",
    "方向",
    "回复",
    "状态",
    "创建时间",
    "操作",
  ]) {
    assert.ok(bindingsSlice.includes(`>${header}</th>`), `桌面表缺列 ${header}`);
  }
  const cardsSlice = bindingsSlice.slice(bindingsSlice.indexOf('data-slot="data-table-cards"'));
  for (const header of ["外部会话", "渠道", "归属", "目标", "方向", "回复", "状态", "创建时间"]) {
    assert.ok(cardsSlice.includes(`>${header}</span>`), `卡片降级缺字段 ${header}`);
  }

  // 行内容：外部名回落 external_id、归属回落 shortId、标签映射、时间、状态。
  assert.ok(bindingsSlice.includes("打板群"));
  assert.ok(bindingsSlice.includes("ou_abcdef1234567890"));
  assert.ok(bindingsSlice.includes("trader"));
  assert.ok(bindingsSlice.includes("owner-98"));
  assert.ok(bindingsSlice.includes("群房间"));
  assert.ok(bindingsSlice.includes("room-xyz"));
  assert.ok(bindingsSlice.includes("双向"));
  assert.ok(bindingsSlice.includes("仅被 @ 时"));
  assert.ok(bindingsSlice.includes(">启用</span>"));
  assert.ok(bindingsSlice.includes(">停用</span>"));
  assert.ok(
    bindingsSlice.includes(formatBeijingTime(BINDING_AGENT.created_at, { date: true })),
  );
  assert.ok(bindingsSlice.includes("会话绑定 打板群"));

  // 「去配置」只给 Agent 目标，且必须是 v2 内链（不再指向旧 /admin）。
  assert.ok(html.includes('href="/admin-v2/agents/agent-abc-12345678?tab=channels"'));
  assert.equal((html.match(/去配置/g) ?? []).length, 2, "桌面表 + 卡片各一份，只给 Agent 行");
  assert.ok(!html.includes('href="/admin/agents/'));

  // 凭据只写不回读：抽屉默认关闭，不渲染凭据输入框，也没有密码框/明文回读。
  assert.ok(!html.includes("channel-cred-"));
  assert.ok(!html.includes('type="password"'));
  assert.ok(!html.includes("channel-enabled-wecom") || !/id="channel-enabled-wecom"[^>]*value=/.test(html));
});

test("分页进 URL：?page=2 时列表查询用 page=2，分页条显示 2/3", async () => {
  const { html, sink } = renderChannels({
    path: "/admin-v2/channels?page=2",
    bindings: query(paged([BINDING_AGENT, BINDING_ROOM], 45, 2), { dataUpdatedAt: NOW }),
  });
  assert.match(html, /第 2\/3 页/);
  assert.ok(html.includes(">45</b> 条"));

  const bindingsOptions = sink.queries.find(
    (options) => options.queryKey?.[1] === "channels" && options.queryKey?.[2] === "bindings",
  );
  assert.ok(bindingsOptions, "应捕获绑定列表查询");
  assert.deepEqual(
    bindingsOptions.queryKey,
    qk.channels.bindings({ page: 2, pageSize: model.CHANNEL_PAGE_SIZE }),
  );
  assert.equal(bindingsOptions.enabled, true);
  assert.equal(bindingsOptions.refetchInterval, model.CHANNEL_POLL_INTERVAL_MS);
  await bindingsOptions.queryFn();
  assert.deepEqual(sink.calls[sink.calls.length - 1], [
    "fetchAdminChannelBindings",
    { page: 2, page_size: model.CHANNEL_PAGE_SIZE },
  ]);
});

test("?tab=非法值回落会话绑定；?tab=identities 渲染外部身份 tab（真实查询启用）", () => {
  const fallback = renderChannels({ path: "/admin-v2/channels?tab=bogus" });
  assert.ok(cardSlice(fallback.html, "channels-bindings-card").includes("打板群"));
  assert.ok(!fallback.html.includes('data-slot="channels-identities-card"'));
  assert.match(fallback.html, /aria-selected="true"[^>]*>会话绑定</);

  const { html, sink } = renderChannels({ path: "/admin-v2/channels?tab=identities" });
  assert.match(html, /aria-selected="true"[^>]*>外部身份</);
  assert.ok(!html.includes('data-slot="channels-bindings-card"'));
  const identitiesSlice = cardSlice(html, "channels-identities-card");
  for (const header of ["外部用户", "渠道", "平台账号", "来源", "信任", "绑定时间", "操作"]) {
    assert.ok(identitiesSlice.includes(`>${header}</th>`), `身份表缺列 ${header}`);
  }
  assert.ok(identitiesSlice.includes("张伟"));
  assert.ok(identitiesSlice.includes("wo_cccc3333dddd4444"));
  assert.ok(identitiesSlice.includes("zhangwei"));
  assert.ok(identitiesSlice.includes("user-999"));
  assert.ok(identitiesSlice.includes("配对码"));
  assert.ok(identitiesSlice.includes("手工"));
  assert.ok(identitiesSlice.includes(">可信</span>"));
  assert.ok(identitiesSlice.includes(">未信任</span>"));
  assert.ok(identitiesSlice.includes('aria-label="取消信任 张伟"'));
  assert.ok(identitiesSlice.includes('aria-label="信任 wo_cccc3333dddd4444"'));
  assert.ok(identitiesSlice.includes('aria-label="解除 张伟"'));
  assert.ok(identitiesSlice.includes("外部身份 张伟"));
  assert.ok(!identitiesSlice.includes("去配置"));

  const bindingsOptions = sink.queries.find(
    (options) => options.queryKey?.[1] === "channels" && options.queryKey?.[2] === "bindings",
  );
  const identitiesOptions = sink.queries.find(
    (options) => options.queryKey?.[1] === "channels" && options.queryKey?.[2] === "identities",
  );
  assert.equal(bindingsOptions?.enabled, false);
  assert.equal(identitiesOptions?.enabled, true);
  assert.equal(identitiesOptions?.refetchInterval, model.CHANNEL_POLL_INTERVAL_MS);
});

// ---------------------------------------------------------------------------
// ChannelsPage SSR：投递 tab
// ---------------------------------------------------------------------------

test("?tab=deliveries：两组筛选 + 7 列 + 原因优先闸门 + 重投只给 retryable", async () => {
  const { html, sink } = renderChannels({ path: "/admin-v2/channels?tab=deliveries" });
  assert.match(html, /aria-selected="true"[^>]*>投递</);
  const deliveriesSlice = cardSlice(html, "channels-deliveries-card");

  // 筛选：两个 group 各有全部选项，默认全部。
  assert.ok(deliveriesSlice.includes('role="group" aria-label="按渠道筛选"'));
  assert.ok(deliveriesSlice.includes('role="group" aria-label="按状态筛选"'));
  for (const label of ["全部渠道", "飞书", "企微", "全部状态", "待投递", "已送达", "已跳过", "失败"]) {
    assert.ok(deliveriesSlice.includes(`>${label}</button>`), `缺筛选项 ${label}`);
  }
  assert.match(deliveriesSlice, /aria-pressed="true"[^>]*>全部渠道</);
  assert.match(deliveriesSlice, /aria-pressed="true"[^>]*>全部状态</);

  // 7 列。
  for (const header of ["事件", "消费者", "状态", "原因", "尝试", "时间", "操作"]) {
    assert.ok(deliveriesSlice.includes(`>${header}</th>`), `投递表缺列 ${header}`);
  }
  // 行内容：事件类型缺失给 —、gate 优先于 last_error、尝试 a/b、时间带秒。
  assert.ok(deliveriesSlice.includes("notify.alert"));
  assert.ok(deliveriesSlice.includes("#9001"));
  assert.ok(deliveriesSlice.includes(">—<"));
  assert.ok(deliveriesSlice.includes("#9002"));
  assert.ok(deliveriesSlice.includes("绑定停用"));
  assert.ok(!deliveriesSlice.includes("不该展示的旧错"));
  assert.ok(deliveriesSlice.includes("token 失效"));
  assert.ok(deliveriesSlice.includes(">2/5<"));
  assert.ok(deliveriesSlice.includes(">1/1<"));
  assert.ok(
    deliveriesSlice.includes(
      formatBeijingTime(DELIVERY_FAILED.created_at, { date: true, seconds: true }),
    ),
  );
  // 状态徽标。
  assert.ok(deliveriesSlice.includes(">失败</span>"));
  assert.ok(deliveriesSlice.includes(">已跳过</span>"));
  assert.ok(deliveriesSlice.includes(">已送达</span>"));
  // 重投：failed / skipped 的 retryable 行有，acked 没有（桌面表 + 卡片降级各渲染一份，故 2 行 × 2 = 4）。
  assert.equal((deliveriesSlice.match(/<button\b[^>]*>重投<\/button>/g) ?? []).length, 4);
  assert.ok(deliveriesSlice.includes("投递 #9001 feishu"));

  const deliveriesOptions = sink.queries.find(
    (options) => options.queryKey?.[1] === "channels" && options.queryKey?.[2] === "deliveries",
  );
  assert.equal(deliveriesOptions?.enabled, true);
  await deliveriesOptions.queryFn();
  assert.deepEqual(sink.calls[sink.calls.length - 1], [
    "fetchAdminChannelDeliveries",
    { provider: undefined, status: undefined, page: 1, page_size: model.CHANNEL_PAGE_SIZE },
  ]);
});

test("投递筛选走 URL：?provider=feishu&status=failed 进查询与选中态；非法值回落全部", async () => {
  const filtered = renderChannels({
    path: "/admin-v2/channels?tab=deliveries&provider=feishu&status=failed&page=2",
    deliveries: query(paged([DELIVERY_FAILED], 30, 2), { dataUpdatedAt: NOW }),
  });
  assert.match(filtered.html, /aria-pressed="true"[^>]*>飞书</);
  assert.match(filtered.html, /aria-pressed="true"[^>]*>失败</);
  assert.match(filtered.html, /aria-pressed="false"[^>]*>全部渠道</);
  assert.match(filtered.html, /第 2\/2 页/);

  const options = filtered.sink.queries.find(
    (item) => item.queryKey?.[1] === "channels" && item.queryKey?.[2] === "deliveries",
  );
  assert.deepEqual(
    options?.queryKey,
    qk.channels.deliveries({
      provider: "feishu",
      status: "failed",
      page: 2,
      pageSize: model.CHANNEL_PAGE_SIZE,
    }),
  );
  await options.queryFn();
  assert.deepEqual(filtered.sink.calls[filtered.sink.calls.length - 1], [
    "fetchAdminChannelDeliveries",
    { provider: "feishu", status: "failed", page: 2, page_size: model.CHANNEL_PAGE_SIZE },
  ]);

  // 手改 URL 的未知值不进请求，选中态回落「全部」。
  const bogus = renderChannels({
    path: "/admin-v2/channels?tab=deliveries&provider=dingtalk&status=executing",
  });
  assert.match(bogus.html, /aria-pressed="true"[^>]*>全部渠道</);
  assert.match(bogus.html, /aria-pressed="true"[^>]*>全部状态</);
  const bogusOptions = bogus.sink.queries.find(
    (item) => item.queryKey?.[1] === "channels" && item.queryKey?.[2] === "deliveries",
  );
  assert.deepEqual(
    bogusOptions?.queryKey,
    qk.channels.deliveries({ page: 1, pageSize: model.CHANNEL_PAGE_SIZE }),
  );
  await bogusOptions.queryFn();
  assert.deepEqual(bogus.sink.calls[bogus.sink.calls.length - 1], [
    "fetchAdminChannelDeliveries",
    { provider: undefined, status: undefined, page: 1, page_size: model.CHANNEL_PAGE_SIZE },
  ]);
});

test("投递空态：无筛选「还没有投递记录」，有筛选「没有符合筛选的投递记录」+ 清除筛选", () => {
  const plain = renderChannels({
    path: "/admin-v2/channels?tab=deliveries",
    deliveries: query(paged([])),
  });
  const plainSlice = cardSlice(plain.html, "channels-deliveries-card");
  assert.ok(plainSlice.includes("还没有投递记录"));
  assert.ok(!plainSlice.includes("没有符合筛选的投递记录"));
  assert.ok(!plainSlice.includes(">清除筛选</button>"));

  const filtered = renderChannels({
    path: "/admin-v2/channels?tab=deliveries&provider=feishu",
    deliveries: query(paged([])),
  });
  const filteredSlice = cardSlice(filtered.html, "channels-deliveries-card");
  assert.ok(filteredSlice.includes("没有符合筛选的投递记录"));
  assert.ok(filteredSlice.includes(">清除筛选</button>"));

  // 空数据但筛选值非法（已被回落）按无筛选处理。
  const bogus = renderChannels({
    path: "/admin-v2/channels?tab=deliveries&provider=dingtalk",
    deliveries: query(paged([])),
  });
  assert.ok(cardSlice(bogus.html, "channels-deliveries-card").includes("还没有投递记录"));
});

// ---------------------------------------------------------------------------
// 六态：骨架 / 错误 / 刷新 / 空态
// ---------------------------------------------------------------------------

test("首屏骨架：Provider 卡片骨架、绑定表骨架、投递状态加载文案", () => {
  const loading = loadingQuery();
  const { html } = renderChannels({ apps: loading, status: loading, bindings: loading });
  assert.ok(html.includes('data-slot="card-skeleton"'));
  assert.ok(html.includes('data-slot="table-skeleton"'));
  assert.ok(html.includes("投递状态加载中…"));
  assert.ok(html.includes("尚未更新"));
  assert.ok(!html.includes("还没有配置渠道应用"));
  assert.ok(!html.includes("还没有会话绑定"));
});

test("首载错误走 adminErrorMessage + request_id + 重试，不泄露原始错误文案；部分失败隔离", () => {
  const bindingsFail = renderChannels({
    bindings: query(undefined, {
      error: serverError("relation channel_binding does not exist", "req-bind-1"),
      status: "error",
      isError: true,
      isSuccess: false,
    }),
  });
  const bindingsSlice = cardSlice(bindingsFail.html, "channels-bindings-card");
  assert.ok(bindingsSlice.includes("服务暂时不可用，请稍后重试"));
  assert.ok(bindingsSlice.includes("请求 ID：req-bind-1"));
  assert.ok(bindingsSlice.includes(">重试</button>"));
  assert.ok(!bindingsFail.html.includes("relation channel_binding does not exist"));
  // 列表失败不拖垮 Provider 卡与状态条。
  assert.ok(cardSlice(bindingsFail.html, "channels-providers").includes("来自 .env"));
  assert.ok(cardSlice(bindingsFail.html, "channels-status").includes("投递任务已挂载"));

  const appsFail = renderChannels({
    apps: query(undefined, {
      error: serverError("upstream boom", "req-apps-1"),
      status: "error",
      isError: true,
      isSuccess: false,
    }),
  });
  const providersSlice = cardSlice(appsFail.html, "channels-providers");
  assert.ok(providersSlice.includes("服务暂时不可用，请稍后重试"));
  assert.ok(providersSlice.includes("请求 ID：req-apps-1"));
  assert.ok(!appsFail.html.includes("upstream boom"));
  // 档案失败不拖垮绑定表。
  assert.ok(cardSlice(appsFail.html, "channels-bindings-card").includes("打板群"));

  const statusFail = renderChannels({
    status: query(undefined, {
      error: serverError("status rpc timeout", "req-status-1"),
      status: "error",
      isError: true,
      isSuccess: false,
    }),
  });
  const statusSlice = cardSlice(statusFail.html, "channels-status");
  assert.ok(statusSlice.includes("服务暂时不可用，请稍后重试"));
  assert.ok(statusSlice.includes("请求 ID：req-status-1"));
  assert.ok(!statusFail.html.includes("status rpc timeout"));
  assert.ok(cardSlice(statusFail.html, "channels-providers").includes("来自 .env"));
});

test("刷新失败保留旧数据 + 非最新徽标 + 错误详情（不再提示正在更新）", () => {
  const stale = renderChannels({
    bindings: query(paged([BINDING_AGENT, BINDING_ROOM]), {
      dataUpdatedAt: NOW,
      error: serverError("refresh failed", "req-stale-1"),
      isFetching: true,
      status: "error",
      isError: true,
    }),
  });
  const slice = cardSlice(stale.html, "channels-bindings-card");
  assert.ok(slice.includes(">非最新</span>"));
  assert.ok(slice.includes("请求 ID：req-stale-1"));
  assert.ok(slice.includes("服务暂时不可用，请稍后重试"));
  assert.ok(slice.includes("打板群"), "旧行应保留在屏");
  assert.ok(!slice.includes('data-slot="updating-notice"'));
  assert.ok(!slice.includes('data-slot="table-skeleton"'));
});

test("后台成功刷新：保留旧行 + UpdatingNotice，无 非最新", () => {
  const refreshing = renderChannels({
    bindings: query(paged([BINDING_AGENT, BINDING_ROOM]), {
      dataUpdatedAt: NOW,
      isFetching: true,
    }),
  });
  const slice = cardSlice(refreshing.html, "channels-bindings-card");
  assert.ok(slice.includes('data-slot="updating-notice"'));
  assert.ok(slice.includes("正在更新…"));
  assert.ok(!slice.includes(">非最新</span>"));
  assert.ok(slice.includes("打板群"));
});

test("空态：档案未配置与没有会话绑定；状态未挂载文案", () => {
  const empty = renderChannels({
    apps: query({ ...APPS_LIST, items: [], count: 0 }),
    bindings: query(paged([])),
    status: query({
      ...STATUS,
      dispatch: { ...STATUS.dispatch, mounted: false },
      counts: { bindings: 0, identities: 0 },
      last_delivery_at: null,
      gap: "",
    }),
  });
  assert.ok(cardSlice(empty.html, "channels-providers").includes("还没有配置渠道应用"));
  assert.ok(cardSlice(empty.html, "channels-bindings-card").includes("还没有会话绑定"));
  const statusSlice = cardSlice(empty.html, "channels-status");
  assert.ok(statusSlice.includes("投递任务未挂载"));
  assert.ok(!statusSlice.includes("投递任务已挂载"));
  assert.ok(statusSlice.includes("最近投递"));
  assert.ok(statusSlice.includes(">-<"));
  assert.ok(statusSlice.includes(">0<"));
  assert.ok(!statusSlice.includes('data-slot="channels-status-gap"'));
});

// ---------------------------------------------------------------------------
// 权限收敛
// ---------------------------------------------------------------------------

test("只读管理员（仅 notification:notification:read）：只读徽标 + 可见原因 + 无写操作", () => {
  const { html } = renderChannels({ me: query(PRINCIPAL_READ) });
  assert.ok(html.includes(">只读</span>"));
  const providersSlice = cardSlice(html, "channels-providers");
  // 没有平台凭据写权限：不给 编辑凭据 / 导入到界面 / 测试连接，但有可见原因。
  assert.ok(!providersSlice.includes(">编辑凭据</button>"));
  assert.ok(!providersSlice.includes(">导入到界面</button>"));
  assert.ok(!providersSlice.includes(">测试连接</button>"));
  assert.ok(providersSlice.includes(model.CHANNEL_PROVIDER_READONLY_HINT));

  const identities = renderChannels({
    path: "/admin-v2/channels?tab=identities",
    me: query(PRINCIPAL_READ),
  });
  const identitiesSlice = cardSlice(identities.html, "channels-identities-card");
  assert.ok(identitiesSlice.includes(model.CHANNEL_IDENTITY_READONLY_HINT));
  assert.ok(!identitiesSlice.includes('aria-label="取消信任 '));
  assert.ok(!identitiesSlice.includes('aria-label="解除 '));
  assert.ok(!identitiesSlice.includes(">操作</th>"));

  const deliveries = renderChannels({
    path: "/admin-v2/channels?tab=deliveries",
    me: query(PRINCIPAL_READ),
  });
  const deliveriesSlice = cardSlice(deliveries.html, "channels-deliveries-card");
  assert.ok(deliveriesSlice.includes(model.CHANNEL_DELIVERY_READONLY_HINT));
  assert.ok(!deliveriesSlice.includes(">重投</button>"));
  assert.ok(!deliveriesSlice.includes(">操作</th>"));
});

test("notification:notification:write：能改身份/重投，但平台凭据写入仍需 notification:*", () => {
  const { html } = renderChannels({ me: query(PRINCIPAL_WRITE) });
  assert.ok(!html.includes(">只读</span>"));
  const providersSlice = cardSlice(html, "channels-providers");
  assert.ok(!providersSlice.includes(">编辑凭据</button>"));
  assert.ok(providersSlice.includes(model.CHANNEL_PROVIDER_READONLY_HINT));

  const identities = renderChannels({
    path: "/admin-v2/channels?tab=identities",
    me: query(PRINCIPAL_WRITE),
  });
  const identitiesSlice = cardSlice(identities.html, "channels-identities-card");
  assert.ok(identitiesSlice.includes('aria-label="取消信任 张伟"'));
  assert.ok(identitiesSlice.includes(">操作</th>"));
  assert.ok(!identitiesSlice.includes(model.CHANNEL_IDENTITY_READONLY_HINT));

  const deliveries = renderChannels({
    path: "/admin-v2/channels?tab=deliveries",
    me: query(PRINCIPAL_WRITE),
  });
  const deliveriesSlice = cardSlice(deliveries.html, "channels-deliveries-card");
  assert.ok(deliveriesSlice.includes(">重投</button>"));
  assert.ok(!deliveriesSlice.includes(model.CHANNEL_DELIVERY_READONLY_HINT));
});

test("notification:*：Provider 卡出现全部写操作，数据库来源卡片给出了测试禁用原因", () => {
  const { html } = renderChannels({ apps: query({ ...APPS_LIST, items: [WECOM_DB], count: 1 }) });
  const providersSlice = cardSlice(html, "channels-providers");
  assert.ok(providersSlice.includes(">编辑凭据</button>"));
  assert.ok(providersSlice.includes(">测试连接</button>"));
  // 企微来自库且已配齐：没有「导入到界面」，测试按钮可用（无禁用原因）。
  assert.ok(!providersSlice.includes(">导入到界面</button>"));
  assert.ok(!providersSlice.includes('data-slot="channel-test-reason"'));
  assert.ok(!providersSlice.includes('data-slot="channel-enabled-reason"'));
  // 开关可操作。
  const switchTag = providersSlice.match(/<input[^>]*id="channel-enabled-wecom"[^>]*>/)?.[0] ?? "";
  assert.ok(switchTag.length > 0);
  assert.ok(!/\bdisabled/.test(switchTag));
  assert.ok(/role="switch"/.test(switchTag));
});

// ---------------------------------------------------------------------------
// ProviderCard 组件级：禁用原因可见 / 凭据只写不回读 / mutation 语义
// ---------------------------------------------------------------------------

test("ProviderCard（env 来源）：开关与测试禁用且有可见原因；不回填凭据", () => {
  resetChannelsTest();
  const html = renderSsr(
    createElement(ProviderCard, { app: FEISHU_ENV, canManageApps: true }),
    { router: false, queries: [] },
  );
  assert.ok(html.includes('data-slot="channel-enabled-reason"'));
  assert.ok(html.includes("凭据入库后才能启停（先把 .env 导入或直接编辑凭据）"));
  assert.ok(html.includes('data-slot="channel-test-reason"'));
  assert.ok(html.includes("先补全必填凭据才能测试连接"));
  assert.ok(html.includes('aria-describedby="channel-enabled-reason-feishu"'));
  assert.ok(html.includes('aria-describedby="channel-test-reason-feishu"'));
  const switchTag = html.match(/<input[^>]*id="channel-enabled-feishu"[^>]*>/)?.[0] ?? "";
  assert.ok(switchTag.length > 0);
  assert.ok(/\bdisabled/.test(switchTag));
  const testButton = html.match(/<button\b[^>]*>测试连接<\/button>/)?.[0] ?? "";
  assert.ok(testButton.length > 0);
  assert.ok(/\bdisabled/.test(testButton));
  assert.ok(html.includes(">编辑凭据</button>"));
  assert.ok(html.includes(">导入到界面</button>"));
  // 只写不回读：编辑抽屉默认关闭，页面没有凭据输入框 / 密码框。
  assert.ok(!html.includes('data-slot="form-sheet"'));
  assert.ok(!html.includes("channel-cred-"));
  assert.ok(!html.includes('type="password"'));
  assert.ok(html.includes(">密钥</span>"));
  assert.ok(html.includes("—"));
});

test("ProviderCard：无 notification:* 只读（无按钮 + 可见原因）；pending 时按钮文案与禁用", () => {
  resetChannelsTest();
  const readonlyHtml = renderSsr(
    createElement(ProviderCard, { app: WECOM_DB, canManageApps: false }),
    { router: false, queries: [] },
  );
  assert.ok(!readonlyHtml.includes(">编辑凭据</button>"));
  assert.ok(!readonlyHtml.includes(">测试连接</button>"));
  assert.ok(!readonlyHtml.includes(">导入到界面</button>"));
  assert.ok(readonlyHtml.includes(model.CHANNEL_PROVIDER_READONLY_HINT));
  const readonlySwitch =
    readonlyHtml.match(/<input[^>]*id="channel-enabled-wecom"[^>]*>/)?.[0] ?? "";
  assert.ok(/\bdisabled/.test(readonlySwitch));

  const sink = resetChannelsTest();
  sink.mutationState = { isPending: true };
  const pendingHtml = renderSsr(
    createElement(ProviderCard, { app: FEISHU_ENV, canManageApps: true }),
    { router: false, queries: [] },
  );
  assert.ok(pendingHtml.includes(">导入中…</button>"));
  assert.ok(pendingHtml.includes(">测试中…</button>"));
  const importButton = pendingHtml.match(/<button\b[^>]*>导入中…<\/button>/)?.[0] ?? "";
  assert.ok(/\bdisabled/.test(importButton));
  const testButton = pendingHtml.match(/<button\b[^>]*>测试中…<\/button>/)?.[0] ?? "";
  assert.ok(/\bdisabled/.test(testButton));
});

test("ProviderCard mutation：保存/导入/测试/启停的 API 参数、失效 key 与 toast", async () => {
  const sink = resetChannelsTest();
  renderSsr(createElement(ProviderCard, { app: FEISHU_ENV, canManageApps: true }), {
    router: false,
    queries: [],
  });
  assert.equal(sink.mutations.length, 4);
  const [save, importEnv, testConn, toggle] = sink.mutations;

  // 保存凭据：只把用户填的 changes 发给 PUT，成功后 toast + 失效 channels/audit。
  const saved = await save.mutationFn({ app_id: "cli_new", app_secret: "s3cret" });
  assert.deepEqual(sink.calls[sink.calls.length - 1], [
    "updateAdminChannelApp",
    "feishu",
    { app_id: "cli_new", app_secret: "s3cret" },
  ]);
  await save.onSuccess?.(saved, { app_id: "cli_new", app_secret: "s3cret" });
  assert.deepEqual(sink.toasts, [{ level: "success", message: "飞书凭据已保存" }]);
  assert.ok(hasInvalidation(sink, qk.channels.all()));
  assert.ok(hasInvalidation(sink, qk.audit.all()));

  // 保存失败：toastOnError=false（错误留在编辑抽屉内联展示，走 adminErrorMessage）。
  const toastCount = sink.toasts.length;
  save.onError?.(Object.assign(new Error("app_secret invalid"), { status: 400 }), {});
  assert.equal(sink.toasts.length, toastCount);

  // 导入 .env：POST 无体，成功 toast。
  await importEnv.mutationFn();
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["importAdminChannelAppEnv", "feishu"]);
  await importEnv.onSuccess?.({}, undefined);
  assert.deepEqual(sink.toasts[sink.toasts.length - 1], { level: "success", message: "飞书凭据已从 .env 导入" });

  // 导入失败走统一错误文案（500 → 服务暂时不可用），不裸抛 error.message。
  importEnv.onError?.(serverError("db password leaked", "req-imp-1"), undefined);
  assert.deepEqual(sink.toasts[sink.toasts.length - 1], {
    level: "error",
    message: "服务暂时不可用，请稍后重试",
  });

  // 测试连接：成功带延迟；失败用后端 message；空 message 回落「连接失败」。
  await testConn.mutationFn();
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["testAdminChannelApp", "feishu"]);
  const okResult: AdminChannelAppTestResult = {
    provider: "feishu",
    ok: true,
    error_code: null,
    message: "ok",
    latency_ms: 42,
  };
  await testConn.onSuccess?.(okResult, undefined);
  assert.deepEqual(sink.toasts[sink.toasts.length - 1], { level: "success", message: "飞书连接正常 · 42 ms" });

  const failResult: AdminChannelAppTestResult = {
    provider: "feishu",
    ok: false,
    error_code: "invalid_secret",
    message: "app_secret 校验失败",
    latency_ms: null,
  };
  await testConn.onSuccess?.(failResult, undefined);
  assert.deepEqual(sink.toasts[sink.toasts.length - 1], { level: "error", message: "app_secret 校验失败" });

  await testConn.onSuccess?.({ ...failResult, message: "" }, undefined);
  assert.deepEqual(sink.toasts[sink.toasts.length - 1], { level: "error", message: "连接失败" });

  // 启停：PUT {enabled}，成功刷新但不弹 toast。
  const before = sink.toasts.length;
  await toggle.mutationFn(true);
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["updateAdminChannelApp", "feishu", { enabled: true }]);
  await toggle.onSuccess?.({}, true);
  assert.equal(sink.toasts.length, before);
  assert.ok(hasInvalidation(sink, qk.channels.all()));
});

// ---------------------------------------------------------------------------
// IdentitiesTab / DeliveriesTab：组件级 mutation 与错误
// ---------------------------------------------------------------------------

function renderIdentities(
  overrides: Partial<Parameters<typeof IdentitiesTab>[0]> = {},
): { html: string; sink: ChannelsSink } {
  const sink = resetChannelsTest();
  const html = renderSsr(
    createElement(IdentitiesTab, {
      data: paged([IDENTITY_TRUSTED, IDENTITY_UNTRUSTED]),
      isLoading: false,
      isFetching: false,
      error: null,
      staleError: null,
      page: 1,
      pageSize: model.CHANNEL_PAGE_SIZE,
      canWrite: true,
      onPageChange: () => {},
      onRetry: () => {},
      ...overrides,
    }),
    { router: false, queries: [] },
  );
  return { html, sink };
}

test("IdentitiesTab mutation：信任切换与解除调的接口、失效 key、无 toast", async () => {
  const { sink } = renderIdentities();
  assert.equal(sink.mutations.length, 2);
  const [trust, unlink] = sink.mutations;

  const trustResp: AdminChannelIdentityWrite = {
    id: 12,
    provider: "wecom",
    external_user_id_masked: "wo_c…4444",
    display_name: null,
    trusted: true,
    source: "manual",
    user_id: "user-9999888877776666",
    username: null,
    created_at: null,
  };
  await trust.mutationFn(IDENTITY_UNTRUSTED);
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["updateAdminChannelIdentity", 12, { trusted: true }]);
  await trust.onSuccess?.(trustResp, IDENTITY_UNTRUSTED);
  assert.ok(hasInvalidation(sink, qk.channels.all()));
  assert.ok(hasInvalidation(sink, qk.audit.all()));
  assert.deepEqual(sink.toasts, []);

  await trust.mutationFn(IDENTITY_TRUSTED);
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["updateAdminChannelIdentity", 11, { trusted: false }]);

  // 失败不弹 toast（页面内联 `role=alert` 展示 adminErrorMessage）。
  trust.onError?.(serverError("x", "req-t"), IDENTITY_UNTRUSTED);
  assert.deepEqual(sink.toasts, []);

  await unlink.mutationFn(IDENTITY_TRUSTED);
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["deleteAdminChannelIdentity", 11]);
  await unlink.onSuccess?.({ deleted: 1 }, IDENTITY_TRUSTED);
  assert.ok(hasInvalidation(sink, qk.channels.all()));
  assert.ok(hasInvalidation(sink, qk.audit.all()));
  assert.deepEqual(sink.toasts, []);
});

test("IdentitiesTab：信任失败内联展示 adminErrorMessage；空态与刷新失败", () => {
  const sink = resetChannelsTest();
  sink.mutationState = {
    isError: true,
    error: new Error("该身份刚被其他管理员修改，请刷新后再试"),
  };
  const html = renderSsr(
    createElement(IdentitiesTab, {
      data: paged([IDENTITY_TRUSTED, IDENTITY_UNTRUSTED]),
      isLoading: false,
      isFetching: false,
      error: null,
      staleError: null,
      page: 1,
      pageSize: model.CHANNEL_PAGE_SIZE,
      canWrite: true,
      onPageChange: () => {},
      onRetry: () => {},
    }),
    { router: false, queries: [] },
  );
  assert.ok(html.includes('data-slot="channel-identity-action-error"'));
  assert.ok(html.includes('role="alert"'));
  assert.ok(html.includes("该身份刚被其他管理员修改，请刷新后再试"));

  const empty = renderIdentities({ data: paged([]) });
  assert.ok(cardSlice(empty.html, "channels-identities-card").includes("还没有外部身份"));

  const stale = renderIdentities({
    staleError: serverError("failed", "req-id-stale"),
    isFetching: true,
  });
  const slice = cardSlice(stale.html, "channels-identities-card");
  assert.ok(slice.includes(">非最新</span>"));
  assert.ok(slice.includes("请求 ID：req-id-stale"));
  assert.ok(slice.includes("张伟"), "旧数据保留");
  assert.ok(!slice.includes('data-slot="updating-notice"'));
});

function renderDeliveries(
  overrides: Partial<Parameters<typeof DeliveriesTab>[0]> = {},
): { html: string; sink: ChannelsSink } {
  const sink = resetChannelsTest();
  const html = renderSsr(
    createElement(DeliveriesTab, {
      data: paged([DELIVERY_FAILED, DELIVERY_SKIPPED, DELIVERY_ACKED]),
      isLoading: false,
      isFetching: false,
      error: null,
      staleError: null,
      page: 1,
      pageSize: model.CHANNEL_PAGE_SIZE,
      provider: "",
      status: "",
      hasActiveFilters: false,
      canWrite: true,
      onProviderChange: () => {},
      onStatusChange: () => {},
      onClearFilters: () => {},
      onPageChange: () => {},
      onRetry: () => {},
      ...overrides,
    }),
    { router: false, queries: [] },
  );
  return { html, sink };
}

test("DeliveriesTab mutation：重投调接口、失效 channels+audit、无 toast；失败内联展示", async () => {
  const { sink } = renderDeliveries();
  assert.equal(sink.mutations.length, 1);
  const retry = sink.mutations[0];
  await retry.mutationFn(DELIVERY_FAILED);
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["retryAdminChannelDelivery", 21]);
  await retry.onSuccess?.(
    { id: 21, event_id: 9001, provider: "feishu", status: "delivered", attempts: 0, retryable: false },
    DELIVERY_FAILED,
  );
  assert.ok(hasInvalidation(sink, qk.channels.all()));
  assert.ok(hasInvalidation(sink, qk.audit.all()));
  assert.deepEqual(sink.toasts, []);
  retry.onError?.(serverError("x", "req-r"), DELIVERY_FAILED);
  assert.deepEqual(sink.toasts, []);

  const sinkErr = resetChannelsTest();
  sinkErr.mutationState = {
    isError: true,
    error: new Error("投递状态已变化，不能重投"),
  };
  const html = renderSsr(
    createElement(DeliveriesTab, {
      data: paged([DELIVERY_FAILED, DELIVERY_SKIPPED, DELIVERY_ACKED]),
      isLoading: false,
      isFetching: false,
      error: null,
      staleError: null,
      page: 1,
      pageSize: model.CHANNEL_PAGE_SIZE,
      provider: "",
      status: "",
      hasActiveFilters: false,
      canWrite: true,
      onProviderChange: () => {},
      onStatusChange: () => {},
      onClearFilters: () => {},
      onPageChange: () => {},
      onRetry: () => {},
    }),
    { router: false, queries: [] },
  );
  assert.ok(html.includes('data-slot="channel-delivery-action-error"'));
  assert.ok(html.includes('role="alert"'));
  assert.ok(html.includes("投递状态已变化，不能重投"));
  // 失败时按钮因 pendingId 锁住（本 SSR 下 pendingId 仍为 null，但错误提示已在表上方）。
});

test("BindingsTab：错误态与刷新失败保留旧数据", () => {
  const fail = renderSsr(
    createElement(BindingsTab, {
      data: undefined,
      isLoading: false,
      isFetching: false,
      error: serverError("boom", "req-b2"),
      staleError: null,
      page: 1,
      pageSize: model.CHANNEL_PAGE_SIZE,
      onPageChange: () => {},
      onRetry: () => {},
    }),
    { router: false, queries: [] },
  );
  assert.ok(fail.includes("服务暂时不可用，请稍后重试"));
  assert.ok(fail.includes("请求 ID：req-b2"));
  assert.ok(fail.includes('data-slot="data-table-error"'));
  assert.ok(!fail.includes('data-slot="table-skeleton"'));
});

// ---------------------------------------------------------------------------
// 文案一致性小闸：错误转换直接复用 adminErrorMessage
// ---------------------------------------------------------------------------

test("adminErrorMessage：403 提示权限、业务原文保留", () => {
  assert.equal(
    adminErrorMessage(Object.assign(new Error("forbidden"), { status: 403 })),
    "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  );
  assert.equal(adminErrorMessage(new Error("凭据格式不正确")), "凭据格式不正确");
});
