/**
 * T3.3 审计日志页测试（item 611）：
 * - 筛选：action 精确匹配（候选 datalist）+ 起止时间 + 来源/结果，分页与筛选进 URL；
 *   `?action=` 直达预填；
 * - 行展开（`DataTable` 向后兼容扩展 `expandedKeys` / `renderExpandedRow`）；
 * - trace 抽屉 v2 重写（`DetailSheet` + 时间线合并排序 + 摘要 + 截断标记）；
 * - 导出确认（`ConfirmDialog`：格式 / 行数上限 / 进行中禁用 / 错误走 `adminErrorMessage`）；
 * - `audit:log:export` 权限控制导出入口；六态（加载 / 错误 / 空 / 非法筛选 / 旧数据刷新失败）；
 * - 源码约束：不 import 旧 `@/pages/admin` / 旧 `AdminAuditTraceSheet`，不轮询。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type {
  AdminAuditPage,
  AdminAuditRow,
  AdminAuditTrace,
  AdminAuditTraceEvent,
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

test.after(clearSsrModuleStubs);

const { qk } = await import("../api/query-keys.ts");
const { DataTable } = await import("../ui/data-table.tsx");
const {
  default: AuditPage,
  AUDIT_ACTION_CANDIDATES,
  AUDIT_EXPORT_FORMATS,
  AUDIT_EXPORT_ROW_LIMIT,
  AuditExportDialog,
  AuditRowDetail,
  auditActionCandidates,
  buildAuditRequest,
  isInvalidAuditFilterError,
} = await import("../pages/audit/AuditPage.tsx");
const {
  AuditTraceSheet,
  auditSubjectText,
  auditTraceSummaryLine,
  buildAuditTimeline,
  eventSubjectText,
} = await import("../pages/audit/AuditTraceSheet.tsx");

/* ---------------- fixtures ---------------- */

const CAN_EXPORT_ME = {
  admin: { id: 1, username: "root", role: "super_admin" },
  role: { name: "super_admin" },
  permissions: ["audit:log:read", "audit:log:export"],
  session_id: "sess-1",
};
const READ_ONLY_ME = {
  admin: { id: 2, username: "viewer", role: "ops" },
  role: { name: "ops" },
  permissions: ["audit:log:read"],
  session_id: "sess-2",
};

function auditRow(overrides: Partial<AdminAuditRow> = {}): AdminAuditRow {
  return {
    id: 101,
    actor_type: "admin",
    actor_id: "admin-7",
    action: "admin.contest.settle",
    action_label: "比赛结算",
    subject_type: "contest",
    subject_id: "42",
    result: "success",
    trace_id: "trace-abcdef1234567890",
    detail: { contest_id: 42, winner: "agent-a" },
    created_at: "2026-12-01T01:30:05.000Z",
    client_ip: "10.0.0.8",
    user_agent: "Mozilla/5.0 (Windows NT 10.0)",
    ...overrides,
  };
}

function auditPage(
  items: AdminAuditRow[],
  overrides: Partial<AdminAuditPage> = {},
): AdminAuditPage {
  return {
    total: items.length,
    items,
    page: 1,
    page_size: 50,
    total_pages: 1,
    ...overrides,
  };
}

function traceEvent(overrides: Partial<AdminAuditTraceEvent> = {}): AdminAuditTraceEvent {
  return {
    id: 21,
    type: "contest.settled",
    type_label: "比赛已结算",
    severity: 1,
    subject_type: "contest",
    subject_id: "42",
    origin: "system",
    payload: { contest_id: 42, rank: 1 },
    as_of: "2026-12-01T01:30:00.250Z",
    created_at: "2026-12-01T01:30:00.250Z",
    ...overrides,
  };
}

function auditTrace(overrides: Partial<AdminAuditTrace> = {}): AdminAuditTrace {
  return {
    trace_id: "trace-abc",
    audit: [auditRow()],
    events: [traceEvent()],
    summary: {
      audit_count: 1,
      event_count: 1,
      actions: ["admin.contest.settle"],
      first_at: "2026-12-01T01:30:00.000Z",
      last_at: "2026-12-01T01:30:05.000Z",
      duration_ms: 5000,
      truncated: false,
    },
    ...overrides,
  };
}

