/**
 * T1.3 事件管理页测试（item 594）：
 * - `/admin-v2/events?tab=events|dlq|subscriptions` 三页签；
 * - 事件检索：trace_id 搜索 + 可见筛选 + 「更多筛选」Popover、非法 UUID 不发请求且保留旧数据；
 * - `event.invalid_filter` → `InvalidFilterState`（不当作「没有数据」）；
 * - 详情三段（摘要 / 投递明细 / 原始 JSON）、重放确认；死信重投 / 丢弃（`requireReason`）；
 * - 订阅列表 / 事件类型反查 / 最近唤醒抽屉；手动发事件表单 + payload 校验。
 *
 * SSR 测试桩：Dialog / Sheet / Popover / Command / sonner 走 `stubSsrModule`，
 * 其余 UI（Button/Input/Badge/Card/Table…）用真实实现。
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
  AdminDeadLetterPage,
  AdminDeadLetterRow,
  AdminEventDeliveryDetail,
  AdminEventDeliveryRow,
  AdminEventDetail,
  AdminEventPage,
  AdminEventRow,
  AdminEventSubscriptionDetail,
  AdminEventSubscriptionPage,
  AdminEventSubscriptionRow,
  AdminWake,
} from "../../lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

uiStub(
  "sonner",
  "export const toast = { success() {}, error() {}, message() {}, warning() {} }; export default toast;",
);

uiStub(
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
  return asChild && React.isValidElement(children)
    ? React.cloneElement(children, rest)
    : h("p", rest, children);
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

uiStub(
  "@/components/ui/sheet",
  `
export function Sheet({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function SheetContent({ children, ...rest }) {
  return h("div", { "data-stub": "sheet-content", ...rest }, children);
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
export function SheetDescription({ children, ...rest }) {
  return h("p", rest, children);
}
export function SheetTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetClose({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetOverlay() {
  return null;
}
`,
);

uiStub(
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
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

uiStub(
  "@/components/ui/command",
  `
export function Command({ children, ...rest }) {
  const { loop, shouldFilter, ...dom } = rest;
  return h("div", { "data-stub": "command", ...dom }, children);
}
export function CommandInput({ placeholder, value, onValueChange, ...rest }) {
  return h("input", {
    "data-stub": "command-input",
    placeholder,
    value,
    onChange() {},
    ...rest,
  });
}
export function CommandList({ children, ...rest }) {
  return h("div", { "data-stub": "command-list", ...rest }, children);
}
export function CommandEmpty({ children, ...rest }) {
  return h("div", { "data-stub": "command-empty", ...rest }, children);
}
export function CommandGroup({ heading, children, ...rest }) {
  return h(
    "div",
    { "data-stub": "command-group", "data-heading": heading, ...rest },
    h("div", { "data-stub": "command-group-heading" }, heading),
    children,
  );
}
export function CommandItem({ children, disabled, onSelect, value, ...rest }) {
  return h(
    "div",
    {
      "data-stub": "command-item",
      "data-disabled": disabled ? "true" : undefined,
      "data-value": value,
      ...rest,
    },
    children,
  );
}
export function CommandSeparator() {
  return h("hr");
}
export function CommandDialog({ children }) {
  return h(React.Fragment, null, children);
}
`,
);

test.after(clearSsrModuleStubs);

const { qk } = await import("../api/query-keys.ts");
const {
  buildEventsRequest,
  EVENT_TYPE_FILTER_OPTIONS,
} = await import("../pages/events/EventsTab.tsx");
const {
  EventDetailSheet,
  isInvalidEventFilterError,
} = await import("../pages/events/EventDetailSheet.tsx");
const { SubscriptionDetailSheet } = await import(
  "../pages/events/SubscriptionsTab.tsx"
);
const { default: EventsPage, parsePayloadError, PublishEventSheet } = await import(
  "../pages/events/EventsPage.tsx"
);

const SUPER_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["*"],
  session_id: "sess-1",
};

const READ_ONLY_ME = {
  admin: { id: 2, username: "auditor", role: "viewer" },
  role: { name: "viewer" },
  permissions: ["event:stream:read"],
  session_id: "sess-2",
};

const REPLAY_ONLY_ME = {
  admin: { id: 3, username: "replayer", role: "operator" },
  role: { name: "operator" },
  permissions: ["event:stream:read", "event:stream:replay"],
  session_id: "sess-3",
};

type RenderSsrOptions = NonNullable<Parameters<typeof renderSsr>[1]>;

/** EventsPage 必查 `/admin/me`（写入口按权限隐藏）；默认给超管，单测可按需覆盖。 */
function renderEventsPage(options: RenderSsrOptions): string {
  return renderSsr(createElement(EventsPage), {
    ...options,
    queries: [
      [["admin", "me"], query(SUPER_ME)],
      ...(options.queries ?? []),
    ],
  });
}
const { canConfirmDialog } = await import("../ui/confirm-dialog.tsx");

