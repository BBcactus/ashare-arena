/**
 * 管理后台 T1.2 风控与运维页（`/admin-v2/risk`）测试。
 *
 * 覆盖验收（plan §1 T1.2 / §3 parity #12）：
 * - 五卡纯逻辑：默认配额字段/比例换算/脏值只认有差异的输入、保存载荷、自检摘要、熔断文案；
 * - SSR 展示：全数据/加载/错误/空列表、配额默认占位与当前值、全部输入有 label；
 * - 两个确认框统一走 `ConfirmDialog requireReason`（200 字上限、placeholder、错误保留、提交中禁用）；
 * - 旧 `admin-mutation-feedback` 的四条风控 toast 语义迁到 v2（page 捕获 mutation 回调直接断言）；
 * - 15s 熔断轮询（页面 useQuery 选项 `refetchInterval`）与弹窗打开暂停（纯函数）；
 * - 配额 dirty 才可保存、显示「已修改未保存」、放弃修改恢复默认视图。
 *
 * 桩：`@tanstack/react-query` 捕获 useMutation/useQuery 选项、`sonner` 记 toast、
 * `@/lib/admin-api` 记调用、`@/components/ui/dialog` 静态渲染 open 内容。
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
  AdminConfigEntry,
  AdminConfigList,
  AdminRiskBreaker,
  AdminRiskChecksReport,
  AdminRiskStatus,
} from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

const QUERY_CAPTURE_SOURCE = FAKE_QUERY_MODULE_SOURCE.replace(
  "export const useQuery = (options) => lookup(options.queryKey);",
  `export const useQuery = (options) => {
  const sink = globalThis.__riskTest;
  if (sink && options) sink.queries.push(options);
  return lookup(options.queryKey);
};`,
).replace(
  "export const useMutation = () => mutationResult();",
  `export const useMutation = (options) => {
  const sink = globalThis.__riskTest;
  if (sink && options) sink.mutations.push(options);
  return mutationResult();
};`,
);

stubSsrModule("@tanstack/react-query", QUERY_CAPTURE_SOURCE);
stubSsrModule(
  "sonner",
  `
const sink = () => (globalThis.__riskTest ||= { mutations: [], toasts: [], calls: [], queries: [] });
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
const sink = () => (globalThis.__riskTest ||= { mutations: [], toasts: [], calls: [], queries: [] });
const log = (name, args) => { sink().calls.push([name, ...args]); return Promise.resolve({}); };
export const getAdminRiskStatus = (...args) => log("getAdminRiskStatus", args);
export const setAdminKillSwitch = (...args) => log("setAdminKillSwitch", args);
export const clearAdminRiskBreaker = (...args) => log("clearAdminRiskBreaker", args);
export const runAdminRiskChecks = (...args) => log("runAdminRiskChecks", args);
export const listAdminConfig = (...args) => log("listAdminConfig", args);
export const updateAdminConfig = (...args) => log("updateAdminConfig", args);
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
`,
);

const { qk } = await import("../api/query-keys.ts");
const { RiskPage } = await import("../pages/risk/RiskPage.tsx");
const { BreakerCard, QuotaCard, SelfCheckCard, AnomalyCard, KillSwitchCard } =
  await import("../pages/risk/RiskCards.tsx");
const { KillSwitchDialog, ClearBreakerDialog } = await import(
  "../pages/risk/RiskDialogs.tsx"
);
const model = await import("../pages/risk/risk-model.ts");

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface RiskSink {
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  queries: Array<Record<string, any>>;
}

function resetRiskTest(): RiskSink {
  const sink: RiskSink = { mutations: [], toasts: [], calls: [], queries: [] };
  (globalThis as any).__riskTest = sink;
  return sink;
}

function httpError(message: string, status: number, extra: Record<string, unknown> = {}) {
  return Object.assign(new Error(message), { status, ...extra });
}

function stripComments(html: string): string {
  return html.replace(/<!-- -->/g, "");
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

const ACTIVE_BREAKER: AdminRiskBreaker = {
  id: 7,
  kind: "daily_loss",
  status: "active",
  active: true,
  day: "2026-12-21",
  account_id: "123",
  principal_id: "p1",
  agent_id: "a1",
  loss_pct: "0.12",
  limit_pct: "0.03",
  triggered_at: "2026-12-21T02:15:00Z",
  cleared_at: null,
  cleared_by: null,
  note: "触发日亏",
};

const CLEARED_BREAKER: AdminRiskBreaker = {
  id: 8,
  kind: "anomaly_pause",
  status: "cleared",
  active: false,
  day: "2026-12-21",
  account_id: "124",
  principal_id: null,
  agent_id: null,
  loss_pct: "0",
  limit_pct: "0",
  triggered_at: "2026-12-21T02:20:00Z",
  cleared_at: "2026-12-21T03:00:00Z",
  cleared_by: "alice",
  note: "撤单异常",
};

const BASE_STATUS: AdminRiskStatus = {
  as_of: "2026-12-21T03:05:00Z",
  today: "2026-12-21",
  kill_switch: { enabled: false, by: "", reason: "", since: null },
  breakers: [ACTIVE_BREAKER, CLEARED_BREAKER],
  anomaly_thresholds: { order_notional: "50000", orders_per_hour: 30, orders_per_day: 150 },
};

const CONFIG_ENTRY = (key: string, value: unknown): AdminConfigEntry => ({
  key,
  scope: "global",
  value,
  value_type: "float",
  description: null,
  group: "risk",
  editable: true,
  readonly_reason: null,
  updated_by: "admin",
  updated_at: "2026-12-21T01:00:00Z",
});

const BASE_CONFIG: AdminConfigList = {
  items: [
    CONFIG_ENTRY("risk.default.max_position_pct", 0.25),
    CONFIG_ENTRY("risk.default.max_gross_pct", 0.6),
  ],
  groups: ["risk"],
  hardcoded: [],
  as_of: "2026-12-21T03:05:00Z",
};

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

function renderRiskPage(options: {
  status?: QueryStubResult<unknown>;
  config?: QueryStubResult<unknown>;
  entry?: string;
} = {}): { html: string; sink: RiskSink } {
  const sink = resetRiskTest();
  const html = renderSsr(createElement(RiskPage), {
    initialEntries: [options.entry ?? "/admin-v2/risk"],
    queries: [
      [
        qk.risk.status({ status: "active" }),
        options.status ?? query(BASE_STATUS),
      ],
      [qk.config.list("risk"), options.config ?? query(BASE_CONFIG)],
    ],
  });
  return { html, sink };
}

/* ---------------- 纯模型 ---------------- */

