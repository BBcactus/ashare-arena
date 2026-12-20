/**
 * T1.6 数据接口页（`/admin-v2/datasources`）SSR 渲染 + 纯函数测试。
 *
 * 覆盖验收点（plan §3 parity #13）：
 * - 路由卡（`SourceRoutingCard` v2 重写）：模式切换、源×能力开关、优先级提示走 Tooltip 而非 `title`；
 * - 端点列表：筛选（q/source 进 URL）、`?endpoint=` 同步详情、只读权限隐藏写操作；
 * - 四态：加载骨架 / 错误带 request_id / 旧数据保留 + 过期提示 / 空态（区分搜索与数据源）；
 * - 行可点 + 键盘（`tabindex=0` + `aria-label`）+ 移动端卡片降级（`data-mobile-layout="cards"`）；
 * - 编辑从串行 4 个 Dialog 收敛为 FormSheet + ConfirmDialog + 结果区：
 *   表单初始无改动时提交禁用、无 `title` 唯一解释、打开时不弹 Dialog；
 * - 纯函数：缺失值不给 0（`—`）、降级链顺序、草稿 diff 与 `old` 取 stored、校验区间；
 * - 启用/暂停开关：`planDatasourceToggle` 文案/请求体/toast、403 失败内联文案与 `ConfirmDialog` 接线
 *   （等价旧 `admin-config-live.test.ts` 的 `DatasourceToggleConfirm` 断言）。
 *
 * SSR 桩：Sheet / Dialog / Tooltip / Switch 与 `@/lib/admin-api`（不发请求、不触 mutation）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement } from "react";
import { query, renderSsr, stubSsrModule } from "./helpers/index.ts";
import type { AdminDatasourceItem, AdminDatasourceList } from "@/lib/admin-api";
import type { AdminRoutingInfo, AdminSourceList } from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function stub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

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
  "@/components/ui/switch",
  `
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

stub(
  "@/lib/admin-api",
  `
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: () => Promise.reject(new Error("SSR 桩不应取数")),
};
export function listAdminDatasources() { return Promise.reject(new Error("SSR stub")); }
export function getAdminDatasourceHealth() { return Promise.reject(new Error("SSR stub")); }
export function updateAdminDatasource() { return Promise.reject(new Error("SSR stub")); }
export function probeAdminDatasource() { return Promise.reject(new Error("SSR stub")); }
export function runAdminDatasource() { return Promise.reject(new Error("SSR stub")); }
export function getAdminRouting() { return Promise.reject(new Error("SSR stub")); }
export function setAdminRouting() { return Promise.reject(new Error("SSR stub")); }
export function listAdminSources() { return Promise.reject(new Error("SSR stub")); }
export function updateAdminSourceCapability() { return Promise.reject(new Error("SSR stub")); }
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
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

stub(
  "sonner",
  `
export const toast = {
  success() {},
  error() {},
};
`,
);

const { qk } = await import("../api/query-keys.ts");
const { DatasourcesPage } = await import("../pages/datasources/DatasourcesPage.tsx");
const { SourceRoutingCard } = await import("../pages/datasources/SourceRoutingCard.tsx");
const { EndpointEditSheet } = await import("../pages/datasources/EndpointEditSheet.tsx");
const { EndpointDetailSheet } = await import("../pages/datasources/EndpointDetailSheet.tsx");
const { ConfirmDialog } = await import("../ui/confirm-dialog.tsx");
const { planDatasourceToggle } = await import("../../lib/datasource-toggle.ts");
const { adminErrorMessage } = await import("../../lib/admin-errors.ts");
const model = await import("../pages/datasources/datasource-model.ts");

// ---------------------------------------------------------------------------
// 夹具
// ---------------------------------------------------------------------------

const NOW = 1_800_000_000_000;

const SUPER_ADMIN = { role: { name: "super_admin" }, permissions: ["*"] };
const READ_ONLY = { role: { name: "auditor" }, permissions: ["datasource:endpoint:read"] };

function serverError(message = "boom", requestId = "req-597"): Error {
  return Object.assign(new Error(message), { status: 500, request_id: requestId });
}

function makeItem(overrides: Partial<AdminDatasourceItem> = {}): AdminDatasourceItem {
  return {
    id: "auction_process",
    source: "eastmoney",
    source_label: "东方财富",
    kind: "竞价过程",
    description: "竞价过程帧",
    url: "https://push2.eastmoney.com/api/qt/stock/get",
    schedule: "interval",
    schedule_label: "每 30 秒",
    weekly: false,
    at: null,
    job_names: ["auction_process"],
    stored: { enabled: false, interval_seconds: 300 },
    effective: {
      enabled: false,
      interval_seconds: 300,
      timeout_ms: 5000,
      max_retries: 2,
      degradation: ["tencent", "sina"],
    },
    defaults: {
      enabled: false,
      interval_seconds: 300,
      timeout_ms: 5000,
      max_retries: 2,
      degradation: [],
    },
    editable: ["enabled", "interval_seconds", "timeout_ms", "max_retries", "degradation"],
    limits: {
      interval_seconds: { min: 60, reason: "1 分钟 1 次" },
      timeout_ms: { min: 1000, max: 60000 },
      max_retries: { min: 0, max: 5 },
      degradation: { options: ["eastmoney", "tencent", "sina"] },
    },
    config_keys: {
      enabled: "collection.auction_process.enabled",
      interval_seconds: "collection.auction_process.interval_seconds",
    },
    note: "仅在 09:15–09:25 运行",
    health: {
      state: "never",
      job: null,
      jobs: ["auction_process"],
      started_at: null,
      finished_at: null,
      duration_ms: null,
      result: null,
      error: null,
      last_success_at: null,
    },
    ...overrides,
  } as AdminDatasourceItem;
}

function makeTencentItem(overrides: Partial<AdminDatasourceItem> = {}): AdminDatasourceItem {
  return makeItem({
    id: "index_quote",
    source: "tencent",
    source_label: "腾讯",
    kind: "指数实时",
    description: "指数实时行情",
    schedule: "interval",
    schedule_label: "每 3 秒",
    job_names: ["index_quote"],
    stored: { enabled: true },
    effective: {
      enabled: true,
      interval_seconds: 3,
      timeout_ms: 2000,
      max_retries: 1,
      degradation: ["sina"],
    },
    defaults: { enabled: true, interval_seconds: 3, timeout_ms: 2000, max_retries: 1 },
    editable: ["enabled", "interval_seconds", "timeout_ms", "max_retries", "degradation"],
    limits: {
      timeout_ms: { min: 1000, max: 60000 },
      max_retries: { min: 0, max: 5 },
      degradation: { options: ["eastmoney", "tencent", "sina"] },
    },
    config_keys: { enabled: "collection.index_quote.enabled" },
    note: null,
    health: {
      state: "ok",
      job: "index_quote",
      jobs: ["index_quote"],
      started_at: "2026-12-18T02:00:00Z",
      finished_at: "2026-12-18T02:00:00.128Z",
      duration_ms: 128,
      result: { rows: 12 },
      error: null,
      last_success_at: "2026-12-18T02:00:00Z",
    },
    ...overrides,
  } as Partial<AdminDatasourceItem>);
}

function makeList(items?: AdminDatasourceItem[]): AdminDatasourceList {
  return {
    items: items ?? [makeItem(), makeTencentItem()],
    sources: [
      { id: "eastmoney", label: "东方财富" },
      { id: "tencent", label: "腾讯" },
    ],
    schedules: [
      { id: "interval", label: "定时" },
      { id: "daily", label: "日频" },
    ],
    health_baseline: "health-v2",
    as_of: "2026-12-18T02:00:00Z",
  } as AdminDatasourceList;
}

function makeHealthBoard(): unknown {
  return {
    items: [],
    scheduler: {
      enabled: true,
      force_session: false,
      interval_seconds: 30,
      running: ["auction_process"],
      done: {},
      server_time: "2026-12-18T02:00:00Z",
    },
    health_baseline: "health-v2",
    as_of: "2026-12-18T02:00:00Z",
  };
}

function makeRouting(overrides: Partial<AdminRoutingInfo> = {}): AdminRoutingInfo {
  return {
    mode: "legacy",
    stored_mode: null,
    router_ready: true,
    capabilities: ["quote"],
    modes: ["legacy", "routed"],
    note: "",
    ...overrides,
  } as AdminRoutingInfo;
}

function makeSources(): AdminSourceList {
  return {
    items: [
      {
        name: "eastmoney",
        label: "东方财富",
        enabled: true,
        priority: 1,
        capabilities: [
          {
            capability: "quote",
            enabled: true,
            priority: 1,
            equivalence: "A股行情",
            limitations: [],
            min_rows: null,
            allow_empty: false,
          },
        ],
        health: [
          {
            capability: "quote",
            status: "ok",
            consecutive_failures: 0,
            consecutive_successes: 3,
            latency_ms_ewma: 120,
            last_ok_at: "2026-12-18T01:59:00Z",
            last_error_at: null,
            last_error_kind: null,
            cooldown_until: null,
            switches_24h: 0,
          },
        ],
        health_note: "",
      },
      {
        name: "tencent",
        label: "腾讯",
        enabled: true,
        priority: 2,
        capabilities: [
          {
            capability: "quote",
            enabled: false,
            priority: 2,
            equivalence: "A股行情",
            limitations: [],
            min_rows: null,
            allow_empty: false,
          },
        ],
        health: [
          {
            capability: "quote",
            status: "cooling",
            consecutive_failures: 2,
            consecutive_successes: 0,
            latency_ms_ewma: null,
            last_ok_at: null,
            last_error_at: "2026-12-18T01:50:00Z",
            last_error_kind: "timeout",
            cooldown_until: "2026-12-18T02:05:00Z",
            switches_24h: 1,
          },
        ],
        health_note: "",
      },
    ],
    routes: [
      {
        capability: "quote",
        sources: ["eastmoney", "tencent"],
        enabled_sources: ["eastmoney"],
      },
    ],
    as_of: "2026-12-18T02:00:00Z",
    health_baseline: "health-v2",
  } as AdminSourceList;
}

interface QueryOverrides {
  me?: unknown;
  list?: unknown;
  health?: unknown;
  routing?: unknown;
  sources?: unknown;
}

function baseQueries(overrides: QueryOverrides = {}): Array<[unknown, unknown]> {
  return [
    [
      ["admin", "me"],
      overrides.me ?? query(SUPER_ADMIN, { dataUpdatedAt: NOW }),
    ],
    [qk.datasources.list(), overrides.list ?? query(makeList(), { dataUpdatedAt: NOW })],
    [
      qk.datasources.health(),
      overrides.health ?? query(makeHealthBoard(), { dataUpdatedAt: NOW }),
    ],
    [qk.datasources.routing(), overrides.routing ?? query(makeRouting(), { dataUpdatedAt: NOW })],
    [qk.datasources.sources(), overrides.sources ?? query(makeSources(), { dataUpdatedAt: NOW })],
  ];
}

function renderPage(options: {
  readonly entries?: string[];
  readonly overrides?: QueryOverrides;
} = {}): string {
  return renderSsr(createElement(DatasourcesPage), {
    initialEntries: options.entries ?? ["/admin-v2/datasources"],
    queries: baseQueries(options.overrides),
  });
}

function buttonContaining(html: string, text: string): string {
  const buttons = html.match(/<button[^>]*>[\s\S]*?<\/button>/g) ?? [];
  const found = buttons.find((button) => button.includes(text));
  assert.ok(found, `找不到包含「${text}」的按钮：${html.slice(0, 800)}`);
  return found;
}

function hasAttr(tag: string, attr: string): boolean {
  return new RegExp(`\\s${attr}(=|\\s|>)`).test(tag);
}

// ---------------------------------------------------------------------------
// 纯函数：缺失值、降级链、草稿 diff、校验
// ---------------------------------------------------------------------------

test("缺失/非法数值一律展示「—」，不冒充 0", () => {
  assert.equal(model.formatSeconds(undefined), "—");
  assert.equal(model.formatSeconds(0), "—");
  assert.equal(model.formatSeconds(45), "45s");
  assert.equal(model.formatSeconds(300), "5min");
  assert.equal(model.formatSeconds(3600), "1h");
  assert.equal(model.formatMilliseconds(null), "—");
  assert.equal(model.formatMilliseconds(undefined), "—");
  assert.equal(model.formatMilliseconds(Number.NaN), "—");
  assert.equal(model.formatMilliseconds(129.6), "130ms");
  assert.equal(model.formatCount(null), "—");
  assert.equal(model.formatCount(""), "—");
  assert.equal(model.formatCount(0), "0");
  assert.equal(model.formatCount("abc"), "—");
  assert.equal(model.formatParamValue("degradation", []), "—");
  assert.equal(model.formatParamValue("enabled", true), "开");
  assert.equal(model.formatParamValue("degradation", ["eastmoney", "tencent"]), "东财→腾讯");
});

test("降级链文案：有链时源→链，没链时退回备注/无备用源", () => {
  const item = makeItem();
  assert.equal(model.chainText(item), "东财→腾讯→新浪");
  const noChain = makeItem({
    effective: { ...item.effective, degradation: [] },
    note: "无备用源配置",
  });
  assert.equal(model.chainText(noChain), "无备用源配置");
  const noNote = makeItem({
    effective: { ...item.effective, degradation: [] },
    note: null,
  });
  assert.equal(model.chainText(noNote), "无备用源");
  assert.equal(model.healthLabel("on_demand"), "按需调用");
  assert.equal(model.healthLabel("weird"), "weird");
  assert.equal(model.healthTone("ok"), "success");
  assert.equal(model.healthTone("error"), "danger");
  assert.equal(model.healthTone("unknown"), "neutral");
});

test("降级链勾选保持数据源固定顺序，只决定在不在链上", () => {
  const options = ["eastmoney", "tencent", "sina"];
  assert.deepEqual(model.toggleDegradationOption(["sina"], "tencent", options), [
    "tencent",
    "sina",
  ]);
  assert.deepEqual(model.toggleDegradationOption(["tencent", "sina"], "tencent", options), [
    "sina",
  ]);
  assert.deepEqual(model.toggleDegradationOption([], "eastmoney", options), ["eastmoney"]);
});

test("buildDatasourcePayload 只比较 editable 字段，old 取 stored（未覆盖为 null）", () => {
  const item = makeItem({
    editable: ["enabled", "interval_seconds", "timeout_ms"],
  });
  const draft = { ...model.draftOf(item), enabled: true, timeout_ms: 8000 };
  const payload = model.buildDatasourcePayload(item, draft);
  assert.deepEqual(payload.params, { enabled: true, timeout_ms: 8000 });
  assert.deepEqual(payload.old, { enabled: false, timeout_ms: null });
  assert.deepEqual(
    payload.changes.map((change) => change.param),
    ["enabled", "timeout_ms"],
  );
  assert.equal(payload.changes[0].from, false);
  assert.equal(payload.changes[0].to, true);

  // 草稿改了不在 editable 里的字段也不能提交。
  const locked = makeItem({ editable: ["timeout_ms"] });
  const lockedDraft = { ...model.draftOf(locked), enabled: true };
  assert.deepEqual(model.buildDatasourcePayload(locked, lockedDraft).params, {});
});

test("草稿校验：间隔低于下限、超时越界、时点必填与区间", () => {
  const item = makeItem({
    editable: ["enabled", "interval_seconds", "at", "timeout_ms"],
    effective: {
      enabled: false,
      interval_seconds: 300,
      at: "15:30",
      timeout_ms: 5000,
      max_retries: 2,
      degradation: [],
    },
    limits: {
      interval_seconds: { min: 60, reason: "1 分钟 1 次" },
      timeout_ms: { min: 1000, max: 60000 },
      at: { min: "15:05", max: "23:59" },
    },
  });
  const base = model.draftOf(item);
  const ok = model.validateDatasourceDraft(item, base);
  assert.equal(ok.any, false);

  const lowInterval = model.validateDatasourceDraft(item, { ...base, interval_seconds: 30 });
  assert.equal(lowInterval.interval_seconds, "1 分钟 1 次");

  const badTimeout = model.validateDatasourceDraft(item, { ...base, timeout_ms: 500 });
  assert.equal(badTimeout.timeout_ms, "超时需在 1000–60000 毫秒之间");

  const noAt = model.validateDatasourceDraft(item, { ...base, at: "" });
  assert.equal(noAt.at, "请选择时点");
  const earlyAt = model.validateDatasourceDraft(item, { ...base, at: "09:00" });
  assert.ok(earlyAt.at?.includes("时点需在"));

  // at 不在 editable 时不再校验时点（比如 interval 端点）。
  const noAtEditable = makeItem({ editable: ["timeout_ms"], limits: { at: { min: "15:05" } } });
  const ignored = model.validateDatasourceDraft(noAtEditable, { ...model.draftOf(noAtEditable), at: "" });
  assert.equal(ignored.at, null);
});

test("atPointText：weekly 与 at limit 提示", () => {
  const daily = makeItem({
    schedule: "daily",
    schedule_label: "每日",
    weekly: true,
    at: "16:00",
    limits: { at: { min: "15:05", max: "23:59" } },
  });
  assert.equal(model.atPointText(daily), "每周 16:00（不早于 15:05，不晚于 23:59）");
  const weeklyNoMax = makeItem({
    schedule: "daily",
    weekly: true,
    at: "15:05",
    limits: { at: { min: "15:05" } },
  });
  assert.equal(model.atPointText(weeklyNoMax), "每周 15:05（不早于 15:05，可往后调）");
});

// ---------------------------------------------------------------------------
// 数据接口页 SSR
// ---------------------------------------------------------------------------

test("数据接口页：标题/内链/端点表/操作/健康 Tooltip 都在，且不用 title 做唯一解释", () => {
  const html = renderPage();
  assert.ok(html.includes("数据接口"));
  assert.ok(html.includes("竞价过程帧"));
  assert.ok(html.includes("index_quote"));
  assert.ok(html.includes("已暂停"));
  assert.ok(html.includes("已启用"));
  assert.ok(html.includes("默认关"));
  assert.ok(html.includes("默认开"));
  assert.ok(html.includes("运行中 auction_process"));
  assert.ok(html.includes("/admin-v2/config"));
  assert.ok(html.includes("配置中心"));
  assert.ok(html.includes("东财→腾讯→新浪"));
  assert.ok(html.includes("5min"));
  assert.ok(html.includes("5000ms / 2"));
  assert.ok(html.includes("还没有成功记录"));
  assert.ok(html.includes("成功于"));

  // 操作按钮靠 aria-label + Tooltip，不用 title 当唯一解释。
  for (const label of ["探活", "触发采集", "暂停", "编辑"]) {
    assert.ok(
      new RegExp(`aria-label="${label}"`).test(html),
      `缺少 aria-label="${label}" 的操作按钮`,
    );
    assert.ok(!html.includes(`title="${label}"`), `操作按钮不应使用 title="${label}"`);
  }
  assert.ok(!html.includes('title="探活：调一次上游，不写库"'));
  assert.ok(!html.includes('title="暂停端点"'));
  assert.ok(!html.includes('title="编辑参数"'));
  assert.ok(html.includes('data-stub="tooltip-content"'));
  assert.ok(html.includes("探活：调一次上游，不写库"));
  assert.ok(html.includes("健康基线：health-v2"));

  // 只读提示与数据行都在。
  assert.ok(html.includes("采集端点"));
  assert.ok(html.includes("共 2 条"));
});

test("数据接口页：?endpoint= 打开详情 Sheet（参数四列/限制提示/最近一次/配置键）", () => {
  const html = renderPage({ entries: ["/admin-v2/datasources?endpoint=auction_process"] });
  assert.ok(html.includes('data-slot="detail-sheet-body"'));
  assert.ok(html.includes("竞价过程帧"));
  assert.ok(html.includes("https://push2.eastmoney.com/api/qt/stock/get"));
  assert.ok(html.includes("1 分钟 1 次"));
  assert.ok(html.includes("超时区间"));
  assert.ok(html.includes("未运行"));
  assert.ok(html.includes("还没有成功记录"));
  assert.ok(html.includes("配置键"));
  assert.ok(html.includes("collection.auction_process.enabled"));
  assert.ok(html.includes("参数（生效 / 覆盖 / 默认）"));
  assert.ok(html.includes("详情已打开"));
});

test("数据接口页：?endpoint= 指向不存在的 id 给空态，不白屏也不写 0", () => {
  const html = renderPage({ entries: ["/admin-v2/datasources?endpoint=missing_endpoint"] });
  assert.ok(html.includes("未找到采集端点「missing_endpoint」"));
  assert.ok(html.includes('data-slot="empty-state"'));
});

test("数据接口页：搜索 q 与 source 筛选由 URL 驱动，空态区分搜索/数据源", () => {
  const searchMiss = renderPage({ entries: ["/admin-v2/datasources?q=不存在的端点"] });
  assert.ok(searchMiss.includes("没有匹配「不存在的端点」的采集端点"));
  assert.ok(searchMiss.includes("清除搜索"));
  assert.ok(!searchMiss.includes('aria-label="查看端点详情 竞价过程帧'));
  assert.ok(!searchMiss.includes('aria-label="查看端点详情 指数实时行情'));

  const searchHit = renderPage({ entries: ["/admin-v2/datasources?q=指数实时"] });
  assert.ok(searchHit.includes('aria-label="查看端点详情 指数实时行情'));
  assert.ok(!searchHit.includes('aria-label="查看端点详情 竞价过程帧'));

  const bySource = renderPage({ entries: ["/admin-v2/datasources?source=tencent"] });
  assert.ok(bySource.includes('aria-label="查看端点详情 指数实时行情'));
  assert.ok(!bySource.includes('aria-label="查看端点详情 竞价过程帧'));
  assert.ok(bySource.includes("共 1 条"));

  const sourceEmpty = makeList([makeItem()]);
  const noItemsForSource = renderPage({
    entries: ["/admin-v2/datasources?source=tencent"],
    overrides: { list: query(sourceEmpty, { dataUpdatedAt: NOW }) },
  });
  assert.ok(noItemsForSource.includes("该数据源下没有采集端点"));
  assert.ok(noItemsForSource.includes("查看全部数据源"));
});

test("数据接口页：只读管理员（仅 datasource:endpoint:read）看不到探活/触发采集/暂停/编辑", () => {
  const html = renderPage({
    overrides: { me: query(READ_ONLY, { dataUpdatedAt: NOW }) },
  });
  assert.ok(html.includes("竞价过程帧"));
  for (const label of ["探活", "触发采集", "暂停", "恢复", "编辑"]) {
    assert.ok(!html.includes(`aria-label="${label}"`), `只读管理员不应看到「${label}」`);
  }
  // 路由卡仍显示，但写按钮禁用。
  assert.ok(html.includes("数据源路由"));
});

test("数据接口页：首屏加载显示骨架，空列表显示空态", () => {
  const loading = renderPage({
    overrides: {
      list: query(undefined, {
        data: undefined,
        status: "pending",
        isLoading: true,
        isPending: true,
        isSuccess: false,
      }),
    },
  });
  assert.ok(loading.includes('data-slot="table-skeleton"'));
  assert.ok(loading.includes('data-state="loading"'));

  const empty = renderPage({
    overrides: {
      list: query(makeList([]), { dataUpdatedAt: NOW }),
    },
  });
  assert.ok(empty.includes("暂无采集端点"));
  assert.ok(empty.includes('data-state="empty"'));
});

test("数据接口页：首屏错误显示 ErrorState + request_id + 重试", () => {
  const html = renderPage({
    overrides: {
      list: query(undefined, {
        data: undefined,
        status: "error",
        error: serverError("boom", "req-list-500"),
        isError: true,
        isSuccess: false,
      }),
      health: query(undefined, {
        data: undefined,
        status: "error",
        error: serverError("boom", "req-health-500"),
        isError: true,
        isSuccess: false,
      }),
    },
  });
  assert.ok(html.includes('data-slot="error-state"'));
  assert.ok(html.includes("服务暂时不可用，请稍后重试"));
  assert.ok(html.includes("请求 ID：req-list-500"));
  assert.ok(html.includes("重试"));
  // 健康快照加载失败也单独给错误条，而不是把整页吞掉。
  assert.ok(html.includes('data-slot="datasources-scheduler-error"'));
  assert.ok(html.includes("健康数据加载失败"));
});

test("数据接口页：轮询失败但已有旧数据时保留旧行 + 过期提示", () => {
  const html = renderPage({
    overrides: {
      list: query(makeList(), {
        dataUpdatedAt: NOW,
        isError: true,
        error: serverError("boom", "req-stale"),
      }),
    },
  });
  assert.ok(html.includes('data-slot="datasources-stale-error"'));
  assert.ok(html.includes("数据可能不是最新"));
  assert.ok(html.includes("服务暂时不可用，请稍后重试"));
  assert.ok(html.includes("下面仍是上次的结果"));
  // 旧数据仍在表里。
  assert.ok(html.includes("竞价过程帧"));
  assert.ok(html.includes("指数实时行情"));
});

test("数据接口页：行可点/键盘可达，操作列 sticky，桌面表 + 移动端卡片降级", () => {
  const html = renderPage();
  // 行 tabindex=0 + aria-label 供键盘 Enter/Space 打开详情。
  assert.ok(
    /<tr[^>]*tabindex="0"[^>]*aria-label="查看端点详情 竞价过程帧（auction_process）"/.test(html) ||
      /<tr[^>]*aria-label="查看端点详情 竞价过程帧（auction_process）"[^>]*tabindex="0"/.test(html),
    `端点行应可键盘聚焦并带 aria-label：${html.slice(0, 1200)}`,
  );
  assert.ok(html.includes('data-mobile-layout="cards"'));
  assert.ok(html.includes('data-slot="data-table-table"'));
  assert.ok(html.includes('data-slot="data-table-cards"'));
  // 卡片里操作按钮也在（移动端不会只剩展示不能操作）。
  const cards = html.slice(html.indexOf('data-slot="data-table-cards"'));
  assert.ok(cards.includes('aria-label="探活"'));
  assert.ok(cards.includes('aria-label="编辑"'));
  // sticky 操作列。
  assert.ok(/<th[^>]*class="[^"]*sticky right-0/.test(html));
  assert.ok(/<td[^>]*class="[^"]*sticky right-0/.test(html));
});

// ---------------------------------------------------------------------------
// 路由卡（v2 重写）
// ---------------------------------------------------------------------------

test("SourceRoutingCard：模式徽标、Tooltip 健康/优先级、设为首选禁用与冷却标记", () => {
  const html = renderSsr(createElement(SourceRoutingCard, { canWrite: true }), {
    router: false,
    queries: baseQueries(),
  });
  assert.ok(html.includes("数据源路由"));
  assert.ok(html.includes("模式 legacy"));
  assert.ok(html.includes("固定兜底链（legacy）"));
  assert.ok(html.includes("自动换源（routed）"));
  assert.ok(html.includes("当前为 legacy：下面调整的优先级/开关在切到 routed 后才参与选路"));
  assert.ok(html.includes("个股行情"));
  assert.ok(html.includes("quote"));
  assert.ok(html.includes("无可用源") === false);
  assert.ok(html.includes("A股行情"));
  // Tooltip 取代 title 唯一解释。
  assert.ok(html.includes('data-stub="tooltip-content"'));
  assert.ok(html.includes("优先级 1 · 健康 ok · 等价性 A股行情 · 点击停用"));
  assert.ok(html.includes("健康 cooling"));
  assert.ok(html.includes("最近错误 timeout"));
  assert.ok(html.includes("⏸"));
  const buttons = html.match(/<button[^>]*>[\s\S]*?<\/button>/g) ?? [];
  for (const button of buttons) {
    assert.ok(!hasAttr(button, "title") || button.includes("刷新") === false);
  }
  // 源开关按钮无 title。
  for (const button of buttons.filter((item) => item.includes("eastmoney") || item.includes("tencent"))) {
    assert.ok(!hasAttr(button, "title"), `源开关不应有 title：${button}`);
  }
  // 当前首选已是 eastmoney，所以「设为首选」禁用。
  const moveFirst = buttonContaining(html, "设为首选");
  assert.ok(hasAttr(moveFirst, "disabled"));
});

test("SourceRoutingCard：只读/路由器未装配时按钮禁用并提示原因", () => {
  const html = renderSsr(createElement(SourceRoutingCard, { canWrite: false }), {
    router: false,
    queries: baseQueries({
      routing: query(
        makeRouting({ router_ready: false, mode: "routed", note: "routed：按健康与优先级换源" }),
        { dataUpdatedAt: NOW },
      ),
    }),
  });
  assert.ok(html.includes("模式 routed"));
  assert.ok(html.includes("路由器未装配（检查 SOURCE_ROUTED_CAPABILITIES），只能停在当前模式"));
  assert.ok(html.includes("routed：按健康与优先级换源"));
  assert.ok(!html.includes("设为首选"));
  const legacy = buttonContaining(html, "固定兜底链（legacy）");
  assert.ok(hasAttr(legacy, "disabled"));
  const routed = buttonContaining(html, "自动换源（routed）");
  assert.ok(hasAttr(routed, "disabled"));
});

test("SourceRoutingCard：空能力列表走组件化空态，加载走骨架", () => {
  const empty = renderSsr(createElement(SourceRoutingCard, { canWrite: true }), {
    router: false,
    queries: baseQueries({
      sources: query({ ...makeSources(), routes: [], items: [] }, { dataUpdatedAt: NOW }),
    }),
  });
  assert.ok(empty.includes("还没有可路由的能力（源目录为空）"));
  assert.ok(empty.includes('data-slot="empty-state"'));

  const loading = renderSsr(createElement(SourceRoutingCard, { canWrite: true }), {
    router: false,
    queries: baseQueries({
      sources: query(undefined, {
        data: undefined,
        status: "pending",
        isLoading: true,
        isPending: true,
        isSuccess: false,
      }),
    }),
  });
  assert.ok(loading.includes("正在加载数据源路由"));
});

// ---------------------------------------------------------------------------
// 编辑 Sheet：FormSheet + ConfirmDialog + 结果区
// ---------------------------------------------------------------------------

test("EndpointEditSheet：FormSheet 打开、只渲染可编辑字段、无改动时保存禁用、不弹串行 Dialog", () => {
  const item = makeItem({
    editable: ["enabled", "interval_seconds", "timeout_ms", "max_retries", "degradation"],
  });
  const html = renderSsr(createElement(EndpointEditSheet, { open: true, item, onOpenChange() {} }), {
    queries: baseQueries(),
  });
  assert.ok(html.includes('data-slot="form-sheet"'));
  assert.ok(html.includes('data-slot="form-sheet-form"'));
  assert.ok(html.includes("竞价过程帧"));
  assert.ok(html.includes("collection.auction_process.enabled"));
  assert.ok(html.includes("启用"));
  assert.ok(html.includes("间隔（秒）"));
  assert.ok(html.includes("超时（毫秒）"));
  assert.ok(html.includes("重试次数"));
  assert.ok(html.includes("降级链"));
  assert.ok(html.includes("1 分钟 1 次"));
  assert.ok(html.includes("可留空"));
  // at 不可编辑 → 不出现时点字段。
  assert.ok(!html.includes(">时点<"));
  // 初始无改动：保存禁用，未进入确认 Dialog，也没有结果区。
  const save = buttonContaining(html, "保存");
  assert.ok(hasAttr(save, "disabled"));
  assert.ok(!html.includes("确认修改 竞价过程帧"));
  assert.ok(!html.includes('data-slot="endpoint-edit-result"'));
  assert.ok(!html.includes('data-stub="dialog-content"'));
  // 不靠 title 解释。
  assert.ok(!html.includes("title="));
});

test("EndpointEditSheet：关闭状态不渲染内容（仅一次打开，不叠加旧 Dialog）", () => {
  const item = makeItem();
  const html = renderSsr(createElement(EndpointEditSheet, { open: false, item, onOpenChange() {} }), {
    queries: baseQueries(),
  });
  assert.equal(html, "");
});

test("EndpointDetailSheet：loading 骨架 / 无记录空态 / 详情正文", () => {
  const loading = renderSsr(
    createElement(EndpointDetailSheet, {
      open: true,
      endpointId: "auction_process",
      item: null,
      isLoading: true,
      onOpenChange() {},
    }),
    { queries: baseQueries() },
  );
  assert.ok(loading.includes('data-slot="table-skeleton"'));

  const missing = renderSsr(
    createElement(EndpointDetailSheet, {
      open: true,
      endpointId: "auction_process",
      item: null,
      onOpenChange() {},
    }),
    { queries: baseQueries() },
  );
  assert.ok(missing.includes("未找到采集端点「auction_process」"));

  const item = makeItem({
    health: {
      state: "ok",
      job: "auction_process",
      jobs: ["auction_process"],
      started_at: "2026-12-18T02:00:00Z",
      finished_at: "2026-12-18T02:00:00.128Z",
      duration_ms: 128,
      result: { rows: 12 },
      error: null,
      last_success_at: "2026-12-18T02:00:00Z",
    },
  });
  const detail = renderSsr(
    createElement(EndpointDetailSheet, {
      open: true,
      endpointId: item.id,
      item,
      onOpenChange() {},
    }),
    { queries: baseQueries() },
  );
  assert.ok(detail.includes("128ms"));
  assert.ok(detail.includes("&quot;rows&quot;: 12"));
  assert.ok(detail.includes("最近成功"));
  assert.ok(detail.includes("接口"));
  assert.ok(detail.includes("采集任务"));
  assert.ok(detail.includes("默认值"));
});

// ---------------------------------------------------------------------------
// 启用 / 暂停开关（旧 `admin-config-live.test.ts` 的 DatasourceToggleConfirm 等价覆盖）
// ---------------------------------------------------------------------------

test("planDatasourceToggle：默认关→启用（覆盖提示 + 立即生效 + 请求体）与默认开→暂停", () => {
  // 默认关、当前未启用 → 启用
  const enable = planDatasourceToggle(makeItem());
  assert.equal(enable.enabling, true);
  assert.equal(enable.actionLabel, "启用");
  assert.equal(enable.title, "启用「竞价过程」？");
  assert.equal(enable.currentLabel, "已暂停");
  assert.equal(enable.nextLabel, "已启用");
  assert.equal(enable.defaultLabel, "默认关");
  assert.equal(enable.confirmLabel, "确认启用");
  assert.match(enable.consequence, /保存后立即生效，无需重启/);
  assert.match(enable.consequence, /该项默认关闭，启用后会覆盖默认值（可在配置中心历史中回滚）。/);
  assert.equal(enable.successToast, "已启用「竞价过程」，立即生效");
  assert.equal(enable.failurePrefix, "启用失败");
  assert.deepEqual(enable.request, { params: { enabled: true }, old: { enabled: false } });

  // 默认开、当前已启用 → 暂停
  const pause = planDatasourceToggle(makeTencentItem());
  assert.equal(pause.enabling, false);
  assert.equal(pause.title, "暂停「指数实时」？");
  assert.equal(pause.currentLabel, "已启用");
  assert.equal(pause.nextLabel, "已暂停");
  assert.equal(pause.defaultLabel, "默认开");
  assert.equal(pause.confirmLabel, "确认暂停");
  assert.match(pause.consequence, /暂停后调度会跳过该端点，正在执行的一轮会跑完。/);
  assert.match(pause.consequence, /该项默认开启，暂停后会覆盖默认值（可在配置中心历史中回滚）。/);
  assert.equal(pause.successToast, "已暂停「指数实时」，后续调度跳过该端点");
  assert.equal(pause.failurePrefix, "暂停失败");
  assert.deepEqual(pause.request, { params: { enabled: false }, old: { enabled: true } });

  // stored.enabled 缺失 → old.enabled=null（不冒充 false），name 退回 description/id
  const bare = makeItem({ kind: "", description: "", stored: {}, effective: { enabled: true } });
  const barePlan = planDatasourceToggle(bare);
  assert.equal(barePlan.title, "暂停「auction_process」？");
  assert.equal(barePlan.enabling, false);
  assert.deepEqual(barePlan.request, { params: { enabled: false }, old: { enabled: null } });
});

test("数据接口开关：403 失败文案与 DatasourcesPage 确认框接线（等价旧 DatasourceToggleConfirm）", () => {
  const denied = Object.assign(new Error("无权限执行该操作"), { status: 403 });
  const failure = `启用失败：${adminErrorMessage(denied)}`;
  assert.equal(
    failure,
    "启用失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  );

  // 页面接线：mutation 用 planDatasourceToggle 的请求体/toast；失败不弹 toast，改写内联 error。
  const pageSource = readFileSync(
    resolve(import.meta.dirname, "../pages/datasources/DatasourcesPage.tsx"),
    "utf8",
  );
  assert.match(pageSource, /updateAdminDatasource\(item\.id, planDatasourceToggle\(item\)\.request\)/);
  assert.match(pageSource, /successToast: \(item\) => planDatasourceToggle\(item\)\.successToast/);
  assert.match(pageSource, /setToggleError\(`\$\{plan\.failurePrefix\}：\$\{adminErrorMessage\(error\)\}`\)/);
  assert.match(pageSource, /pendingLabel="处理中…"/);
  assert.match(pageSource, /error=\{toggleError\}/);
  assert.match(pageSource, /isPending=\{toggle\.isPending\}/);
});

test("数据接口开关确认框：进行中禁用、403 留在框内（role=alert）且主按钮仍可重点重试", () => {
  const onOpenChange = () => {};
  const onConfirm = () => {};
  const plan = planDatasourceToggle(makeItem());
  const impact = createElement(
    "div",
    null,
    createElement("span", null, plan.currentLabel),
    createElement("span", null, plan.nextLabel),
    createElement("span", null, plan.defaultLabel),
    createElement("p", null, plan.consequence),
  );

  const normal = renderSsr(
    createElement(ConfirmDialog, {
      open: true,
      onOpenChange,
      title: plan.title,
      impact,
      confirmLabel: plan.confirmLabel,
      pendingLabel: "处理中…",
      isPending: false,
      error: null,
      onConfirm,
    }),
    { router: false },
  );
  assert.match(normal, /启用「竞价过程」？/);
  assert.match(normal, /已暂停/);
  assert.match(normal, /已启用/);
  assert.match(normal, /默认关/);
  assert.match(normal, /保存后立即生效，无需重启/);
  assert.match(normal, /确认启用/);
  assert.match(normal, /取消/);
  assert.doesNotMatch(normal, /处理中…/);
  assert.doesNotMatch(normal, /role="alert"/);

  const failed = renderSsr(
    createElement(ConfirmDialog, {
      open: true,
      onOpenChange,
      title: plan.title,
      impact,
      confirmLabel: plan.confirmLabel,
      pendingLabel: "处理中…",
      isPending: false,
      error: `启用失败：${adminErrorMessage(Object.assign(new Error("x"), { status: 403 }))}`,
      onConfirm,
    }),
    { router: false },
  );
  assert.match(failed, /data-slot="confirm-dialog-error"/);
  assert.match(failed, /role="alert"/);
  assert.match(
    failed,
    /启用失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号/,
  );
  // 统一确认框不把主按钮改名「重试」，但故障时按钮仍可再次点击（能力等价）。
  assert.match(failed, /确认启用/);
  assert.doesNotMatch(buttonContaining(failed, "确认启用"), /disabled=""/);

  const pending = renderSsr(
    createElement(ConfirmDialog, {
      open: true,
      onOpenChange,
      title: plan.title,
      impact,
      confirmLabel: plan.confirmLabel,
      pendingLabel: "处理中…",
      isPending: true,
      error: null,
      onConfirm,
    }),
    { router: false },
  );
  assert.match(pending, /处理中…/);
  assert.ok(buttonContaining(pending, "处理中…").includes('disabled=""'));
  assert.ok(buttonContaining(pending, "取消").includes('disabled=""'));
});