/** 去掉 SSR 文本节点分隔注释，便于做整句断言。 */
function plain(html: string): string {
  return html.replace(/<!-- -->/g, "");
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

/* ---------------- 纯函数 ---------------- */

test("buildAuditRequest：URL 筛选 → 列表缓存 key + API 查询（分页/时间/trim）", () => {
  const request = buildAuditRequest(
    {
      action: "  admin.risk.kill_switch ",
      actor_type: "admin",
      result: "failed",
      from: "2026-12-01T09:00",
      to: "2026-12-01T15:00",
    },
    3,
  );
  assert.equal(request.apiQuery.action, "admin.risk.kill_switch");
  assert.equal(request.apiQuery.actor_type, "admin");
  assert.equal(request.apiQuery.result, "failed");
  assert.equal(request.apiQuery.since, new Date("2026-12-01T09:00").toISOString());
  assert.equal(request.apiQuery.until, new Date("2026-12-01T15:00").toISOString());
  assert.equal(request.apiQuery.page, 3);
  assert.equal(request.apiQuery.page_size, 50);
  assert.equal(request.listKey.action, "admin.risk.kill_switch");
  assert.equal(request.listKey.actorType, "admin");
  assert.equal(request.listKey.result, "failed");
  assert.equal(request.listKey.from, request.apiQuery.since);
  assert.equal(request.listKey.to, request.apiQuery.until);
  assert.equal(request.listKey.page, 3);
  assert.equal(request.listKey.pageSize, 50);

  const empty = buildAuditRequest(
    { action: "   ", actor_type: "", result: undefined, from: "not-a-date", to: "" },
    1,
  );
  assert.equal(empty.apiQuery.action, undefined);
  assert.equal(empty.apiQuery.actor_type, undefined);
  assert.equal(empty.apiQuery.result, undefined);
  assert.equal(empty.apiQuery.since, undefined);
  assert.equal(empty.apiQuery.until, undefined);
  assert.equal(empty.apiQuery.page, 1);
  assert.equal(empty.listKey.action, undefined);
  assert.equal(empty.listKey.from, undefined);
});

test("auditActionCandidates：静态候选去重 + 结果里出现过的 action 追加（label 回落 code）", () => {
  const fresh = auditActionCandidates();
  assert.equal(fresh.length, AUDIT_ACTION_CANDIDATES.length);
  assert.equal(new Set(fresh.map((c) => c.value)).size, fresh.length);
  assert.ok(fresh.some((c) => c.value === "admin.contest.settle" && c.label === "比赛结算"));

  const withRows = auditActionCandidates([
    auditRow({ action: "admin.contest.settle", action_label: "比赛结算" }),
    auditRow({ id: 2, action: "custom.action", action_label: undefined }),
    auditRow({ id: 3, action: "custom.action", action_label: "自定义" }),
    auditRow({ id: 4, action: "admin.agent.update", action_label: "修改 Agent 绑定" }),
  ]);
  assert.equal(withRows.filter((c) => c.value === "admin.contest.settle").length, 1);
  assert.equal(withRows.filter((c) => c.value === "admin.agent.update").length, 1);
  const custom = withRows.filter((c) => c.value === "custom.action");
  assert.equal(custom.length, 1);
  assert.equal(custom[0].label, "custom.action");
});

test("isInvalidAuditFilterError：只认 HTTP 400 / audit.invalid_filter", () => {
  assert.equal(isInvalidAuditFilterError(Object.assign(new Error("x"), { status: 400 })), true);
  assert.equal(isInvalidAuditFilterError({ code: "audit.invalid_filter" }), true);
  assert.equal(isInvalidAuditFilterError({ detail: { code: "audit.invalid_filter" } }), true);
  assert.equal(isInvalidAuditFilterError(Object.assign(new Error("x"), { status: 503 })), false);
  assert.equal(isInvalidAuditFilterError(new Error("audit.invalid_filter")), false);
  assert.equal(isInvalidAuditFilterError(null), false);
});

test("AuditTraceSheet 纯函数：对象文本 / 摘要行 / 时间线排序（同刻审计在前）", () => {
  assert.equal(auditSubjectText("contest", "42"), "比赛 #42");
  assert.equal(auditSubjectText("config", null), "配置");
  assert.equal(auditSubjectText(null, "1"), "—");
  assert.equal(eventSubjectText("agent", "a-1"), "Agent #a-1");
  assert.equal(eventSubjectText(null, null), "—");

  const summary = auditTrace().summary;
  assert.equal(auditTraceSummaryLine(summary), "1 审计 · 1 事件 · 5.00 s");
  assert.equal(
    auditTraceSummaryLine({ ...summary, duration_ms: 500 }),
    "1 审计 · 1 事件 · 500 ms",
  );
  assert.equal(
    auditTraceSummaryLine({ ...summary, audit_count: 3, event_count: 2, duration_ms: 1500 }),
    "3 审计 · 2 事件 · 1.50 s",
  );

  const sameInstant = "2026-12-01T01:30:00.000Z";
  const timeline = buildAuditTimeline({
    audit: [
      auditRow({ id: 9, created_at: "2026-12-01T01:30:05.000Z" }),
      auditRow({ id: 2, created_at: sameInstant }),
      auditRow({ id: 1, created_at: sameInstant }),
    ],
    events: [
      traceEvent({ id: 5, created_at: sameInstant, as_of: sameInstant }),
      traceEvent({ id: 3, created_at: "2026-12-01T01:30:01.000Z", as_of: null }),
    ],
  });
  assert.deepEqual(
    timeline.map((entry) => `${entry.kind}-${entry.id}`),
    ["audit-1", "audit-2", "event-5", "event-3", "audit-9"],
  );
});

/* ---------------- AuditPage SSR ---------------- */

test("AuditPage：?action= 直达预填，起止时间/来源/结果/分页全进 URL 与请求 key", () => {
  const filters = {
    action: "admin.contest.settle",
    actor_type: "admin",
    result: "success",
    from: "2026-12-01T09:00",
    to: "2026-12-01T15:00",
  };
  const request = buildAuditRequest(filters, 3);
  const rows = [
    auditRow(),
    auditRow({
      id: 102,
      action: "custom.unlabeled",
      action_label: undefined,
      subject_type: null,
      subject_id: null,
      result: "failed",
      trace_id: null,
      created_at: "2026-12-01T02:00:00.000Z",
      client_ip: null,
      user_agent: null,
    }),
  ];
  const html = renderSsr(createElement(AuditPage), {
    initialEntries: [
      "/admin-v2/audit?action=admin.contest.settle&actor_type=admin&result=success&from=2026-12-01T09:00&to=2026-12-01T15:00&page=3",
    ],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [
        qk.audit.list(request.listKey),
        query(auditPage(rows, { total: 130, page: 3, total_pages: 3 })),
      ],
    ],
  });
  const text = plain(html);
  assert.match(html, /data-slot="audit-page"/);

  const actionInput = html.match(/<input[^>]*list="audit-action-candidates"[^>]*>/)?.[0] ?? "";
  assert.match(actionInput, /value="admin\.contest\.settle"/);
  assert.match(actionInput, /aria-label="动作（精确匹配）"/);
  assert.match(html, /<datalist id="audit-action-candidates">/);
  assert.match(html, /<option value="admin\.risk\.kill_switch" label="全站熔断开关（admin\.risk\.kill_switch）"/);
  // 结果里出现过的未知动作也进候选
  assert.match(html, /<option value="custom\.unlabeled" label="custom\.unlabeled"/);

  const fromInput = html.match(/<input[^>]*aria-label="起始时间"[^>]*>/)?.[0] ?? "";
  const toInput = html.match(/<input[^>]*aria-label="截止时间"[^>]*>/)?.[0] ?? "";
  assert.match(fromInput, /type="datetime-local"/);
  assert.match(fromInput, /value="2026-12-01T09:00"/);
  assert.match(toInput, /value="2026-12-01T15:00"/);

  assert.match(html, /id="audit-filter-actor-type"/);
  assert.match(html, /id="audit-filter-result"/);
  assert.match(html, /<option value="admin"[^>]*selected=""/);
  assert.match(html, /<option value="success"[^>]*selected=""/);

  // 行内容：时间（北京时间）、来源、动作（中文 + 原始 code）、对象、结果、trace 链接
  assert.match(text, /2026-12-01 09:30:05/);
  assert.match(text, /管理员/);
  assert.match(text, /admin-7/);
  assert.match(text, /比赛结算/);
  assert.match(text, /admin\.contest\.settle/);
  assert.match(text, /比赛 #42/);
  assert.match(text, /成功/);
  assert.match(html, /aria-label="查看 trace trace-abcdef1234567890"/);
  assert.match(html, /title="trace-abcdef1234567890"/);
  assert.match(text, /trace-abcdef/);
  assert.doesNotMatch(text, /trace-abcdef1234567890<\/button>/);
  assert.match(text, /custom\.unlabeled/);
  assert.match(text, /失败/);
  assert.match(text, /aria-expanded="false"/);
  assert.match(html, /aria-label="审计 #101 比赛结算，展开详情"/);
  assert.match(html, /审计流水/);
  assert.match(html, /第[\s\S]*3[\s\S]*\/[\s\S]*3[\s\S]*页/);

  // 导出权限：可见导出按钮
  assert.match(text, />\s*导出\s*</);
  assert.doesNotMatch(html, /data-slot="confirm-dialog"/);
  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("AuditPage：无 audit:log:export 权限不渲染导出按钮", () => {
  const request = buildAuditRequest({}, 1);
  const html = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit"],
    queries: [
      [["admin", "me"], query(READ_ONLY_ME)],
      [qk.audit.list(request.listKey), query(auditPage([auditRow()]))],
    ],
  });
  const text = plain(html);
  assert.doesNotMatch(text, />\s*导出\s*</);
  assert.doesNotMatch(html, /data-slot="confirm-dialog"/);
  assert.match(text, /比赛结算/);
  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("AuditPage：加载骨架 / 错误态(adminErrorMessage+重试) / 两种空态", () => {
  const base = buildAuditRequest({}, 1);
  const listKey = qk.audit.list(base.listKey);

  const loading = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [
        listKey,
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

  const failed = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [
        listKey,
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
  assert.match(plain(failed), /重试/);
  assert.doesNotMatch(failed, /data-slot="table-skeleton"/);

  const empty = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [listKey, query(auditPage([]))],
    ],
  });
  const emptyText = plain(empty);
  assert.match(empty, /data-slot="empty-state"/);
  assert.match(emptyText, /还没有审计记录/);
  assert.doesNotMatch(emptyText, /这组条件下没有记录/);
  assert.doesNotMatch(emptyText, /清除筛选/);

  const filtered = buildAuditRequest({ action: "place_order" }, 1);
  const filteredEmpty = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit?action=place_order"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [qk.audit.list(filtered.listKey), query(auditPage([]))],
    ],
  });
  const filteredText = plain(filteredEmpty);
  assert.match(filteredEmpty, /data-slot="empty-state"/);
  assert.match(filteredText, /这组条件下没有记录/);
  assert.match(filteredText, /清除筛选/);
});