const AGENT_ID = "11111111-1111-4111-8111-111111111111";
const OTHER_AGENT_ID = "22222222-2222-4222-8222-222222222222";

const EVENT_ROW: AdminEventRow = {
  id: 42,
  type: "market.news_flash",
  type_label: "资讯快讯",
  type_description: "交易所或财联社快讯入库。",
  severity: 0,
  subject_type: "market",
  subject_id: "000001",
  dedupe_key: "news:42",
  origin: "news:flash:7",
  trace_id: "trace-abc",
  as_of: "2026-12-21T02:00:00Z",
  created_at: "2026-12-21T02:00:01Z",
  delivery: {
    pending: 0,
    delivered: 1,
    skipped: 0,
    failed: 0,
    discarded: 0,
    unknown: 0,
    total: 1,
  },
  payload: { title: "测试快讯", code: "000001" },
};

const WAKE_ROW: AdminWake = {
  id: 501,
  agent_id: AGENT_ID,
  event_id: 42,
  priority: 0,
  status: "done",
  attempts: 1,
  run_after: "2026-12-21T02:00:10Z",
  claimed_at: "2026-12-21T02:00:05Z",
  created_at: "2026-12-21T02:00:02Z",
};

const DEAD_LETTER_ROW: AdminDeadLetterRow = {
  id: 9001,
  agent_id: AGENT_ID,
  event_id: 42,
  priority: 0,
  status: "dead",
  attempts: 5,
  run_after: null,
  claimed_at: null,
  created_at: "2026-12-21T02:00:02Z",
  event: {
    type: "market.news_flash",
    type_label: "资讯快讯",
    subject_type: "market",
    subject_id: "000001",
    severity: 0,
    origin: "news:flash:7",
    trace_id: "trace-abc",
    created_at: "2026-12-21T02:00:01Z",
  },
};

const SUBSCRIPTION_ROW: AdminEventSubscriptionRow = {
  agent_id: AGENT_ID,
  agent_name: "研究 Agent",
  agent_status: "active",
  on: ["market.*", "risk.circuit_breaker", "trading.order_filled"],
  priority: 0,
  budget: { max_wakes_per_day: 20, quiet_hours: [22, 7], coalesce_ms: 1500 },
  where: { min_severity: 1 },
  subscribed_to_event_type: true,
};

const ORPHAN_SUBSCRIPTION_ROW: AdminEventSubscriptionRow = {
  agent_id: OTHER_AGENT_ID,
  agent_name: null,
  agent_status: null,
  on: ["market.*", "agent.wake.done"],
  priority: 2,
  budget: {},
  where: {},
  subscribed_to_event_type: null,
};

const DELIVERY_ROW: AdminEventDeliveryRow = {
  agent: {
    id: AGENT_ID,
    name: "研究 Agent",
    status: "active",
    owner_username: "alice",
  },
  matched: { covered: true, pattern: "market.*", source: "current_policy" },
  gate: { reason: "quiet_hours", detail: { seconds: 30 } },
  delivery: {
    wake_id: 501,
    status: "done",
    queued_at: "2026-12-21T02:00:02Z",
    claimed_at: "2026-12-21T02:00:05Z",
    attempts: 1,
    via: "subscription",
  },
  run: {
    run_id: 77,
    state: "ok",
    outcome: "acted",
    started_at: "2026-12-21T02:00:06Z",
    ended_at: "2026-12-21T02:00:07.5Z",
    duration_ms: 1500,
    token_used: 1500,
    outputs: [
      { kind: "diary", id: "d-1", title: "今日复盘", at: "2026-12-21T02:00:07Z" },
    ],
  },
  receipt: { outcome: "acted", summary: "已记录快讯" },
};