test("默认配额字段键/兜底值与旧页和 DEFAULT_MANDATE 一致", () => {
  assert.deepEqual(
    model.QUOTA_FIELDS.map((field) => [field.key, field.label, field.ratio, field.fallback]),
    [
      ["risk.default.max_position_pct", "单票上限", true, 20],
      ["risk.default.max_gross_pct", "总仓上限", true, 60],
      ["risk.default.max_daily_loss_pct", "日亏上限", true, 3],
      ["risk.default.max_trades_per_day", "每日笔数", false, 8],
    ],
  );
  assert.equal(model.KILL_SWITCH_POLL_MS, 15_000);
  assert.deepEqual(
    model.BREAKER_FILTERS.map((item) => item.label),
    ["生效中", "已解除", "全部"],
  );
});

test("配额回显与 hint：未配置走 placeholder 默认值，已配置比例换算百分数", () => {
  const [position, , dailyLoss, trades] = model.QUOTA_FIELDS;
  assert.equal(model.ratioToPercent(0.25), "25");
  assert.equal(model.ratioToPercent(0.035), "3.5");
  assert.equal(model.ratioToPercent(undefined), "");
  assert.equal(model.ratioToPercent("abc"), "");

  assert.equal(model.quotaInputValue(position, undefined, {}), "");
  assert.equal(model.quotaDefaultLabel(position), "20%");
  assert.equal(model.quotaCurrentLabel(position, undefined), "未设置（按默认）");
  assert.equal(model.quotaFieldHint(position, undefined), "占总资产 % · 默认 20% · 当前 未设置（按默认）");

  const stored = CONFIG_ENTRY(position.key, 0.25);
  assert.equal(model.quotaInputValue(position, stored, {}), "25");
  assert.equal(model.quotaInputValue(position, stored, { [position.key]: "30" }), "30");
  assert.equal(model.quotaCurrentLabel(position, stored), "25%");
  assert.equal(model.quotaFieldHint(position, stored), "占总资产 % · 默认 20% · 当前 25%");
  assert.equal(model.quotaCurrentLabel(trades, undefined), "未设置（按默认）");
  assert.equal(model.quotaInputValue(dailyLoss, undefined, {}), "");

  const storedTrades = CONFIG_ENTRY(trades.key, "12");
  assert.equal(model.quotaInputValue(trades, storedTrades, {}), "12");
  assert.equal(model.quotaCurrentLabel(trades, storedTrades), "12");
});

test("配额 dirty 判定：只在输入真正偏离当前生效值时才算改动", () => {
  const entries = BASE_CONFIG.items;
  const position = model.QUOTA_FIELDS[0];
  const gross = model.QUOTA_FIELDS[1];
  const trades = model.QUOTA_FIELDS[3];

  assert.deepEqual(model.dirtyQuotaFields(entries, {}), []);
  assert.deepEqual(model.dirtyQuotaFields(entries, { [position.key]: "25" }), []);
  assert.deepEqual(model.dirtyQuotaFields(entries, { [position.key]: " " }), []);
  assert.deepEqual(model.dirtyQuotaFields(entries, { [position.key]: "30" }), [position]);
  assert.deepEqual(
    model.dirtyQuotaFields(entries, { [position.key]: "abc" }),
    [position],
    "非数字输入也算 dirty，保存时才抛「不是合法数字」（与旧页一致）",
  );
  assert.deepEqual(
    model.dirtyQuotaFields(entries, { [gross.key]: "60" }),
    [],
    "未配置时输入等于默认值不算 dirty",
  );
  assert.deepEqual(model.dirtyQuotaFields(entries, { [gross.key]: "70" }), [gross]);
  assert.deepEqual(model.dirtyQuotaFields(entries, { [trades.key]: "8" }), []);
  assert.deepEqual(model.dirtyQuotaFields(entries, { [trades.key]: "9" }), [trades]);

  assert.equal(model.quotaDirtyCount(entries, { [position.key]: "30", [trades.key]: "9" }), 2);
  assert.equal(model.quotaSaveDisabled(0, false), true);
  assert.equal(model.quotaSaveDisabled(2, false), false);
  assert.equal(model.quotaSaveDisabled(2, true), true);
});