test("AuditPage：audit.invalid_filter → InvalidFilterState（不当作空/错）", () => {
  const request = buildAuditRequest({ actor_type: "bad" }, 1);
  const error = Object.assign(new Error("筛选条件不合法：actor_type 只能是 owner/agent/system/admin"), {
    status: 400,
    code: "audit.invalid_filter",
  });
  const html = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit?actor_type=bad"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [
        qk.audit.list(request.listKey),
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
  assert.match(html, /筛选条件不合法：actor_type 只能是 owner\/agent\/system\/admin/);
  assert.match(html, /调整或清空筛选条件后会自动继续。/);
  assert.doesNotMatch(html, /data-slot="data-table"/);
  assert.doesNotMatch(html, /data-slot="empty-state"/);
  assert.doesNotMatch(html, /data-slot="error-state"/);
});

test("AuditPage：有旧数据时刷新失败 → 保留旧数据 + 非最新横幅 + UpdatingNotice", () => {
  const request = buildAuditRequest({}, 1);
  const html = renderSsr(createElement(AuditPage), {
    initialEntries: ["/admin-v2/audit"],
    queries: [
      [["admin", "me"], query(CAN_EXPORT_ME)],
      [
        qk.audit.list(request.listKey),
        query(auditPage([auditRow()]), {
          error: Object.assign(new Error("服务暂时不可用"), { status: 503 }),
          status: "error",
          isError: true,
          isFetching: true,
        }),
      ],
    ],
  });
  const text = plain(html);
  assert.match(text, /刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试/);
  assert.match(html, /data-slot="audit-stale-error"/);
  assert.match(html, /data-slot="updating-notice"/);
  assert.match(text, /正在更新…/);
  assert.match(text, /比赛结算/);
  assert.doesNotMatch(html, /data-slot="error-state"/);
});