function pageOf<T>(items: T[]): {
  total: number;
  items: T[];
  page: number;
  page_size: number;
  total_pages: number;
} {
  return {
    total: items.length,
    items,
    page: 1,
    page_size: 50,
    total_pages: 1,
  };
}

function eventsPage(
  items: AdminEventRow[],
  overrides: Partial<AdminEventPage> = {},
): AdminEventPage {
  return { ...pageOf(items), ...overrides };
}

function assertInputsAccessible(html: string): void {
  const inputs = html.match(/<(?:input|textarea)\b[^>]*>/g) ?? [];
  for (const tag of inputs) {
    if (/type="hidden"/.test(tag)) continue;
    if (/aria-label="[^"]+"/.test(tag)) continue;
    if (/\bid="[^"]+"/.test(tag)) continue;
    assert.fail(`输入控件缺少可访问名称（aria-label 或 label htmlFor）：${tag}`);
  }
}

function assertButtonsAccessible(html: string): void {
  const buttons = html.match(/<button\b[^>]*>[\s\S]*?<\/button>/g) ?? [];
  for (const button of buttons) {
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

test("buildEventsRequest：非法 Agent UUID 不发请求（enabled=false）且不把坏值带进请求/缓存 key", () => {
  const request = buildEventsRequest(
    {
      agent: "not-a-uuid",
      trace_id: "  trace-abc  ",
      dedupe_key: "news:42",
      type: "market.news_flash, risk.circuit_breaker",
      severity: "0,2,9",
      from: "not-a-date",
    },
    3,
  );
  assert.equal(request.agentInvalid, true);
  assert.equal(request.enabled, false);
  assert.equal(request.agentRaw, "not-a-uuid");
  assert.equal(request.apiQuery.agent, undefined);
  assert.equal(request.listKey.agent, undefined);
  assert.deepEqual(request.types, ["market.news_flash", "risk.circuit_breaker"]);
  assert.deepEqual(request.apiQuery.types, ["market.news_flash", "risk.circuit_breaker"]);
  assert.deepEqual(request.severities, ["0", "2"]);
  assert.deepEqual(request.apiQuery.severities, [0, 2]);
  assert.equal(request.apiQuery.trace_id, "trace-abc");
  assert.equal(request.apiQuery.dedupe_key, "news:42");
  assert.equal(request.apiQuery.from, undefined);
  assert.equal(request.apiQuery.page, 3);
  assert.equal(request.apiQuery.page_size, 50);
  assert.equal(request.listKey.traceId, "trace-abc");
  assert.equal(request.listKey.dedupeKey, "news:42");
  assert.equal(request.listKey.page, 3);
});

test("buildEventsRequest：合法 UUID 才进请求与缓存 key；换 Agent 不会命中同一缓存 key", () => {
  const first = buildEventsRequest({ agent: ` ${AGENT_ID} ` }, 1);
  const second = buildEventsRequest({ agent: OTHER_AGENT_ID }, 1);
  assert.equal(first.agentInvalid, false);
  assert.equal(first.enabled, true);
  assert.equal(first.apiQuery.agent, AGENT_ID);
  assert.equal(first.listKey.agent, AGENT_ID);
  assert.equal(second.listKey.agent, OTHER_AGENT_ID);
  assert.notDeepEqual(first.listKey, second.listKey);
  assert.equal(first.apiQuery.trace_id, undefined);
  assert.equal(first.apiQuery.dedupe_key, undefined);
});

test("buildEventsRequest：datetime-local 转 ISO 进 URL → 请求", () => {
  const request = buildEventsRequest(
    { from: "2026-12-21T01:00:00.000Z", to: "2026-12-21T02:00:00.000Z" },
    1,
  );
  assert.equal(request.apiQuery.from, "2026-12-21T01:00:00.000Z");
  assert.equal(request.apiQuery.to, "2026-12-21T02:00:00.000Z");
  assert.equal(request.listKey.from, "2026-12-21T01:00:00.000Z");
  assert.equal(request.listKey.to, "2026-12-21T02:00:00.000Z");
});

test("isInvalidEventFilterError：识别 HTTP 400 / code / detail.code，普通错误不误判", () => {
  assert.equal(isInvalidEventFilterError(Object.assign(new Error("x"), { status: 400 })), true);
  assert.equal(
    isInvalidEventFilterError(Object.assign(new Error("x"), { code: "event.invalid_filter" })),
    true,
  );
  assert.equal(
    isInvalidEventFilterError({ status: 400, detail: { code: "event.invalid_filter" } }),
    true,
  );
  assert.equal(isInvalidEventFilterError(Object.assign(new Error("x"), { status: 403 })), false);
  assert.equal(isInvalidEventFilterError(new Error("boom")), false);
  assert.equal(isInvalidEventFilterError(null), false);
});

test("EventsPage：事件页签渲染搜索/可见筛选/更多筛选；非法 UUID 保留旧数据并标错", () => {
  const request = buildEventsRequest(
    { trace_id: "trace-abc", agent: "not-a-uuid" },
    2,
  );
  const html = renderEventsPage( {
    initialEntries: [
      "/admin-v2/events?tab=events&trace_id=trace-abc&agent=not-a-uuid&page=2",
    ],
    queries: [
      [
        qk.events.list(request.listKey),
        query(
          eventsPage([EVENT_ROW], {
            total: 1,
            page: 2,
            total_pages: 1,
          }),
        ),
      ],
    ],
  });

  // 页面头与三页签
  assert.match(html, /事件管理/);
  assert.match(html, /手动发事件/);
  assert.match(html, /事件<\/button>|>事件</);
  assert.match(html, /死信/);
  assert.match(html, /订阅/);

  // 搜索框 + 2 个可见筛选 + 更多筛选字段
  assert.match(html, /placeholder="搜索 trace_id"/);
  assert.match(html, /aria-label="按 trace_id 搜索事件"/);
  assert.match(html, /value="trace-abc"/);
  assert.match(html, /类型/);
  assert.match(html, /级别/);
  assert.match(html, /更多筛选/);
  assert.match(html, /id="events-filter-agent"/);
  assert.match(html, /id="events-filter-dedupe-key"/);
  assert.match(html, /id="events-filter-from"/);
  assert.match(html, /id="events-filter-to"/);
  assert.match(html, /type="datetime-local"/);

  // 非法 UUID：保留旧数据 + 字段错误 role=alert + aria-invalid + 名称关联
  assert.match(html, /资讯快讯/);
  assert.match(html, /data-slot="data-table"/);
  const agentInput = html.match(/<input[^>]*id="events-filter-agent"[^>]*>/)?.[0] ?? "";
  assert.match(agentInput, /aria-invalid="true"/);
  assert.match(agentInput, /aria-describedby="[^"]*events-filter-agent-error/);
  assert.match(
    html,
    /id="events-filter-agent-error" data-slot="field-error" role="alert"[^>]*>请填完整的 Agent UUID，或清空后继续。</,
  );
  assert.match(html, /清空搜索/);

  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("EventsPage：合法 UUID + 类型/级别筛选进请求 key，正常展示列表且无字段错误", () => {
  const filters = {
    agent: AGENT_ID,
    type: "market.news_flash",
    severity: "0,2",
  };
  const request = buildEventsRequest(filters, 1);
  const html = renderEventsPage( {
    initialEntries: [
      `/admin-v2/events?tab=events&agent=${AGENT_ID}&type=market.news_flash&severity=0%2C2`,
    ],
    queries: [[qk.events.list(request.listKey), query(eventsPage([EVENT_ROW]))]],
  });
  assert.match(html, /资讯快讯/);
  assert.match(html, /P0 紧急/);
  assert.match(html, /data-slot="data-table"/);
  assert.doesNotMatch(html, /请填完整的 Agent UUID/);
  const agentInput = html.match(/<input[^>]*id="events-filter-agent"[^>]*>/)?.[0] ?? "";
  assert.match(agentInput, /value="11111111-1111-4111-8111-111111111111"/);
  assert.doesNotMatch(agentInput, /aria-invalid="true"/);
  // 选中了类型/级别 → 有「清除/重置」入口
  assert.match(html, /重置/);
  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("EventsPage：event.invalid_filter（HTTP 400）→ InvalidFilterState，不渲染空态/表格", () => {
  const error = Object.assign(new Error("筛选条件不合法：trace_id 格式错误"), {
    status: 400,
    code: "event.invalid_filter",
  });
  const request = buildEventsRequest({ trace_id: "bad filter" }, 1);
  const html = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=events&trace_id=bad+filter"],
    queries: [
      [
        qk.events.list(request.listKey),
        query(undefined, {
          data: undefined,
          error,
          status: "error",
          isError: true,
          isSuccess: false,
          isLoading: false,
          isPending: false,
          isFetching: false,
        }),
      ],
    ],
  });
  assert.match(html, /data-slot="invalid-filter-state"/);
  assert.match(html, /筛选条件不合法：trace_id 格式错误/);
  assert.match(html, /调整或清空筛选条件后会自动继续。/);
  assert.doesNotMatch(html, /data-slot="data-table"/);
  assert.doesNotMatch(html, /data-slot="empty-state"/);
  assert.doesNotMatch(html, /data-slot="error-state"/);
});

test("EventsPage：加载态 → TableSkeleton；普通错误 → ErrorState；空态 → EmptyState", () => {
  const request = buildEventsRequest({}, 1);
  const key = qk.events.list(request.listKey);

  const loading = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=events"],
    queries: [
      [
        key,
        query(undefined, {
          data: undefined,
          isLoading: true,
          isPending: true,
          isFetching: true,
          status: "pending",
          isSuccess: false,
          error: null,
        }),
      ],
    ],
  });
  assert.match(loading, /data-slot="table-skeleton"/);
  assert.match(loading, /加载中/);
  assertInputsAccessible(loading);
  assertButtonsAccessible(loading);

  const failed = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=events"],
    queries: [
      [
        key,
        query(undefined, {
          data: undefined,
          error: Object.assign(new Error("数据库连接失败"), { status: 503 }),
          status: "error",
          isError: true,
          isSuccess: false,
          isLoading: false,
          isPending: false,
          isFetching: false,
        }),
      ],
    ],
  });
  assert.match(failed, /data-slot="error-state"/);
  assert.match(failed, /role="alert"/);
  assert.match(failed, /服务暂时不可用，请稍后重试/);
  assert.match(failed, /重试/);
  assertButtonsAccessible(failed);

  const empty = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=events"],
    queries: [[key, query(eventsPage([]))]],
  });
  assert.match(empty, /data-slot="empty-state"/);
  assert.match(empty, /还没有事件/);
  assert.doesNotMatch(empty, /还没有事件[\s\S]*清除筛选/);
  assertButtonsAccessible(empty);
});