test("清空输入撤销本地编辑（恢复默认/已存视图）", () => {
  const current = { "risk.default.max_position_pct": "30" };
  const cleared = model.applyQuotaEdit(current, "risk.default.max_position_pct", "");
  assert.deepEqual(cleared, {});
  assert.deepEqual(model.applyQuotaEdit(current, "risk.default.max_position_pct", "  "), {});
  assert.deepEqual(current, { "risk.default.max_position_pct": "30" }, "不原地修改旧状态");
  const untouched = { "risk.default.max_position_pct": "30" };
  assert.equal(
    model.applyQuotaEdit(untouched, "risk.default.max_gross_pct", "  "),
    untouched,
    "本来没有编辑且清空时保持原对象",
  );
  assert.deepEqual(
    model.applyQuotaEdit(untouched, "risk.default.max_position_pct", "40"),
    { "risk.default.max_position_pct": "40" },
  );
});

test("保存载荷：比例转小数/整数两条口径，空或非数字抛旧页文案", async () => {
  const entries = BASE_CONFIG.items;
  const position = model.QUOTA_FIELDS[0];
  const trades = model.QUOTA_FIELDS[3];
  const positionEntry = entries[0];

  assert.deepEqual(
    model.buildQuotaUpdatePayload(position, "25", positionEntry),
    { value: 0.25, value_type: "float", old_value: 0.25, scope: "global" },
  );
  assert.deepEqual(
    model.buildQuotaUpdatePayload(trades, "12", undefined),
    { value: 12, value_type: "int", old_value: null, scope: "global" },
  );
  assert.throws(
    () => model.buildQuotaUpdatePayload(position, "  ", positionEntry),
    /单票上限 不是合法数字/,
  );
  assert.throws(
    () => model.buildQuotaUpdatePayload(trades, "abc", undefined),
    /每日笔数 不是合法数字/,
  );

  const updates: Array<[string, unknown]> = [];
  const count = await model.saveDirtyQuotaFields(
    [position, trades],
    entries,
    { [position.key]: "30", [trades.key]: "12" },
    async (key, payload) => {
      updates.push([key, payload]);
    },
  );
  assert.equal(count, 2);
  assert.deepEqual(updates, [
    [position.key, { value: 0.3, value_type: "float", old_value: 0.25, scope: "global" }],
    [trades.key, { value: 12, value_type: "int", old_value: null, scope: "global" }],
  ]);

  const errorUpdates: string[] = [];
  await assert.rejects(
    model.saveDirtyQuotaFields(
      [position],
      entries,
      { [position.key]: "abc" },
      async (key) => {
        errorUpdates.push(key);
      },
    ),
    /单票上限 不是合法数字/,
  );
  assert.deepEqual(errorUpdates, [], "非法输入不发请求");
});