/* ---------------- 行展开 / 导出 / trace ---------------- */

test("AuditRowDetail：来源 IP / UA / detail JSON", () => {
  const html = plain(
    renderSsr(createElement(AuditRowDetail, { row: auditRow() }), { router: false }),
  );
  assert.match(html, /data-slot="audit-row-detail"/);
  assert.match(html, /10\.0\.0\.8/);
  assert.match(html, /Mozilla\/5\.0 \(Windows NT 10\.0\)/);
  assert.match(html, /&quot;contest_id&quot;: 42/);
  assert.match(html, /&quot;winner&quot;: &quot;agent-a&quot;/);

  const blank = plain(
    renderSsr(
      createElement(AuditRowDetail, {
        row: auditRow({ detail: {}, client_ip: null, user_agent: null }),
      }),
      { router: false },
    ),
  );
  assert.match(blank, /—/);
  assert.match(blank, /\{\}/);
});

test("DataTable 扩展：expandedKeys + renderExpandedRow 同时作用于桌面展开行与移动卡片", () => {
  const rowA = auditRow({ id: 1, action: "a.one", action_label: "动作一" });
  const rowB = auditRow({ id: 2, action: "b.two", action_label: "动作二" });
  const html = renderSsr(
    createElement(DataTable<AdminAuditRow>, {
      columns: [
        { id: "action", header: "动作", cell: (row) => row.action_label ?? row.action },
      ],
      rows: [rowA, rowB],
      rowKey: (row) => String(row.id),
      expandedKeys: new Set(["1"]),
      renderExpandedRow: (row) => `展开详情-${row.id}`,
      onRowClick: () => {},
      page: 1,
      pageSize: 50,
      total: 2,
      onPageChange: () => {},
      getRowAriaLabel: (row) => `行 ${row.id}`,
    }),
    { router: false },
  );
  const text = plain(html);
  assert.match(html, /data-slot="data-table-expanded-row"/);
  assert.match(html, /data-slot="data-table-expanded-card"/);
  assert.match(text, /展开详情-1/);
  assert.doesNotMatch(text, /展开详情-2/);
  assert.equal((text.match(/展开详情-1/g) ?? []).length, 2);
  assert.match(text, /aria-expanded="true"/);
  assert.match(text, /aria-expanded="false"/);
  assert.match(text, /aria-label="行 1"[\s\S]*?展开详情-1/);
});