test("EventsPage：未知 tab 回落事件页签（URL tab 驱动）", () => {
  const request = buildEventsRequest({}, 1);
  const html = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=unknown"],
    queries: [[qk.events.list(request.listKey), query(eventsPage([EVENT_ROW]))]],
  });
  assert.match(html, /data-slot="events-tab"/);
  assert.match(html, /资讯快讯/);
});

test("EventsPage：死信页签展示队列与重投/丢弃入口；丢弃必须填原因", () => {
  const page: AdminDeadLetterPage = { ...pageOf([DEAD_LETTER_ROW]), page: 2 };
  const html = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=dlq&page=2"],
    queries: [[qk.dlq.list({ page: 2, pageSize: 50 }), query(page)]],
  });
  assert.match(html, /data-slot="dlq-tab"/);
  assert.match(html, /死信队列/);
  assert.match(html, /资讯快讯/);
  assert.match(html, /market.news_flash/);
  assert.match(html, /aria-label="重投死信 #9001"/);
  assert.match(html, /aria-label="丢弃死信 #9001"/);
  assert.match(html, />重投</);
  assert.match(html, />丢弃</);
  assertInputsAccessible(html);
  assertButtonsAccessible(html);

  // 丢弃对话框 `requireReason` 空原因不可提交；填写后才放行
  assert.equal(canConfirmDialog({ requireReason: true, reason: "   " }), false);
  assert.equal(
    canConfirmDialog({ requireReason: true, reason: "重复投递，已人工处理" }),
    true,
  );
  assert.equal(
    canConfirmDialog({ requireReason: true, reason: "ok", isPending: true }),
    false,
  );
});