test("自检摘要、熔断文案与状态、弹窗错误映射", () => {
  const okReport: AdminRiskChecksReport = { status: "ok", checked_at: "2026-12-21T03:00:00Z", checks: [] };
  assert.equal(model.checkSummary(okReport), "全部正常");
  const warnReport: AdminRiskChecksReport = {
    status: "warn",
    checked_at: "2026-12-21T03:00:00Z",
    checks: [
      { name: "a", label: "A", status: "warn", detail: "", metrics: {}, latency_ms: 1 },
      { name: "b", label: "B", status: "ok", detail: "", metrics: {}, latency_ms: 1 },
    ],
  };
  assert.equal(model.checkSummary(warnReport), "1 项告警");
  const failReport: AdminRiskChecksReport = {
    status: "fail",
    checked_at: "2026-12-21T03:00:00Z",
    checks: [
      { name: "a", label: "A", status: "fail", detail: "", metrics: {}, latency_ms: 1 },
      { name: "b", label: "B", status: "warn", detail: "", metrics: {}, latency_ms: 1 },
      { name: "c", label: "C", status: "fail", detail: "", metrics: {}, latency_ms: 1 },
    ],
  };
  assert.equal(model.checkSummary(failReport), "2 项失败");
  assert.equal(model.formatMetric(null), "-");
  assert.equal(model.formatMetric(undefined), "-");
  assert.equal(model.formatMetric(12), "12");
  assert.equal(model.formatMetric({ pending: 2 }), '{"pending":2}');

  assert.equal(model.breakerKindLabel("daily_loss"), "日亏损熔断");
  assert.equal(model.breakerKindLabel("anomaly_pause"), "异常暂停");
  assert.equal(model.breakerKindLabel("other"), "other");
  assert.equal(model.breakerStateLabel(ACTIVE_BREAKER), "生效");
  assert.equal(model.breakerStateLabel(CLEARED_BREAKER), "已解除");
  assert.equal(
    model.breakerStateLabel({ ...CLEARED_BREAKER, status: "expired" as any }),
    "过期",
  );
  assert.equal(model.breakerStateTone(ACTIVE_BREAKER), "danger");
  assert.equal(model.breakerStateTone(CLEARED_BREAKER), "success");
  assert.equal(model.breakerAccountSub(ACTIVE_BREAKER), "agent a1 · 12-21");
  assert.equal(model.breakerAccountSub(CLEARED_BREAKER), "principal - · 12-21");
  assert.equal(model.breakerReasonNote(ACTIVE_BREAKER), "触发日亏");
  assert.equal(model.breakerReasonNote(CLEARED_BREAKER), "撤单异常 · 解除：alice");
  assert.equal(model.breakerClock(ACTIVE_BREAKER), "2026-12-21T02:15:00Z");
  assert.equal(model.breakerClock(CLEARED_BREAKER), "2026-12-21T03:00:00Z");
  assert.equal(model.activeBreakerCount([ACTIVE_BREAKER, CLEARED_BREAKER]), 1);

  assert.equal(
    model.killSwitchSummary(
      { enabled: false, by: null, reason: null, since: null },
      () => "-",
    ),
    "命中后所有新委托被拒，撤单照常",
  );
  assert.equal(
    model.killSwitchSummary(
      { enabled: true, by: "alice", reason: "大盘异动", since: "2026-12-21T01:50:00Z" },
      () => "09:50",
    ),
    "alice · 09:50 · 大盘异动",
  );
  assert.equal(model.killSwitchBadgeText(null, true), "…");
  assert.equal(model.killSwitchBadgeText(null, false), "—");
  assert.equal(model.killSwitchBadgeText({ enabled: true }, false), "已置位");
  assert.equal(model.killSwitchBadgeText({ enabled: false }, false), "未置位");

  assert.equal(
    model.killSwitchDialogError(true, httpError("熔断状态已变化", 409)),
    "操作失败：熔断状态已变化",
  );
  assert.equal(
    model.killSwitchDialogError(true, httpError("无权限", 403)),
    "操作失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  );
  assert.equal(
    model.clearBreakerDialogError(true, httpError("记录已被处理", 409)),
    "解除失败：记录已被处理",
  );
  assert.equal(model.killSwitchDialogError(false, null), null);
  assert.equal(model.clearBreakerDialogError(false, null), null);
  assert.equal(model.selfCheckErrorMessage(httpError("boom", 500)), "自检失败：服务暂时不可用，请稍后重试");
  assert.equal(model.quotaSaveErrorMessage(httpError("工单冲突", 409)), "保存失败：工单冲突");

  assert.equal(model.riskPollingPaused(false, false), false);
  assert.equal(model.riskPollingPaused(true, false), true);
  assert.equal(model.riskPollingPaused(false, true), true);
});

/* ---------------- 整页 SSR ---------------- */

test("风控页全数据：五张卡锚点、紧急停止、熔断表、配额默认占位与当前值、异常规则", () => {
  const { html } = renderRiskPage();
  const visible = stripComments(html);

  assert.match(html, /<h1[^>]*>风控与运维<\/h1>/);
  for (const [id, label] of [
    ["kill-switch", "紧急停止"],
    ["circuit-breakers", "熔断"],
    ["quotas", "初始配额"],
    ["selftest", "自检"],
    ["anomaly", "异常暂停规则"],
  ]) {
    const section = stripComments(html).match(
      new RegExp(`<section[^>]*id="${id}"[^>]*>`),
    );
    assert.ok(section, `缺少锚点 section#${id}`);
    assert.ok(section[0].includes(`aria-label="${label}"`), `section#${id} aria-label 应为 ${label}`);
    assert.ok(section[0].includes("scroll-mt-24"), `section#${id} 需要滚动留白`);
  }

  assert.ok(html.includes('aria-label="刷新"'), "标题栏应带 LastUpdated 刷新按钮");

  // 紧急停止：未置位文案 + destructive 置位按钮 + 未打开确认框
  assert.ok(visible.includes("未置位"));
  assert.ok(visible.includes("命中后所有新委托被拒，撤单照常"));
  assert.ok(buttonAttrs(html, "置位").includes("bg-destructive"));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "置位")));
  assert.doesNotMatch(html, /data-slot="confirm-dialog"/);

  // 熔断：筛选按钮、计数、表格各列、诊断/解除按钮
  assert.ok(buttonAttrs(html, "生效中").includes('aria-pressed="true"'));
  assert.ok(visible.includes("生效 1"));
  assert.ok(visible.includes("#123"));
  assert.ok(visible.includes("agent a1"));
  assert.ok(visible.includes("日亏损熔断"));
  assert.ok(visible.includes("生效"));
  assert.ok(visible.includes("亏损 12.00% / 上限 3.00%"));
  assert.ok(visible.includes("触发日亏"));
  assert.ok(visible.includes("10:15"));
  assert.ok(visible.includes("principal -"));
  assert.ok(visible.includes("已解除"));
  assert.ok(visible.includes("撤单异常 · 解除：alice"));
  assert.ok(visible.includes("11:00"), "已解除记录显示 cleared_at 时间");
  assert.ok(visible.includes("解除"));

  // 初始配额：默认占位 + 已存值换算 + hint（默认/当前）+ 未 dirty 时保存禁用
  const inputs = html.match(/<input\b[^>]*>/g) ?? [];
  assert.equal(inputs.length, 4, "四张配额输入");
  for (const tag of inputs) {
    const id = tag.match(/\bid="([^"]+)"/)?.[1];
    assert.ok(id, `输入框缺少 id：${tag}`);
    assert.ok(labelFor(html, id)?.includes("上限") || labelFor(html, id)?.includes("笔数"), `输入 ${id} 缺少 label`);
  }
  const positionInput = html.match(
    /<input[^>]*id="quota-risk\.default\.max_position_pct"[^>]*>/,
  )?.[0];
  assert.ok(positionInput);
  assert.ok(positionInput.includes('value="25"'));
  assert.ok(positionInput.includes('placeholder="默认 20"'));
  assert.ok(positionInput.includes('type="number"'));
  assert.ok(positionInput.includes('min="1"'));
  assert.ok(positionInput.includes('max="100"'));
  assert.ok(visible.includes("默认 20% · 当前 25%"));
  assert.ok(labelFor(html, "quota-risk.default.max_position_pct")?.includes("单票上限"));

  const grossInput = html.match(/<input[^>]*id="quota-risk\.default\.max_gross_pct"[^>]*>/)?.[0];
  assert.ok(grossInput);
  assert.ok(grossInput.includes('value="60"'));
  assert.ok(grossInput.includes('placeholder="默认 60"'));
  assert.ok(visible.includes("默认 60% · 当前 60%"));

  const lossInput = html.match(/<input[^>]*id="quota-risk\.default\.max_daily_loss_pct"[^>]*>/)?.[0];
  assert.ok(lossInput);
  assert.ok(lossInput.includes('placeholder="默认 3"'));
  assert.ok(visible.includes("默认 3% · 当前 未设置（按默认）"));

  const tradesInput = html.match(/<input[^>]*id="quota-risk\.default\.max_trades_per_day"[^>]*>/)?.[0];
  assert.ok(tradesInput);
  assert.ok(tradesInput.includes('placeholder="默认 8"'));
  assert.ok(tradesInput.includes('min="0"'));
  assert.ok(tradesInput.includes('max="999"'));
  assert.ok(visible.includes("笔/日 · 默认 8 · 当前 未设置（按默认）"));

  assert.ok(hasDisabledAttr(buttonAttrs(html, "保存")));
  assert.ok(!visible.includes("已修改未保存"));
  assert.ok(!visible.includes("放弃修改"));
  assert.ok(visible.includes("平台不做实时限额风控，风控口径由每个 agent 的 mandate 决定；这里只配新建角色时的默认值。"));

  // 自检初始提示 + 异常暂停规则只读
  assert.ok(visible.includes("点「运行自检」检查数据库 / 事件流 / 采集链路 / 撮合 / 调度器"));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "运行自检")));
  assert.ok(visible.includes("只读"));
  assert.ok(visible.includes("单笔金额"));
  assert.ok(visible.includes("¥5.00万"));
  assert.ok(visible.includes("30 笔"));
  assert.ok(visible.includes("150 笔"));
});

