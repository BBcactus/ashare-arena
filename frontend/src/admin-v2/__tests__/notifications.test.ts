/**
 * T3.1 通知通道页（parity #17，`/admin-v2/notifications`）测试。
 *
 * 覆盖验收点：
 * - 纯函数：请求构造（UUID 校验拦截、时间倒挂拦截、统计只带 since/until）、
 *   统计口径文案、BarList 分组（类型/级别排序与 tone/通道）、空态/错误/成功 toast 文案；
 * - SSR：统计 KPI + 三张 BarList 卡（卡头写明口径）、通道卡（启用/未启用/未配置）、
 *   通知列表（列、状态、收件人、时间、分页）、写权限按钮与只读提示、`h1` 唯一；
 * - URL 状态：`?recipient=` 非法 → `aria-invalid` + `role="alert"` 且列表暂停加载；
 *   `?since>&until` → 时间范围不合法提示；筛选驱动查询 key；
 * - 六态：首屏骨架、无数据错误重试、刷新失败保留旧数据（非最新）、刷新中提示、
 *   空态区分「全部为空」与「筛选后为空」；
 * - 详情 `DetailSheet`（徽章、正文、元信息、已读、JSON payload）；
 * - 发送测试 `FormDialog`（字段关联、默认 P2、留空可提交、关闭不渲染）。
 * 隔离门禁由 `isolation.test.ts` 另行覆盖。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  clearSsrQueries,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type {
  AdminNotification,
  AdminNotificationChannel,
  AdminNotificationPage,
  AdminNotificationStats,
} from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// `useAdminMutation` 依赖 sonner；SSR 进程里换成无害桩，避免加载浏览器侧运行时。
stubSsrModule(
  "sonner",
  `export const toast = { success() {}, error() {}, info() {} };
export default toast;`,
);

uiStub(
  "@/components/ui/dialog",
  `
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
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
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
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

const model = await import("../pages/notifications/notifications-model.ts");
const { NotificationsPage } = await import("../pages/notifications/NotificationsPage.tsx");
const { NotificationDetailSheet } = await import(
  "../pages/notifications/NotificationDetailSheet.tsx"
);
const { TestNotificationDialog } = await import(
  "../pages/notifications/TestNotificationDialog.tsx"
);
const { ChannelsCard } = await import("../pages/notifications/ChannelsCard.tsx");
const { NotificationsStats } = await import("../pages/notifications/NotificationsStats.tsx");
const { qk } = await import("../api/query-keys.ts");

const RECIPIENT_ID = "11111111-1111-4111-8111-111111111111";
const OTHER_ID = "22222222-2222-4222-8222-222222222222";
const NOW = 1_766_200_000_000;

function me(permissions: string[]) {
  return query({
    admin: { id: 1, username: "root", role: "admin" },
    role: { name: "admin" },
    permissions,
    session_id: "sess-1",
  });
}

function notification(overrides: Partial<AdminNotification> = {}): AdminNotification {
  return {
    id: 1,
    recipient_user_id: RECIPIENT_ID,
    recipient_username: "alice",
    kind: "risk_alert",
    kind_label: "风险预警",
    severity: 0,
    severity_label: "P0 紧急",
    channel: "inbox",
    title: "回撤触及熔断线",
    body: "账户单日回撤 5.2%，已触发熔断。",
    payload: { account_id: 12, drop_pct: 5.2 },
    event_id: 88,
    read_at: null,
    created_at: "2026-12-20T09:30:00+08:00",
    ...overrides,
  };
}

function listPage(items: AdminNotification[], total = items.length): AdminNotificationPage {
  return {
    items,
    total,
    page: 1,
    page_size: 50,
    total_pages: Math.max(1, Math.ceil(total / 50)),
  };
}

const STATS: AdminNotificationStats = {
  total: 42,
  unread: 7,
  by_kind: { test: 5, risk_alert: 3 },
  by_severity: { "2": 10, "0": 2, "1": 4 },
  by_channel: { inbox: 12, webhook: 3 },
  kind_labels: {
    risk_alert: "风险预警",
    bust: "爆仓",
    contest: "比赛",
    anomaly: "异常",
    test: "测试",
  },
};

const CHANNELS: AdminNotificationChannel[] = [
  { name: "inbox", enabled: true, description: "站内信，默认开启", configured: true },
  { name: "webhook", enabled: true, description: "推送到自定义 Webhook", configured: false },
  { name: "email", enabled: false, description: "邮件通知（未启用）", configured: false },
];

const NOTIF_A = notification();
const NOTIF_B = notification({
  id: 2,
  recipient_user_id: OTHER_ID,
  recipient_username: null,
  kind: "test",
  kind_label: "测试",
  severity: 2,
  severity_label: "P2 一般",
  channel: "webhook",
  title: "测试通知",
  body: "",
  payload: {},
  event_id: null,
  read_at: "2026-12-20T10:00:00+08:00",
  created_at: "2026-12-20T09:45:00+08:00",
});

function queriesFor(options: {
  readonly initialPath?: string;
  readonly mePermissions?: string[];
  readonly filters?: Record<string, string>;
  readonly page?: number;
  readonly listResult?: unknown;
  readonly statsResult?: unknown;
  readonly channelsResult?: unknown;
} = {}) {
  const request = model.buildNotificationsRequest(options.filters ?? {}, options.page ?? 1);
  return {
    initialEntries: [`/admin-v2/notifications${options.initialPath ?? ""}`],
    queries: [
      [["admin", "me"], me(options.mePermissions ?? ["notification:notification:read", "notification:notification:write"])],
      [qk.notifications.stats(request.statsFilter), options.statsResult ?? query(STATS, { dataUpdatedAt: NOW })],
      [qk.notifications.channels(), options.channelsResult ?? query({ channels: CHANNELS }, { dataUpdatedAt: NOW })],
      [qk.notifications.list(request.listKey), options.listResult ?? query(listPage([NOTIF_A, NOTIF_B], 120), { dataUpdatedAt: NOW })],
    ] as ReadonlyArray<readonly [unknown, unknown]>,
  };
}

test("notifications-model：请求构造只把时间范围带入统计，非法 UUID/时间倒挂暂停请求", () => {
  const base = model.buildNotificationsRequest({}, 1);
  assert.equal(base.enabled, true);
  assert.equal(base.recipientInvalid, false);
  assert.equal(base.timeRangeInvalid, false);
  assert.deepEqual(base.statsFilter, { since: undefined, until: undefined });
  assert.equal(base.listKey.page, 1);
  assert.equal(base.listKey.pageSize, 50);
  assert.equal(base.listKey.recipient_user_id, undefined);
  assert.equal(base.apiQuery.page, 1);
  assert.equal(base.apiQuery.page_size, 50);
  assert.equal(base.apiQuery.recipient_user_id, undefined);

  const filled = model.buildNotificationsRequest(
    {
      recipient: ` ${RECIPIENT_ID} `,
      kind: "test",
      severity: "1",
      read: "false",
      channel: "inbox",
      since: "2026-12-20T09:00",
      until: "2026-12-20T10:00",
    },
    3,
  );
  assert.equal(filled.recipientInvalid, false);
  assert.equal(filled.enabled, true);
  assert.equal(filled.listKey.recipient_user_id, RECIPIENT_ID);
  assert.equal(filled.listKey.kind, "test");
  assert.equal(filled.listKey.severity, 1);
  assert.equal(filled.listKey.read, false);
  assert.equal(filled.listKey.channel, "inbox");
  assert.equal(filled.listKey.page, 3);
  assert.equal(filled.apiQuery.read, false);
  assert.equal(filled.apiQuery.page_size, 50);
  // 统计只带时间范围，不带收件人/类型/级别/已读/通道
  assert.deepEqual(Object.keys(filled.statsFilter).sort(), ["since", "until"]);
  assert.equal(filled.statsFilter.since, new Date("2026-12-20T09:00").toISOString());
  assert.equal(filled.statsFilter.until, new Date("2026-12-20T10:00").toISOString());
  assert.equal(filled.apiQuery.since, filled.statsFilter.since);

  const badRecipient = model.buildNotificationsRequest({ recipient: "not-a-uuid" }, 1);
  assert.equal(badRecipient.recipientInvalid, true);
  assert.equal(badRecipient.enabled, false);
  assert.equal(badRecipient.listKey.recipient_user_id, undefined);
  assert.equal(badRecipient.apiQuery.recipient_user_id, undefined);

  const inverted = model.buildNotificationsRequest(
    { since: "2026-12-20T11:00", until: "2026-12-20T10:00" },
    1,
  );
  assert.equal(inverted.timeRangeInvalid, true);
  assert.equal(inverted.enabled, false);

  // 同一天只填一端不算倒挂
  const oneSide = model.buildNotificationsRequest({ since: "2026-12-20T11:00" }, 1);
  assert.equal(oneSide.timeRangeInvalid, false);
  assert.equal(oneSide.enabled, true);
  assert.equal(oneSide.statsFilter.until, undefined);

  // 非法 datetime 被忽略（不当成筛选条件也不报倒挂）
  const garbage = model.buildNotificationsRequest({ since: "not-a-date" }, 1);
  assert.equal(garbage.statsFilter.since, undefined);
  assert.equal(garbage.timeRangeInvalid, false);

  // 解析辅助
  assert.equal(model.parseSeverityFilter("0"), 0);
  assert.equal(model.parseSeverityFilter("2"), 2);
  assert.equal(model.parseSeverityFilter("3"), undefined);
  assert.equal(model.parseSeverityFilter("all"), undefined);
  assert.equal(model.parseReadFilter("true"), true);
  assert.equal(model.parseReadFilter("false"), false);
  assert.equal(model.parseReadFilter("all"), undefined);
  assert.equal(model.readFilterValue("true"), "true");
  assert.equal(model.readFilterValue(undefined), "all");
  assert.equal(model.severityFilterValue("1"), "1");
  assert.equal(model.severityFilterValue("x"), "all");
});

test("notifications-model：统计口径、非法筛选文案、BarList 分组、测试通知文案", () => {
  assert.equal(
    model.statsScopeNote({}),
    "统计口径：全时段（全部收件人/类型/级别/通道）",
  );
  assert.equal(
    model.statsScopeNote({ since: "2026-12-20T01:00:00.000Z" }),
    "统计口径：按所选时间范围（全部收件人/类型/级别/通道）",
  );

  assert.equal(model.invalidFilterCopy({ recipientInvalid: false, timeRangeInvalid: false }), null);
  assert.deepEqual(
    model.invalidFilterCopy({ recipientInvalid: true, timeRangeInvalid: true }),
    { message: model.INVALID_RECIPIENT_MESSAGE, hint: model.INVALID_RECIPIENT_HINT },
  );
  assert.deepEqual(
    model.invalidFilterCopy({ recipientInvalid: false, timeRangeInvalid: true }),
    { message: model.INVALID_TIME_RANGE_MESSAGE, hint: model.INVALID_TIME_RANGE_HINT },
  );

  // BarList：类型用后端 kind_labels，缺映射回退原 kind；级别固定 0→1→2 且不补 0
  assert.deepEqual(model.kindBarItems({ test: 5, risk_alert: 3 }, STATS.kind_labels), [
    { label: "测试", value: 5 },
    { label: "风险预警", value: 3 },
  ]);
  assert.deepEqual(model.kindBarItems({ mystery: 1 }, STATS.kind_labels), [
    { label: "mystery", value: 1 },
  ]);
  assert.deepEqual(model.severityBarItems({ "2": 10, "0": 2, "1": 4 }), [
    { label: "P0 紧急", value: 2, tone: "danger" },
    { label: "P1 重要", value: 4, tone: "warning" },
    { label: "P2 一般", value: 10, tone: "neutral" },
  ]);
  assert.deepEqual(model.severityBarItems({ "1": 3 }), [
    { label: "P1 重要", value: 3, tone: "warning" },
  ]);
  assert.deepEqual(model.channelBarItems({ inbox: 12, webhook: 3 }), [
    { label: "inbox", value: 12 },
    { label: "webhook", value: 3 },
  ]);
  const breakdown = model.statsBreakdown(STATS);
  assert.equal(breakdown.kinds.length, 2);
  assert.equal(breakdown.severities.length, 3);
  assert.equal(breakdown.channels.length, 2);

  assert.equal(model.severityTone(0), "danger");
  assert.equal(model.severityTone(1), "warning");
  assert.equal(model.severityTone(2), "neutral");
  assert.equal(model.severityTone(9), "neutral");
  assert.equal(model.severityLabel(0), "P0 紧急");
  assert.equal(model.kindLabel(STATS.kind_labels, "bust"), "爆仓");
  assert.equal(model.kindLabel(STATS.kind_labels, "unknown"), "unknown");
  assert.equal(model.formatNotificationTime(null), "—");
  assert.equal(model.formatNotificationTime(undefined), "—");
  assert.equal(model.formatNotificationTime("2026-12-20T09:30:00+08:00"), "2026-12-20 09:30");

  assert.deepEqual(model.channelSummary(CHANNELS), { enabled: 2, total: 3 });
  assert.deepEqual(model.channelSummary([]), { enabled: 0, total: 0 });

  // 测试通知收件人：留空合法（发给自己），填了就要完整 UUID
  assert.deepEqual(model.testRecipientState(""), {
    raw: "",
    valid: true,
    recipientUserId: undefined,
  });
  assert.deepEqual(model.testRecipientState("   "), {
    raw: "   ",
    valid: true,
    recipientUserId: undefined,
  });
  assert.deepEqual(model.testRecipientState(RECIPIENT_ID), {
    raw: RECIPIENT_ID,
    valid: true,
    recipientUserId: RECIPIENT_ID,
  });
  assert.equal(model.testRecipientState("half-uuid").valid, false);
  assert.equal(model.testRecipientState("half-uuid").recipientUserId, undefined);

  assert.equal(
    model.sendTestSuccessToast({
      id: 9,
      recipient_user_id: RECIPIENT_ID,
      kind: "test",
      severity: 2,
      channel: "inbox",
      title: "测试通知",
    }),
    `已发送测试通知 #9 给 ${RECIPIENT_ID}`,
  );
  assert.equal(model.sendTestErrorText(new Error("boom")), "发送失败：boom");
  assert.equal(model.listEmptyMessage(false), "还没有通知");
  assert.equal(model.listEmptyMessage(true), "这组条件下没有通知");
});

test("NotificationsPage：统计口径卡头、通道状态、列表列/分页/权限与详情入口", () => {
  const html = renderSsr(createElement(NotificationsPage), queriesFor());

  assert.match(html, /data-slot="notifications-page"/);
  // h1 唯一
  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.match(html, /<h1[^>]*>通知通道<\/h1>/);
  // 有写权限：显示主操作
  assert.match(html, /<button[^>]*><svg[\s\S]*?<\/svg>发送测试通知<\/button>/);
  assert.equal(html.includes("notifications-readonly-notice"), false);

  // 统计 KPI + 卡头口径（2 个 KPI hint + 3 个 BarList 卡 description）
  assert.match(html, /data-slot="notifications-stats"/);
  assert.match(html, /data-slot="kpi-card-label"[^>]*>通知总数</);
  assert.match(html, /data-slot="kpi-card-value"[^>]*>42</);
  assert.match(html, /data-slot="kpi-card-label"[^>]*>未读</);
  assert.match(html, /data-slot="kpi-card-value"[^>]*>7</);
  const scopeNote = "统计口径：全时段（全部收件人/类型/级别/通道）";
  const scopeHits = html.split(scopeNote).length - 1;
  assert.ok(scopeHits >= 5, `口径应在 KPI 与三张分组卡头注明，实际出现 ${scopeHits} 次`);

  // 三张 BarList 分组
  assert.match(html, /data-slot="notifications-breakdown-kind"/);
  assert.match(html, /data-slot="notifications-breakdown-severity"/);
  assert.match(html, /data-slot="notifications-breakdown-channel"/);
  assert.match(html, />风险预警</);
  assert.match(html, />测试</);
  assert.match(html, />P0 紧急</);
  assert.match(html, />P1 重要</);
  assert.match(html, />P2 一般</);
  assert.match(html, />inbox</);
  assert.match(html, />webhook</);
  // 整数分组内顺序 P0 → P1 → P2
  assert.ok(html.indexOf("P0 紧急") < html.indexOf("P1 重要"));
  assert.ok(html.indexOf("P1 重要") < html.indexOf("P2 一般"));

  // 通道卡
  assert.match(html, /data-slot="channels-card"/);
  assert.match(html, /data-slot="channels-count"[^>]*>已启用 2\/3</);
  assert.equal((html.match(/data-slot="notification-channel"/g) ?? []).length, 3);
  assert.match(html, /启用<\/span>/);
  assert.match(html, /未启用<\/span>/);
  assert.match(html, />未配置<\/span>/);

  // 列表卡头总数 + 列内容
  assert.match(html, /data-slot="notifications-list-total"[^>]*>共 120 条</);
  assert.match(html, /回撤触及熔断线/);
  assert.match(html, /测试通知/);
  assert.match(html, />alice</);
  assert.match(html, /#22222222-2222-4222-8222-222222222222/);
  assert.match(html, />风险预警</);
  assert.match(html, />未读</);
  assert.match(html, />已读</);
  assert.match(html, /2026-12-20 09:30/);
  assert.match(html, /2026-12-20 09:45/);
  // 行可键盘打开详情
  assert.match(html, /tabindex="0"[^>]*aria-label="查看通知 #1 回撤触及熔断线"/);
  assert.match(html, /aria-label="查看通知 #1 回撤触及熔断线"[^>]*aria-haspopup="dialog"/, "行打开详情 Sheet 应声明 aria-haspopup=dialog");
  // 1024 列压缩：ID/通道 仅在 xl 显示；长标题与收件人截断，避免表格横向滚动
  assert.match(html, /class="[^"]*hidden xl:table-cell[^"]*"[^>]*>ID<\/th>/);
  assert.match(html, /class="[^"]*hidden xl:table-cell[^"]*"[^>]*>通道<\/th>/);
  assert.match(html, /class="block max-w-\[8rem\] truncate font-mono text-xs xl:max-w-\[12rem\]"/);
  assert.match(html, /class="block max-w-\[11rem\] truncate xl:max-w-\[320px\]"/);
  // 分页：120 条 / 50 每页 → 3 页
  assert.match(html, /第 1\/3 页/);

  // 筛选控件默认值
  assert.match(html, /aria-label="按类型筛选"/);
  assert.match(html, /aria-label="按级别筛选"/);
  assert.match(html, /aria-label="按已读状态筛选"/);
  assert.match(html, /id="notifications-filter-recipient"/);
  assert.match(html, /placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"/);
  assert.match(html, /id="notifications-filter-channel"/);
  assert.match(html, /id="notifications-filter-since"/);
  assert.match(html, /id="notifications-filter-until"/);
});

test("NotificationsPage：无写权限时隐藏发送按钮并显示只读提示", () => {
  const html = renderSsr(
    createElement(NotificationsPage),
    queriesFor({ mePermissions: ["notification:notification:read"] }),
  );

  assert.equal(html.includes("发送测试通知"), false);
  assert.match(html, /data-slot="notifications-readonly-notice"/);
  assert.match(html, /notification:notification:write/);
  // 读能力不受影响：列表照常渲染
  assert.match(html, /回撤触及熔断线/);
});

test("NotificationsPage：收件人 UUID 未填完整 → aria-invalid + role=alert + 暂停列表", () => {
  const html = renderSsr(
    createElement(NotificationsPage),
    queriesFor({ initialPath: "?recipient=1111", filters: { recipient: "1111" } }),
  );

  assert.match(
    html,
    /<input[^>]*id="notifications-filter-recipient"[^>]*aria-describedby="notifications-filter-recipient-error"[^>]*aria-invalid="true"/,
  );
  assert.match(
    html,
    /<p[^>]*id="notifications-filter-recipient-error"[^>]*data-slot="field-error"[^>]*role="alert"[^>]*>请填完整的收件人 UUID，或清空后继续。<\/p>/,
  );
  assert.match(html, /data-slot="invalid-filter-state"/);
  assert.match(html, /筛选条件不合法，已暂停加载/);
  assert.match(html, /补全或清空收件人 UUID 后会自动继续。/);
  // 列表数据未渲染，也不出现伪造空态
  assert.equal(html.includes("回撤触及熔断线"), false);
  assert.equal(html.includes("这组条件下没有通知"), false);
  // 统计仍按时间范围展示（收件人不影响统计）
  assert.match(html, /data-slot="kpi-card-value"[^>]*>42</);
  // 重置按钮出现
  assert.match(html, />重置<\/button>/);
});

test("NotificationsPage：since 晚于 until → 时间范围不合法提示与暂停", () => {
  const filters = { since: "2026-12-20T11:00", until: "2026-12-20T10:00" };
  const html = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      initialPath:
        "?since=2026-12-20T11%3A00&until=2026-12-20T10%3A00",
      filters,
    }),
  );

  assert.match(html, /data-slot="invalid-filter-state"/);
  assert.match(html, /时间范围不合法，已暂停加载/);
  assert.match(html, /起始时间需早于截止时间，调整后会自动继续。/);
  assert.equal(html.includes("回撤触及熔断线"), false);
  assert.equal(html.includes("这组条件下没有通知"), false);
  // 口径变为按所选时间范围
  assert.match(html, /统计口径：按所选时间范围（全部收件人\/类型\/级别\/通道）/);
});

test("NotificationsPage：空态区分全部为空与筛选后为空，并给清除筛选入口", () => {
  const none = renderSsr(
    createElement(NotificationsPage),
    queriesFor({ listResult: query(listPage([], 0), { dataUpdatedAt: NOW }) }),
  );
  assert.match(none, /data-slot="empty-state"/);
  assert.match(none, /还没有通知/);
  assert.equal(none.includes("这组条件下没有通知"), false);
  assert.equal(none.includes("清除筛选"), false);

  const filtered = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      initialPath: "?kind=test",
      filters: { kind: "test" },
      listResult: query(listPage([], 0), { dataUpdatedAt: NOW }),
    }),
  );
  assert.match(filtered, /这组条件下没有通知/);
  assert.match(filtered, /<button[^>]*>清除筛选<\/button>/);
  // 筛选值回填到类型选择框
  assert.match(filtered, /<option value="test" selected="">测试<\/option>/);
});

test("NotificationsPage：首屏骨架、无数据错误重试、刷新失败保留旧数据、刷新中提示", () => {
  const loading = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      listResult: query(undefined, {
        data: undefined,
        status: "pending",
        isPending: true,
        isLoading: true,
        isFetching: true,
      }),
    }),
  );
  assert.match(loading, /role="status"[^>]*aria-busy="true"|aria-busy="true"[^>]*role="status"/);
  assert.equal(loading.includes("回撤触及熔断线"), false);
  // 统计/通道照常展示
  assert.match(loading, /data-slot="kpi-card-value"[^>]*>42</);

  const errored = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      listResult: query(undefined, {
        data: undefined,
        error: new Error("boom"),
        status: "error",
        isError: true,
      }),
    }),
  );
  assert.match(errored, /data-slot="error-state"/);
  assert.match(errored, /role="alert"/);
  assert.match(errored, />boom</);
  assert.match(errored, />重试<\/button>/);

  const stale = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      listResult: query(listPage([NOTIF_A, NOTIF_B], 120), {
        error: new Error("boom"),
        status: "error",
        isError: true,
        isFetching: true,
        dataUpdatedAt: NOW,
      }),
    }),
  );
  assert.match(stale, /data-slot="async-content-stale-error"/);
  assert.match(stale, /boom，下面仍是上次的结果/);
  assert.match(stale, />非最新<\/span>/);
  // 刷新失败保留旧数据
  assert.match(stale, /回撤触及熔断线/);
  assert.match(stale, /data-slot="notifications-list-total"[^>]*>共 120 条</);

  const refreshing = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      listResult: query(listPage([NOTIF_A], 1), {
        isFetching: true,
        isSuccess: true,
        dataUpdatedAt: NOW,
      }),
    }),
  );
  assert.match(refreshing, /data-slot="updating-notice"/);
  assert.match(refreshing, /正在更新…/);
  assert.match(refreshing, /回撤触及熔断线/);
});

test("NotificationsPage：筛选进 URL 并驱动对应请求 key，分页回填", () => {
  const filters = { kind: "risk_alert", severity: "0", read: "false", channel: "inbox" };
  const html = renderSsr(
    createElement(NotificationsPage),
    queriesFor({
      initialPath: "?kind=risk_alert&severity=0&read=false&channel=inbox&page=2",
      filters,
      page: 2,
    }),
  );
  const request = model.buildNotificationsRequest(filters, 2);
  // 预置的 list key 按 page=2 命中，页面渲染该页数据
  assert.equal(request.listKey.page, 2);
  assert.match(html, /<option value="risk_alert" selected="">风险预警<\/option>/);
  assert.match(html, /<option value="0" selected="">P0 紧急<\/option>/);
  assert.match(html, /<option value="false" selected="">未读<\/option>/);
  assert.match(html, /<option value="inbox" selected="">inbox<\/option>/);
  // 当前页 2 / 3
  assert.match(html, /第 2\/3 页/);
});

test("NotificationsStats：加载骨架与错误态；空分组不补 0", () => {
  const loading = renderSsr(
    createElement(NotificationsStats, {
      query: {
        data: undefined,
        error: null,
        status: "pending",
        isPending: true,
        isLoading: true,
        isFetching: true,
        refetch: () => Promise.resolve(),
      },
      scopeNote: model.statsScopeNote({}),
    }),
    { router: false },
  );
  assert.equal(loading.includes("通知总数"), false);
  assert.match(loading, /aria-busy="true"/);

  const errored = renderSsr(
    createElement(NotificationsStats, {
      query: {
        data: undefined,
        error: new Error("stats down"),
        status: "error",
        refetch: () => Promise.resolve(),
      },
      scopeNote: model.statsScopeNote({}),
    }),
    { router: false },
  );
  assert.match(errored, /role="alert"/);
  assert.match(errored, /stats down/);
  assert.match(errored, />重试<\/button>/);

  const empty = renderSsr(
    createElement(NotificationsStats, {
      query: {
        data: {
          total: 0,
          unread: 0,
          by_kind: {},
          by_severity: {},
          by_channel: {},
          kind_labels: STATS.kind_labels,
        },
        error: null,
        refetch: () => Promise.resolve(),
      },
      scopeNote: model.statsScopeNote({}),
    }),
    { router: false },
  );
  assert.equal((empty.match(/这段时间没有通知/g) ?? []).length, 3);
  // 未读为 0 时不给 warning 语气
  assert.match(empty, /data-slot="kpi-card-value"[^>]*>0</);
});

test("ChannelsCard：通道为空给出空态；启用未配置可见", () => {
  const empty = renderSsr(
    createElement(ChannelsCard, {
      query: {
        data: { channels: [] },
        error: null,
        refetch: () => Promise.resolve(),
      },
    }),
    { router: false },
  );
  assert.match(empty, /data-slot="channels-count"[^>]*>已启用 0\/0</);
  assert.match(empty, /data-slot="empty-state"/);
  assert.match(empty, /还没有通知通道/);

  const stale = renderSsr(
    createElement(ChannelsCard, {
      query: {
        data: { channels: CHANNELS },
        error: new Error("down"),
        isFetching: false,
        refetch: () => Promise.resolve(),
      },
    }),
    { router: false },
  );
  assert.match(stale, /data-slot="async-content-stale-error"/);
  assert.match(stale, /down，下面仍是上次的结果/);
  assert.equal((stale.match(/data-slot="notification-channel"/g) ?? []).length, 3);
});

test("NotificationDetailSheet：徽章、正文、元信息、未读/已读与 JSON payload", () => {
  const unread = renderSsr(
    createElement(NotificationDetailSheet, {
      notification: NOTIF_A,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(unread, /data-slot="detail-sheet"/);
  assert.match(unread, /data-slot="notification-detail-badges"/);
  assert.match(unread, /title="risk_alert"[\s\S]*?风险预警<\/span>/);
  assert.match(unread, /title="severity 0"[\s\S]*?P0 紧急<\/span>/);
  assert.match(unread, />inbox</);
  assert.match(unread, />2026-12-20 09:30</);
  assert.match(unread, /data-slot="notification-detail-body"[^>]*>账户单日回撤 5.2%，已触发熔断。</);
  // KeyValueList
  assert.match(unread, /通知 ID/);
  assert.match(unread, /alice \(#11111111-1111-4111-8111-111111111111\)/);
  assert.match(unread, /#88/);
  assert.match(unread, />未读</);
  // payload 原样 JSON
  assert.match(unread, /data-slot="notification-detail-payload"/);
  assert.match(unread, /&quot;account_id&quot;: 12/);
  assert.match(unread, /&quot;drop_pct&quot;: 5.2/);

  const readNoBody = renderSsr(
    createElement(NotificationDetailSheet, {
      notification: NOTIF_B,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(readNoBody, /data-slot="notification-detail-body-empty"[^>]*>无正文</);
  assert.match(readNoBody, /2026-12-20 10:00/);
  assert.match(readNoBody, /—/);
  assert.match(readNoBody, /\{\}/);

  const closed = renderSsr(
    createElement(NotificationDetailSheet, {
      notification: null,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("TestNotificationDialog：字段关联、默认 P2、留空可提交、关闭不渲染", () => {
  const html = renderSsr(
    createElement(TestNotificationDialog, {
      open: true,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="form-dialog"/);
  assert.match(html, />发送测试通知</);
  assert.match(html, /收件人留空则发给自己。/);
  // 字段 label 关联 + placeholder
  assert.match(html, /<label[^>]*for="notification-test-recipient"/);
  assert.match(html, /<input[^>]*id="notification-test-recipient"/);
  assert.match(html, /placeholder="收件人 UUID（默认自己）"/);
  assert.match(html, /<label[^>]*for="notification-test-severity"/);
  assert.match(html, /<select[^>]*id="notification-test-severity"/);
  // 默认 P2 一般
  assert.match(html, /<option value="2" selected="">P2 一般<\/option>/);
  assert.match(html, /<option value="0">P0 紧急<\/option>/);
  assert.match(html, /<option value="1">P1 重要<\/option>/);
  // 默认留空合法：无字段错误、提交按钮可用
  assert.equal(html.includes("请输入完整的收件人 UUID。"), false);
  assert.match(html, /<button[^>]*type="submit"[^>]*>发送测试通知<\/button>/);
  assert.equal(/<button[^>]*type="submit"[^>]*disabled=""/.test(html), false);

  const closed = renderSsr(
    createElement(TestNotificationDialog, {
      open: false,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test.after(() => {
  clearSsrQueries();
  clearSsrModuleStubs();
});