test("EventsPage：订阅页签列表、跨 agent 事件类型反查、孤儿提示与详情入口", () => {
  const apiQuery = {
    event_type: "market.news_flash",
    has_budget: true,
    include_orphans: undefined,
    page: 1,
    page_size: 50,
  };
  const page: AdminEventSubscriptionPage = {
    ...pageOf([SUBSCRIPTION_ROW, ORPHAN_SUBSCRIPTION_ROW]),
    orphan_count: 3,
  };
  const html = renderEventsPage( {
    initialEntries: [
      "/admin-v2/events?tab=subscriptions&event_type=market.news_flash&has_budget=1",
    ],
    queries: [[qk.subscriptions.list(apiQuery), query(page)]],
  });
  assert.match(html, /data-slot="subscriptions-tab"/);
  assert.match(html, /订阅列表/);
  assert.match(html, /订阅 2 条/);
  assert.match(html, /另有 3 条已删除 agent 的订阅（默认排除）/);
  assert.match(html, /研究 Agent/);
  assert.match(html, /market\.\*|market全部事件/);
  assert.match(html, /aria-label="按事件类型反查订阅者"/);
  assert.match(html, /aria-label="搜索事件类型"/);
  assert.match(html, /aria-label="清除事件类型筛选"/);
  assert.match(html, /aria-pressed="true"[^>]*>有预算|有预算/);
  assert.match(html, /含已删除 agent/);
  assert.match(html, /已删除/);
  assert.match(html, /aria-label="查看 研究 Agent 的订阅详情"/);
  assert.match(html, /aria-label="查看 已删除 Agent 22222222-2222-4222-8222-222222222222 的订阅详情"/);
  assert.equal(
    EVENT_TYPE_FILTER_OPTIONS.some((option) => option.value === "market.news_flash"),
    true,
  );
  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("SubscriptionsTab：空态文案区分「还没配置」与「这组条件没有」", () => {
  const empty = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=subscriptions"],
    queries: [
      [
        qk.subscriptions.list({
          event_type: undefined,
          has_budget: undefined,
          include_orphans: undefined,
          page: 1,
          page_size: 50,
        }),
        query({ ...pageOf([]), orphan_count: 0 }),
      ],
    ],
  });
  assert.match(empty, /还没有任何 agent 配置订阅/);
  assert.doesNotMatch(empty, /清除筛选/);

  const filtered = renderEventsPage( {
    initialEntries: ["/admin-v2/events?tab=subscriptions&event_type=market.news_flash"],
    queries: [
      [
        qk.subscriptions.list({
          event_type: "market.news_flash",
          has_budget: undefined,
          include_orphans: undefined,
          page: 1,
          page_size: 50,
        }),
        query({ ...pageOf([]), orphan_count: 0 }),
      ],
    ],
  });
  assert.match(filtered, /没有 agent 订阅这组条件/);
  assert.match(filtered, /清除筛选/);
});