test("风控页：已置位紧急停止展示置位人/时间/原因与解除按钮", () => {
  const { html } = renderRiskPage({
    status: query({
      ...BASE_STATUS,
      kill_switch: {
        enabled: true,
        by: "alice",
        reason: "大盘异动",
        since: "2026-12-21T01:50:00Z",
      },
    }),
  });
  const visible = stripComments(html);
  assert.ok(visible.includes("已置位"));
  assert.ok(visible.includes("alice · 09:50 · 大盘异动"));
  assert.ok(buttonAttrs(html, "解除").includes("border"));
  assert.ok(!buttonAttrs(html, "解除").includes("bg-destructive"));
});

test("风控页加载态：骨架/占位、紧急停止不可点、保存禁用", () => {
  const { html } = renderRiskPage({ status: loadingQuery(), config: loadingQuery() });
  const visible = stripComments(html);
  assert.ok(visible.includes("…"), "加载中紧急停止徽标显示 …");
  assert.ok(hasDisabledAttr(buttonAttrs(html, "置位")), "状态未知不允许置位");
  assert.ok(hasDisabledAttr(buttonAttrs(html, "保存")));
  assert.equal((html.match(/<input\b/g) ?? []).length, 0, "配额加载中不渲染输入框");
  assert.ok(!visible.includes("没有熔断记录"));
});

test("风控页错误态：熔断错误保留请求 ID 与重试；配置错误显示在配额卡内", () => {
  const statusError = httpError("boom", 500, { request_id: "req-risk-1" });
  const configError = httpError("forbidden", 403);
  const { html } = renderRiskPage({
    status: errorQuery(statusError),
    config: errorQuery(configError),
  });
  const visible = stripComments(html);
  assert.ok(visible.includes("服务暂时不可用，请稍后重试"));
  assert.ok(visible.includes("请求 ID：req-risk-1"));
  assert.ok(visible.includes("当前管理员没有这个操作的权限"));
  assert.ok(visible.includes("重试"));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "置位")), "状态错误时置位按钮禁用");
  assert.ok(visible.includes("—"), "状态未知时紧急停止徽标显示 —");
  assert.equal((html.match(/<input\b/g) ?? []).length, 0, "配置错误时不渲染配额输入框");
  assert.ok(visible.includes("自检失败") === false);
});