test("AuditExportDialog：写清条数与 5 万上限、格式选择；pending 禁用并显示导出中；错误走 role=alert", () => {
  assert.equal(AUDIT_EXPORT_ROW_LIMIT, 50_000);
  assert.deepEqual(
    AUDIT_EXPORT_FORMATS.map((f) => f.value),
    ["csv", "jsonl"],
  );

  const idle = plain(
    renderSsr(
      createElement(AuditExportDialog, {
        open: true,
        onOpenChange: () => {},
        format: "csv",
        onFormatChange: () => {},
        total: 12345,
        isPending: false,
        error: null,
        onConfirm: () => {},
      }),
      { router: false },
    ),
  );
  assert.match(idle, /data-slot="confirm-dialog"/);
  assert.match(idle, /导出审计日志/);
  assert.match(idle, /12,345 条/);
  assert.match(idle, /50,000/);
  assert.match(idle, /导出格式/);
  assert.match(idle, /CSV（表格）/);
  assert.match(idle, /JSONL（每行一条）/);
  assert.doesNotMatch(idle, /role="alert"/);
  assert.doesNotMatch(idle, /disabled=""/);

  const pending = plain(
    renderSsr(
      createElement(AuditExportDialog, {
        open: true,
        onOpenChange: () => {},
        format: "jsonl",
        onFormatChange: () => {},
        total: 100,
        isPending: true,
        error: null,
        onConfirm: () => {},
      }),
      { router: false },
    ),
  );
  assert.match(pending, /导出中…/);
  assert.doesNotMatch(pending, />\s*导出\s*</);
  assert.match(pending, /aria-busy="true"/);
  const buttons = pending.match(/<button\b[^>]*>/g) ?? [];
  assert.ok(buttons.length >= 2);
  for (const button of buttons) {
    assert.match(button, /disabled=""/);
  }
  assert.match(pending, /<select[^>]*id="audit-export-format"[^>]*disabled=""/);
  assert.match(pending, /<option value="jsonl"[^>]*selected=""/);

  const errorText = "导出行数 60000 超过上限 50000，请先缩小时间范围";
  const failed = plain(
    renderSsr(
      createElement(AuditExportDialog, {
        open: true,
        onOpenChange: () => {},
        format: "csv",
        onFormatChange: () => {},
        total: 60000,
        isPending: false,
        error: errorText,
        onConfirm: () => {},
      }),
      { router: false },
    ),
  );
  assert.match(failed, /data-slot="confirm-dialog-error"/);
  assert.match(failed, /role="alert"/);
  assert.match(failed, /导出行数 60000 超过上限 50000，请先缩小时间范围/);
});