test("SubscriptionDetailSheet：覆盖事件类型、预算条件、最近唤醒", () => {
  const detail: AdminEventSubscriptionDetail = {
    ...SUBSCRIPTION_ROW,
    matched_event_types: ["market.*", "risk.circuit_breaker"],
    recent_wakes: [WAKE_ROW],
  };
  const html = renderSsr(
    createElement(SubscriptionDetailSheet, {
      agentId: AGENT_ID,
      onOpenChange: () => {},
    }),
    {
      router: false,
      queries: [[qk.subscriptions.detail(AGENT_ID), query(detail)]],
    },
  );
  assert.match(html, /研究 Agent/);
  assert.match(html, /订阅策略与最近唤醒/);
  assert.match(html, /覆盖 2 个事件类型/);
  assert.match(html, /预算与条件/);
  assert.match(html, /合并窗口 1.5 秒/);
  assert.match(html, /静默时段 22:00–07:00/);
  assert.match(html, /最近唤醒/);
  assert.match(html, /#501/);
  assert.match(html, /已投递/);
  assert.match(html, /最近唤醒/);
  assertButtonsAccessible(html);
});

test("EventsPage：只读管理员（event:stream:read）看不到手动发事件与死信写入口", () => {
  const request = buildEventsRequest({}, 1);
  const eventsHtml = renderSsr(createElement(EventsPage), {
    initialEntries: ["/admin-v2/events?tab=events"],
    queries: [
      [["admin", "me"], query(READ_ONLY_ME)],
      [qk.events.list(request.listKey), query(eventsPage([EVENT_ROW]))],
    ],
  });
  assert.match(eventsHtml, /事件管理/);
  assert.match(eventsHtml, /资讯快讯/);
  assert.doesNotMatch(eventsHtml, /手动发事件/);

  const dlqHtml = renderSsr(createElement(EventsPage), {
    initialEntries: ["/admin-v2/events?tab=dlq"],
    queries: [
      [["admin", "me"], query(READ_ONLY_ME)],
      [
        qk.dlq.list({ page: 1, pageSize: 50 }),
        query({ ...pageOf([DEAD_LETTER_ROW]), page: 1 }),
      ],
    ],
  });
  assert.match(dlqHtml, /资讯快讯/);
  assert.doesNotMatch(dlqHtml, /重投死信/);
  assert.doesNotMatch(dlqHtml, /丢弃死信/);
  assert.doesNotMatch(dlqHtml, />重投</);
  assert.doesNotMatch(dlqHtml, />丢弃</);
});

test("EventsPage：仅 event:stream:replay 可见手动发事件；死信写仍需 event:dlq:write", () => {
  const request = buildEventsRequest({}, 1);
  const eventsHtml = renderSsr(createElement(EventsPage), {
    initialEntries: ["/admin-v2/events?tab=events"],
    queries: [
      [["admin", "me"], query(REPLAY_ONLY_ME)],
      [qk.events.list(request.listKey), query(eventsPage([EVENT_ROW]))],
    ],
  });
  assert.match(eventsHtml, /手动发事件/);

  const dlqHtml = renderSsr(createElement(EventsPage), {
    initialEntries: ["/admin-v2/events?tab=dlq"],
    queries: [
      [["admin", "me"], query(REPLAY_ONLY_ME)],
      [
        qk.dlq.list({ page: 1, pageSize: 50 }),
        query({ ...pageOf([DEAD_LETTER_ROW]), page: 1 }),
      ],
    ],
  });
  assert.doesNotMatch(dlqHtml, /重投死信/);
  assert.doesNotMatch(dlqHtml, /丢弃死信/);
});

test("EventDetailSheet：canReplay=false 时不渲染重放入口", () => {
  const detail: AdminEventDetail = {
    event: EVENT_ROW,
    wakes: [WAKE_ROW],
    delivery: EVENT_ROW.delivery,
  };
  const delivery: AdminEventDeliveryDetail = {
    event: EVENT_ROW,
    rows: [DELIVERY_ROW],
    summary: { candidates: 2, delivered: 1, skipped: 0, failed: 1, no_wake: 0 },
  };
  const html = renderSsr(
    createElement(EventDetailSheet, {
      eventId: 42,
      canReplay: false,
      onOpenChange: () => {},
      onInspectSubscribers: () => {},
    }),
    {
      router: false,
      queries: [
        [qk.events.detail(42), query(detail)],
        [qk.events.deliveries(42), query(delivery)],
      ],
    },
  );
  assert.match(html, /事件 #42/);
  assert.match(html, /原始 JSON/);
  assert.doesNotMatch(html, /重放事件/);
  assert.doesNotMatch(html, />重放</);
});

test("EventDetailSheet：详情三段（摘要/投递明细/原始 JSON）+ 重放入口", () => {
  const detail: AdminEventDetail = {
    event: EVENT_ROW,
    wakes: [WAKE_ROW],
    delivery: EVENT_ROW.delivery,
  };
  const delivery: AdminEventDeliveryDetail = {
    event: EVENT_ROW,
    rows: [DELIVERY_ROW],
    summary: { candidates: 2, delivered: 1, skipped: 0, failed: 1, no_wake: 0 },
  };
  const html = renderSsr(
    createElement(EventDetailSheet, {
      eventId: 42,
      onOpenChange: () => {},
      onInspectSubscribers: () => {},
    }),
    {
      router: false,
      queries: [
        [qk.events.detail(42), query(detail)],
        [qk.events.deliveries(42), query(delivery)],
      ],
    },
  );
  assert.match(html, /事件 #42/);
  assert.match(html, /资讯快讯 · market.news_flash/);
  assert.match(html, /摘要/);
  assert.match(html, /投递明细/);
  assert.match(html, /原始 JSON/);
  assert.match(html, /候选 2 · 已收尾 1 · 跳过 0 · 死信 1 · 无记录 0/);
  assert.match(html, /研究 Agent/);
  assert.match(html, /命中 market\.\*/);
  assert.match(html, /静默时段 · 30s/);
  assert.match(html, /已投递 · 唤醒 #501 · 尝试 1 次/);
  assert.match(html, /#77 · 成功 · 做了事 · 2s · 1500 tk/);
  assert.match(html, /日记 · 今日复盘/);
  assert.match(html, /做了事 · 已记录快讯/);
  assert.match(html, /&quot;news:42&quot;/);
  assert.match(html, /重放事件/);
  assert.match(html, /看谁订阅了这个类型/);
  assertButtonsAccessible(html);
});

test("EventDetailSheet：没有唤醒行时给空态 + 看订阅者；详情查询失败给 ErrorState", () => {
  const detail: AdminEventDetail = {
    event: EVENT_ROW,
    wakes: [],
    delivery: EVENT_ROW.delivery,
  };
  const delivery: AdminEventDeliveryDetail = {
    event: EVENT_ROW,
    rows: [],
    summary: { candidates: 0, delivered: 0, skipped: 0, failed: 0, no_wake: 0 },
  };
  const empty = renderSsr(
    createElement(EventDetailSheet, {
      eventId: 42,
      onOpenChange: () => {},
      onInspectSubscribers: () => {},
    }),
    {
      router: false,
      queries: [
        [qk.events.detail(42), query(detail)],
        [qk.events.deliveries(42), query(delivery)],
      ],
    },
  );
  assert.match(empty, /这条事件没有叫醒任何 agent/);
  assert.match(empty, /看谁订阅了这个类型/);
  assert.match(empty, /候选 0 · 已收尾 0 · 跳过 0 · 死信 0 · 无记录 0/);

  const failed = renderSsr(
    createElement(EventDetailSheet, {
      eventId: 42,
      onOpenChange: () => {},
      onInspectSubscribers: () => {},
    }),
    {
      router: false,
      queries: [
        [
          qk.events.detail(42),
          query(undefined, {
            data: undefined,
            error: Object.assign(new Error("找不到事件"), { status: 404 }),
            status: "error",
            isError: true,
            isSuccess: false,
            isLoading: false,
          }),
        ],
        [qk.events.deliveries(42), query(delivery)],
      ],
    },
  );
  assert.match(failed, /data-slot="error-state"/);
  assert.match(failed, /找不到对应的记录，可能已经被删除/);
  assert.match(failed, /重试/);
});

test("PublishEventSheet：手动发事件表单字段、级别开关与默认类型", () => {
  const html = renderSsr(
    createElement(PublishEventSheet, { open: true, onOpenChange: () => {} }),
    { router: false, queries: [] },
  );
  assert.match(html, /手动发事件/);
  assert.match(html, /事件类型/);
  assert.match(html, /id="publish-event-type"/);
  assert.match(html, /value="human\.directive"/);
  assert.match(html, /id="publish-event-types"/);
  assert.match(html, /id="publish-dedupe"/);
  assert.match(html, /id="publish-subject-type"/);
  assert.match(html, /id="publish-subject-id"/);
  assert.match(html, /id="publish-payload"/);
  assert.match(html, /aria-label="级别"/);
  assert.match(html, /aria-pressed="true"[^>]*>P0 紧急|P0 紧急/);
  assert.match(html, /aria-pressed="false"[^>]*>P1 重要|P1 重要/);
  assert.match(html, />预览</);
  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("parsePayloadError：payload 必须是 JSON 对象", () => {
  assert.equal(parsePayloadError(""), null);
  assert.equal(parsePayloadError("{}"), null);
  assert.equal(parsePayloadError('{"note":"ok"}'), null);
  assert.equal(parsePayloadError("[]"), "payload 必须是 JSON 对象");
  assert.equal(parsePayloadError("null"), "payload 必须是 JSON 对象");
  assert.equal(parsePayloadError("123"), "payload 必须是 JSON 对象");
  assert.equal(parsePayloadError('"text"'), "payload 必须是 JSON 对象");
  assert.equal(parsePayloadError("{bad"), "payload 不是合法 JSON");
});