test("风控页空熔断列表：显示「没有熔断记录」", () => {
  const { html } = renderRiskPage({
    status: query({ ...BASE_STATUS, breakers: [] }),
  });
  const visible = stripComments(html);
  assert.ok(visible.includes("没有熔断记录"));
  assert.ok(!visible.includes("生效 1"));
});

/* ---------------- 卡片状态细节 ---------------- */

test("熔断卡筛选态：已解除筛选高亮，行内只对 active 显示解除", () => {
  const html = renderSsr(
    createElement(BreakerCard, {
      filter: "cleared",
      onFilterChange: () => {},
      breakers: [CLEARED_BREAKER],
      onClearClick: () => {},
    }),
    { router: false },
  );
  assert.ok(buttonAttrs(html, "已解除").includes('aria-pressed="true"'));
  assert.ok(buttonAttrs(html, "生效中").includes('aria-pressed="false"'));
  const visible = stripComments(html);
  assert.ok(visible.includes("撤单异常 · 解除：alice"));
  assert.ok(!visible.includes("生效 1"));
  const buttons = html.match(/<button\b[^>]*>解除<\/button>/g) ?? [];
  assert.equal(buttons.length, 0, "非 active 行没有解除按钮");
});

test("配额卡 dirty 态：显示已修改未保存、保存可点、可放弃修改", () => {
  const edits = { "risk.default.max_position_pct": "30" };
  const html = renderSsr(
    createElement(QuotaCard, {
      entries: BASE_CONFIG.items,
      edits,
      onEditChange: () => {},
      onDiscard: () => {},
      onSave: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("已修改未保存"));
  assert.ok(visible.includes('data-slot="quota-dirty-badge"'));
  assert.ok(visible.includes("放弃修改"));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "保存")));
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "放弃修改")));
  const positionInput = html.match(
    /<input[^>]*id="quota-risk\.default\.max_position_pct"[^>]*>/,
  )?.[0];
  assert.ok(positionInput?.includes('value="30"'));
  assert.ok(labelFor(html, "quota-risk.default.max_position_pct")?.includes("单票上限"));
});

test("配额卡保存中：保存/放弃/输入全部禁用，按钮 aria-busy", () => {
  const html = renderSsr(
    createElement(QuotaCard, {
      entries: BASE_CONFIG.items,
      edits: { "risk.default.max_position_pct": "30" },
      onEditChange: () => {},
      onDiscard: () => {},
      onSave: () => {},
      isSaving: true,
    }),
    { router: false },
  );
  assert.ok(hasDisabledAttr(buttonAttrs(html, "保存")));
  assert.ok(buttonAttrs(html, "保存").includes('aria-busy="true"'));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "放弃修改")));
  for (const tag of html.match(/<input\b[^>]*>/g) ?? []) {
    assert.ok(hasDisabledAttr(tag), `保存中输入应禁用：${tag}`);
  }
});

test("配额卡保存错误：409/403 错误文案显示在卡底 role=alert，输入仍在", () => {
  const conflict = renderSsr(
    createElement(QuotaCard, {
      entries: BASE_CONFIG.items,
      edits: { "risk.default.max_position_pct": "30" },
      onEditChange: () => {},
      onDiscard: () => {},
      onSave: () => {},
      saveError: httpError("工单冲突", 409),
    }),
    { router: false },
  );
  assert.ok(stripComments(conflict).includes("保存失败：工单冲突"));
  assert.match(conflict, /role="alert"[^>]*data-slot="quota-save-error"|data-slot="quota-save-error"[^>]*role="alert"|data-slot="quota-save-error"/);
  assert.ok(conflict.includes('value="30"'), "保存失败保留用户输入");

  const forbidden = renderSsr(
    createElement(QuotaCard, {
      entries: BASE_CONFIG.items,
      edits: { "risk.default.max_position_pct": "30" },
      onEditChange: () => {},
      onDiscard: () => {},
      onSave: () => {},
      saveError: httpError("无权限", 403),
    }),
    { router: false },
  );
  assert.ok(
    stripComments(forbidden).includes(
      "保存失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
    ),
  );
});