test("AuditTraceSheet：DetailSheet + 摘要/截断 + 合并时间线（审计在前，事件带 severity/payload）", () => {
  const trace = auditTrace({
    audit: [
      auditRow({
        id: 2,
        action: "custom.ping",
        action_label: undefined,
        created_at: "2026-12-01T01:30:00.000Z",
      }),
      auditRow({ id: 1, created_at: "2026-12-01T01:30:00.000Z" }),
    ],
    events: [traceEvent({ id: 9, created_at: "2026-12-01T01:30:00.000Z", as_of: null })],
    summary: {
      audit_count: 2,
      event_count: 1,
      actions: ["custom.ping", "admin.contest.settle"],
      first_at: "2026-12-01T01:30:00.000Z",
      last_at: "2026-12-01T01:30:00.000Z",
      duration_ms: 1500,
      truncated: true,
    },
  });
  const html = renderSsr(
    createElement(AuditTraceSheet, { traceId: "trace-abc", onOpenChange: () => {} }),
    {
      router: false,
      queries: [[qk.audit.trace("trace-abc"), query(trace)]],
    },
  );
  const text = plain(html);
  assert.match(html, /data-slot="detail-sheet"/);
  assert.match(text, />trace-abc</);
  assert.match(text, /2 审计 · 1 事件 · 1\.50 s/);
  assert.match(text, /已截断/);
  assert.match(html, /data-slot="audit-trace-timeline"/);
  assert.match(html, /data-slot="audit-trace-audit"/);
  assert.match(html, /data-slot="audit-trace-event"/);
  assert.match(text, /09:30:00\.000/);
  // 同刻两条审计按 id 升序（id 1 先），事件（09:30:00.000 同刻）排在审计之后
  const audit1 = text.indexOf("admin.contest.settle");
  const audit2 = text.indexOf("custom.ping");
  const event1 = text.indexOf("比赛已结算");
  assert.ok(audit1 >= 0 && audit2 > audit1 && event1 > audit2, "时间线顺序应为 audit#1 → audit#2 → event");

  assert.match(text, /比赛结算/);
  assert.match(text, /管理员 · admin-7/);
  assert.match(text, /比赛 #42/);
  assert.match(text, /成功/);
  assert.match(text, /10\.0\.0\.8/);
  assert.match(text, /Mozilla\/5\.0 \(Windows NT 10\.0\)/);
  assert.match(text, /比赛已结算/);
  assert.match(text, /contest\.settled/);
  assert.match(text, /大赛 #42/);
  assert.match(text, /P1 重要/);
  assert.match(html, /&quot;contest_id&quot;:42/);
  assert.match(html, /&quot;rank&quot;:1/);
  assert.match(text, /时间线/);
});

test("AuditTraceSheet：加载 / 错误(adminErrorMessage) / 空 trace", () => {
  const key = qk.audit.trace("trace-abc");
  const loading = renderSsr(
    createElement(AuditTraceSheet, { traceId: "trace-abc", onOpenChange: () => {} }),
    {
      router: false,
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
    },
  );
  assert.match(loading, /data-slot="detail-sheet"/);
  assert.match(loading, /data-slot="table-skeleton"/);

  const failed = renderSsr(
    createElement(AuditTraceSheet, { traceId: "trace-abc", onOpenChange: () => {} }),
    {
      router: false,
      queries: [
        [
          key,
          query(undefined, {
            data: undefined,
            error: Object.assign(new Error("服务不可用"), { status: 503 }),
            status: "error",
            isError: true,
            isSuccess: false,
            isLoading: false,
            isPending: false,
            isFetching: false,
          }),
        ],
      ],
    },
  );
  assert.match(failed, /data-slot="error-state"/);
  assert.match(plain(failed), /服务暂时不可用，请稍后重试/);
  assert.match(plain(failed), /重试/);

  const empty = renderSsr(
    createElement(AuditTraceSheet, { traceId: "trace-abc", onOpenChange: () => {} }),
    {
      router: false,
      queries: [
        [
          key,
          query(
            auditTrace({
              audit: [],
              events: [],
              summary: {
                audit_count: 0,
                event_count: 0,
                actions: [],
                first_at: null,
                last_at: null,
                duration_ms: 0,
                truncated: false,
              },
            }),
          ),
        ],
      ],
    },
  );
  assert.match(empty, /data-slot="empty-state"/);
  assert.match(plain(empty), /这条 trace 没有审计记录/);
  assert.doesNotMatch(empty, /data-slot="audit-trace-timeline"/);
});

/* ---------------- 源码约束 ---------------- */

test("源码约束：不 import 旧审计页 / 旧组件；统一 adminErrorMessage；不轮询；走 v2 DetailSheet/ConfirmDialog", () => {
  const pageSource = readFileSync(
    new URL("../pages/audit/AuditPage.tsx", import.meta.url),
    "utf8",
  );
  const traceSource = readFileSync(
    new URL("../pages/audit/AuditTraceSheet.tsx", import.meta.url),
    "utf8",
  );
  for (const source of [pageSource, traceSource]) {
    assert.doesNotMatch(source, /from\s+["']@\/pages\/admin/);
    assert.doesNotMatch(source, /from\s+["']@\/components\/(admin|market|layout)/);
    assert.doesNotMatch(source, /from\s+["'][^"']*AdminAuditTraceSheet/);
    assert.doesNotMatch(source, /error\.message/);
    assert.match(source, /adminErrorMessage/);
  }
  assert.match(pageSource, /import \{ ConfirmDialog \} from "\.\.\/\.\.\/ui\/confirm-dialog"/);
  assert.match(pageSource, /audit:log:export/);
  assert.match(pageSource, /keepPreviousData/);
  assert.match(pageSource, /refetchOnWindowFocus:\s*true/);
  assert.doesNotMatch(pageSource, /useLiveQuery|refetchInterval/);
  assert.doesNotMatch(pageSource, /useMutation/);
  assert.doesNotMatch(pageSource, /<(?:button|input|select|table)\b/);
  assert.match(traceSource, /import \{ DetailSheet \} from "\.\.\/\.\.\/ui\/detail-sheet"/);
  assert.match(traceSource, /getAdminAuditTrace/);
});