test("自检卡：报告摘要在颜色/明细/latency，错误态与未运行提示", () => {
  const report: AdminRiskChecksReport = {
    status: "warn",
    checked_at: "2026-12-21T02:00:00Z",
    checks: [
      {
        name: "db",
        label: "数据库",
        status: "ok",
        detail: "连接正常",
        metrics: { latency_ms: 3 },
        latency_ms: 3,
      },
      {
        name: "events",
        label: "事件流",
        status: "warn",
        detail: "积压 12 条",
        metrics: { pending: 12, deep: { x: 1 } },
        latency_ms: 1200,
      },
    ],
  };
  const html = renderSsr(
    createElement(SelfCheckCard, {
      report,
      onRun: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("1 项告警"));
  assert.ok(visible.includes("10:00"));
  assert.ok(visible.includes("数据库"));
  assert.ok(visible.includes("连接正常"));
  assert.ok(visible.includes("事件流"));
  assert.ok(visible.includes("积压 12 条"));
  assert.ok(visible.includes("1200 ms"));
  assert.ok(visible.includes("3 ms"));
  assert.ok(visible.includes("明细"));
  assert.ok(visible.includes("pending"));
  assert.ok(html.includes("text-amber-700"), "告警项图标用 warning token");
  assert.ok(html.includes("text-emerald-700"), "正常项图标用 success token");

  const failed = renderSsr(
    createElement(SelfCheckCard, {
      report: null,
      isError: true,
      error: httpError("无权限", 403),
      onRun: () => {},
    }),
    { router: false },
  );
  assert.ok(
    stripComments(failed).includes(
      "自检失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
    ),
  );
  assert.match(failed, /role="alert"[^>]*data-slot="self-check-error"|data-slot="self-check-error"/);

  const pending = renderSsr(
    createElement(SelfCheckCard, {
      report: null,
      isPending: true,
      onRun: () => {},
    }),
    { router: false },
  );
  assert.ok(hasDisabledAttr(buttonAttrs(pending, "运行自检")));
  assert.ok(stripComments(pending).includes("运行自检"));
  assert.ok(!stripComments(pending).includes("点「运行自检」"));
});

test("紧急停止卡：状态未知时不可置位；异常暂停卡空值用 — 不当 0", () => {
  const unknown = renderSsr(
    createElement(KillSwitchCard, { killSwitch: null, isLoading: false, onToggleClick: () => {} }),
    { router: false },
  );
  assert.ok(stripComments(unknown).includes("—"));
  assert.ok(hasDisabledAttr(buttonAttrs(unknown, "置位")));

  const anomaly = renderSsr(createElement(AnomalyCard, { thresholds: null }), { router: false });
  const visible = stripComments(anomaly);
  assert.ok(visible.includes("¥—"));
  assert.ok(visible.includes("- 笔"));
  assert.ok(visible.includes("只读"));
});

/* ---------------- 确认框 ---------------- */

test("紧急停止确认框：置位用 danger、原因必填 200 字上限、aria label 对齐", () => {
  const html = renderSsr(
    createElement(KillSwitchDialog, {
      open: true,
      enabled: false,
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("置位紧急停止"));
  assert.ok(visible.includes("置位后所有新委托被拒（撤单照常），解除前不会自动恢复。"));
  assert.ok(buttonAttrs(html, "置位").includes("bg-destructive"));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "置位")), "原因为空时不可提交");
  assert.ok(!hasDisabledAttr(buttonAttrs(html, "取消")));

  const textarea = html.match(/<textarea\b[^>]*>/)?.[0];
  assert.ok(textarea, "requireReason 应渲染 textarea");
  assert.ok(textarea.toLowerCase().includes('maxlength="200"'));
  assert.ok(textarea.includes('placeholder="事故说明"'));
  const id = textarea.match(/\bid="([^"]+)"/)?.[1];
  assert.ok(id, "textarea 应有 id");
  assert.ok(labelFor(html, id)?.includes("原因") ?? false, "textarea 应有「原因」label");
  assert.ok(html.includes('data-slot="confirm-dialog-fields"'));
});

test("紧急停止确认框：解除态用默认按钮、解锁文案与 placeholder；错误（409/403）保留框体", () => {
  const html = renderSsr(
    createElement(KillSwitchDialog, {
      open: true,
      enabled: true,
      error: "操作失败：熔断状态已被其他管理员修改",
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("解除紧急停止"));
  assert.ok(visible.includes("解除后新委托立即恢复，已有委托不受影响。"));
  assert.ok(buttonAttrs(html, "解除").includes("bg-primary"));
  assert.ok(!buttonAttrs(html, "解除").includes("bg-destructive"));
  assert.ok(html.match(/<textarea\b[^>]*>/)?.[0]?.includes('placeholder="解除依据"'));
  assert.ok(visible.includes("操作失败：熔断状态已被其他管理员修改"));
  assert.ok(html.includes('data-slot="confirm-dialog-error"'));
  assert.ok(html.includes('role="alert"'));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "解除")), "原因为空也不能提交");
});

test("紧急停止确认框：提交中显示提交中…并禁用取消/原因/确认", () => {
  const html = renderSsr(
    createElement(KillSwitchDialog, {
      open: true,
      enabled: false,
      isPending: true,
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("提交中…"));
  assert.ok(!visible.includes(">置位</button>"));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "提交中…")));
  assert.ok(buttonAttrs(html, "提交中…").includes('aria-busy="true"'));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "取消")));
  assert.ok(hasDisabledAttr(html.match(/<textarea\b[^>]*>/)?.[0] ?? ""));
});

test("解除熔断确认框：说明可再买入、备注必填 200 字、403/409 错误保留", () => {
  const html = renderSsr(
    createElement(ClearBreakerDialog, {
      breaker: ACTIVE_BREAKER,
      error: "解除失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  const visible = stripComments(html);
  assert.ok(visible.includes("解除熔断"));
  assert.ok(
    visible.includes("#123 日亏损熔断（2026-12-21）解除后当日可再买入；卖出一直未被拦。"),
  );
  assert.ok(buttonAttrs(html, "解除").includes("bg-primary"));
  assert.ok(hasDisabledAttr(buttonAttrs(html, "解除")));
  const textarea = html.match(/<textarea\b[^>]*>/)?.[0];
  assert.ok(textarea);
  assert.ok(textarea.includes('placeholder="核查结论"'));
  assert.ok(textarea.toLowerCase().includes('maxlength="200"'));
  const id = textarea.match(/\bid="([^"]+)"/)?.[1];
  assert.ok(id && (labelFor(html, id)?.includes("备注") ?? false), "备注 label 绑定 textarea");
  assert.ok(
    visible.includes(
      "解除失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
    ),
  );
  assert.ok(html.includes('data-slot="confirm-dialog-error"'));

  const closed = renderSsr(
    createElement(ClearBreakerDialog, {
      breaker: null,
      onOpenChange: () => {},
      onConfirm: () => {},
    }),
    { router: false },
  );
  assert.doesNotMatch(closed, /解除熔断/);
});

/* ---------------- 数据接线：轮询 / mutation / toast ---------------- */

test("风控页 15s 轮询：状态查询 refetchInterval=15000，配置查询不轮询", async () => {
  const { sink } = renderRiskPage();
  const statusOption = sink.queries.find(
    (option) =>
      queryKeyId(option.queryKey) === queryKeyId(qk.risk.status({ status: "active" })),
  );
  assert.ok(statusOption, "应请求 active 熔断列表");
  assert.equal(statusOption.refetchInterval, 15_000);
  assert.equal(statusOption.refetchOnWindowFocus, true);

  const configOption = sink.queries.find(
    (option) => queryKeyId(option.queryKey) === queryKeyId(qk.config.list("risk")),
  );
  assert.ok(configOption, "应请求 risk 分组配置");
  assert.equal(configOption.refetchInterval, undefined);
  assert.equal(typeof statusOption.queryFn, "function");
  await statusOption.queryFn();
  assert.deepEqual(sink.calls[sink.calls.length - 1], ["getAdminRiskStatus", "active"]);
});

test("旧 admin-mutation-feedback 风控断言迁到 v2：四条成功 toast 语义保持、失败不弹 toast", async () => {
  const { sink } = renderRiskPage();
  assert.equal(sink.mutations.length, 4, "toggle / clear / selfCheck / saveQuota 四个 mutation");
  const [toggle, clear, selfCheck, saveQuota] = sink.mutations;

  await toggle.onSuccess({}, { enabled: true, reason: "事故说明" });
  await toggle.onSuccess({}, { enabled: false, reason: "解除依据" });
  await clear.onSuccess({}, { id: 7, note: "手动解除" });
  await selfCheck.onSuccess({ status: "ok", checks: [] }, undefined);
  await saveQuota.onSuccess(3, undefined);

  assert.deepEqual(
    sink.toasts.map((toast) => toast.message),
    [
      "已置位全局熔断：所有新委托会被拒绝，撤单照常",
      "已解除全局熔断：新委托恢复；已熔断的角色仍需单独解除",
      "已解除熔断 #7：该角色当日可以再买入",
      "自检完成：全部正常",
      "已保存 3 项默认限额，新建角色时按新值生效",
    ],
  );
  assert.ok(sink.toasts.every((toast) => toast.level === "success"));

  // 失败不弹 toast，错误留给弹窗/卡内联（旧页口径）
  toggle.onError(httpError("冲突", 409), { enabled: true, reason: "x" });
  clear.onError(httpError("无权限", 403), { id: 7, note: "x" });
  assert.equal(sink.toasts.length, 5, "失败不弹 error toast");
});

test("风控 mutation 载荷：置位/解除/自检参数与旧页一致，初始无 dirty 时保存不发更新", async () => {
  const { sink } = renderRiskPage();
  const [toggle, clear, selfCheck, saveQuota] = sink.mutations;

  await toggle.mutationFn({ enabled: true, reason: "事故说明" });
  await toggle.mutationFn({ enabled: false, reason: "解除依据" });
  await clear.mutationFn({ id: 7, note: "核查结论" });
  await selfCheck.mutationFn(undefined);
  const saved = await saveQuota.mutationFn(undefined);

  assert.equal(saved, 0);
  assert.deepEqual(sink.calls, [
    ["setAdminKillSwitch", true, "事故说明"],
    ["setAdminKillSwitch", false, "解除依据"],
    ["clearAdminRiskBreaker", 7, "核查结论"],
    ["runAdminRiskChecks"],
  ]);
});

test("风控 mutation 生效后失效键与 useAdminMutation 映射一致", async () => {
  const { adminInvalidationKeys } = await import("../api/invalidate.ts");
  const { sink } = renderRiskPage();
  const [toggle, clear, selfCheck, saveQuota] = sink.mutations;
  assert.equal(toggle.onSuccess.length, 2);
  assert.deepEqual(adminInvalidationKeys("risk.setKillSwitch"), [
    qk.risk.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
  assert.deepEqual(adminInvalidationKeys("risk.clearBreaker"), [
    qk.risk.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
  assert.deepEqual(adminInvalidationKeys("risk.runChecks"), [
    qk.risk.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
  assert.deepEqual(adminInvalidationKeys("config.update"), [
    qk.config.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
  await clear.onSuccess({}, { id: 1, note: "" });
  await selfCheck.onSuccess({ status: "ok", checks: [] }, undefined);
  await saveQuota.onSuccess(1, undefined);
});
