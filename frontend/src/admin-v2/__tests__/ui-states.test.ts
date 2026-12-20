/**
 * T0.4 设计系统 A（状态与信息呈现）的 SSR 渲染测试。
 *
 * 全部走 `renderToStaticMarkup`（无 DOM、无新依赖），按验收点覆盖：
 * - 六态文案 / `role="alert"` / 重试回调（组件函数直接调用于回调断言，SSR 不挂事件）；
 * - `StatusBadge` 五套 tone 映射（含 `running` 旋转动画点）与未知值回落；
 * - `KpiCard` 带 `href` 时为链接、无 `href` 时不是；
 * - `LastUpdated` 过期徽标阈值（严格超过 2× 间隔）、`<time dateTime>`、刷新按钮可访问名；
 * - `PageHeader` 只按 props 布局（主按钮数量由调用方遵守，测试只覆盖 props 渲染）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync, statSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";
import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "../..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      context.parentURL?.startsWith("file:") &&
      !/\.[A-Za-z0-9]+$/.test(specifier)
    ) {
      const base = resolve(dirname(fileURLToPath(context.parentURL)), specifier);
      const path = [
        base,
        `${base}.tsx`,
        `${base}.ts`,
        `${base}/index.tsx`,
        `${base}/index.ts`,
      ].find((candidate) => existsSync(candidate) && statSync(candidate).isFile());
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) {
      return {
        format: "module",
        shortCircuit: true,
        source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
          compilerOptions: {
            jsx: ts.JsxEmit.ReactJSX,
            module: ts.ModuleKind.ESNext,
            target: ts.ScriptTarget.ES2022,
          },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const { Button } = await import("@/components/ui/button");
const {
  CardSkeleton,
  EmptyState,
  ErrorState,
  ForbiddenInline,
  InvalidFilterState,
  TableSkeleton,
  UpdatingNotice,
} = await import("../ui/states.tsx");
const {
  AsyncContent,
  asyncErrorRequestId,
  asyncErrorStatus,
  defaultIsEmptyData,
} = await import("../ui/async-content.tsx");
const {
  STATUS_BADGE_CLASS,
  STATUS_DOT_CLASS,
  STATUS_TONES,
  StatusBadge,
  isStatusTone,
  statusToneOf,
} = await import("../ui/status-badge.tsx");
const { KpiCard } = await import("../ui/kpi-card.tsx");
const {
  BAR_LIST_DEFAULT_LIMIT,
  BarList,
  barWidthPercent,
  visibleBarItems,
} = await import("../ui/bar-list.tsx");
const { PROGRESS_BASELINE_PCT, ProgressMeter } = await import("../ui/progress-meter.tsx");
const { KeyValueList } = await import("../ui/key-value-list.tsx");
const {
  LAST_UPDATED_DEFAULT_INTERVAL_MS,
  LastUpdated,
  isLastUpdatedStale,
} = await import("../ui/last-updated.tsx");
const { PageHeader } = await import("../ui/page-header.tsx");
const {
  PAGE_TABS_DEFAULT_PARAM,
  PageTabs,
  pageTabSearch,
  tabFromSearch,
} = await import("../ui/page-tabs.tsx");
const { AuditTrail } = await import("../ui/audit-trail.tsx");

type StatusTone = import("../ui/status-badge.tsx").StatusTone;
type AgentList = { readonly items: readonly { readonly id: string }[] };
type AsyncContentProps = import("../ui/async-content.tsx").AsyncContentProps<AgentList>;
type AsyncSnapshot = import("../ui/async-content.tsx").AsyncQuerySnapshot<AgentList>;

type AnyProps = Record<string, unknown>;

function renderDirect<P extends object>(Component: React.ComponentType<P>, props: P): string {
  return renderToStaticMarkup(React.createElement(Component, props));
}

function renderInRouter<P extends object>(
  Component: React.ComponentType<P>,
  props: P,
  initialEntry = "/admin-v2/overview",
): string {
  return renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: [initialEntry] },
      React.createElement(Component, props),
    ),
  );
}

/** 在元素树（未渲染的 React 元素）里找第一个指定名字的函数型回调（SSR 不挂事件，只能直接调）。 */
function findCallbackProp(
  node: React.ReactNode,
  propNames: readonly string[],
): (() => void) | undefined {
  if (Array.isArray(node)) {
    for (const child of node as readonly React.ReactNode[]) {
      const found = findCallbackProp(child, propNames);
      if (found) return found;
    }
    return undefined;
  }
  if (!React.isValidElement(node)) return undefined;
  const props = node.props as AnyProps;
  for (const name of propNames) {
    const candidate = props[name];
    if (typeof candidate === "function") return candidate as () => void;
  }
  return findCallbackProp(props.children as React.ReactNode, propNames);
}

/** 取包含指定文案的元素开标签（属性顺序无关地断言）。 */
function openTagForText(html: string, text: string): string {
  const index = html.indexOf(text);
  assert.notEqual(index, -1, `markup should contain ${text}`);
  const start = html.lastIndexOf("<", index);
  const end = html.indexOf(">", index);
  return html.slice(start, end + 1);
}

const FIXED_ISO = "2026-01-02T03:04:05.000Z";
const FIXED_MS = Date.UTC(2026, 0, 2, 3, 4, 5);

test("states: 六态文案与可访问角色", () => {
  const empty = renderDirect(EmptyState, {});
  assert.ok(empty.includes('data-slot="empty-state"'));
  assert.ok(empty.includes("暂无数据"));
  assert.ok(!empty.includes("<button"));

  const emptyAction = renderDirect(EmptyState, {
    message: "没有匹配的 agent",
    onClear: () => undefined,
  });
  assert.ok(emptyAction.includes("没有匹配的 agent"));
  assert.ok(emptyAction.includes("清除筛选"));
  assert.ok(emptyAction.includes("<button"));

  const emptyCustomAction = renderDirect(EmptyState, {
    message: "还没有记录",
    action: React.createElement("span", null, "自定义动作"),
  });
  assert.ok(emptyCustomAction.includes("自定义动作"));
  assert.ok(!emptyCustomAction.includes("清除筛选"));

  const errorDefault = renderDirect(ErrorState, {});
  assert.ok(errorDefault.includes('role="alert"'));
  assert.ok(errorDefault.includes("加载失败"));
  assert.ok(!errorDefault.includes("请求 ID"));
  assert.ok(!errorDefault.includes(">重试<"));

  const errorDetailed = renderDirect(ErrorState, {
    message: "服务暂时不可用，请稍后重试",
    requestId: " req-abc-123 ",
    onRetry: () => undefined,
  });
  assert.ok(errorDetailed.includes('role="alert"'));
  assert.ok(errorDetailed.includes("服务暂时不可用，请稍后重试"));
  assert.ok(errorDetailed.includes("请求 ID：req-abc-123"));
  assert.ok(errorDetailed.includes(">重试<"));
  assert.ok(!errorDetailed.includes("请求 ID： "));

  const tableSkeleton = renderDirect(TableSkeleton, { rows: 3 });
  assert.ok(tableSkeleton.includes('role="status"'));
  assert.ok(tableSkeleton.includes('aria-live="polite"'));
  assert.ok(tableSkeleton.includes('aria-busy="true"'));
  assert.ok(tableSkeleton.includes("加载中"));
  assert.equal(tableSkeleton.split("h-8 w-full").length - 1, 3);

  const cardSkeleton = renderDirect(CardSkeleton, { cards: 2 });
  assert.ok(cardSkeleton.includes('role="status"'));
  assert.ok(cardSkeleton.includes('aria-busy="true"'));
  assert.ok(cardSkeleton.includes("加载中"));
  assert.equal(cardSkeleton.split('data-slot="card"').length - 1, 2);

  const updating = renderDirect(UpdatingNotice, {});
  assert.ok(updating.includes('role="status"'));
  assert.ok(updating.includes('aria-live="polite"'));
  assert.ok(updating.includes("正在更新…"));

  const invalidFilter = renderDirect(InvalidFilterState, {
    message: "status 参数不合法",
    hint: "仅支持 active / archived",
  });
  assert.ok(invalidFilter.includes("status 参数不合法"));
  assert.ok(invalidFilter.includes("仅支持 active / archived"));
  assert.ok(invalidFilter.includes("text-destructive"));

  const forbiddenDefault = renderDirect(ForbiddenInline, {});
  assert.ok(forbiddenDefault.includes('data-slot="forbidden-inline"'));
  assert.ok(forbiddenDefault.includes("当前管理员没有这个区块的访问权限"));
  assert.ok(!forbiddenDefault.includes('role="alert"'));

  const forbiddenPermission = renderDirect(ForbiddenInline, { permission: "agent:manage" });
  assert.ok(forbiddenPermission.includes("没有 agent:manage 权限"));
});

test("ErrorState: 重试按钮回调与请求 ID 缺省", () => {
  let retried = 0;
  const tree = ErrorState({
    message: "加载失败",
    onRetry: () => {
      retried += 1;
    },
  });
  const retry = findCallbackProp(tree, ["onRetry", "onClick"]);
  assert.ok(retry, "ErrorState should expose a retry callback");
  retry();
  assert.equal(retried, 1);

  const noRetry = renderToStaticMarkup(ErrorState({ message: "加载失败" }));
  assert.ok(!noRetry.includes(">重试<"));
  const blankRequestId = renderToStaticMarkup(ErrorState({ message: "x", requestId: "   " }));
  assert.ok(!blankRequestId.includes("请求 ID"));
});

test("StatusBadge: 五套 tone 映射、running 动画点与未知值回落", () => {
  const expectedTokens: Record<StatusTone, string> = {
    neutral: "bg-muted",
    info: "bg-sky-50",
    success: "bg-emerald-50",
    warning: "bg-amber-50",
    danger: "bg-red-50",
    running: "bg-sky-50",
  };
  for (const tone of STATUS_TONES) {
    const html = renderDirect(StatusBadge, {
      tone,
      children: tone === "running" ? "滚动中" : tone,
    });
    assert.ok(html.includes(`data-tone="${tone}"`), `${tone} should be data-tone`);
    assert.ok(
      html.includes(expectedTokens[tone]),
      `${tone} should use ${expectedTokens[tone]}`,
    );
    if (tone === "running") {
      assert.ok(html.includes("animate-spin"));
      assert.ok(html.includes("border-t-transparent"));
      assert.ok(html.includes("bg-transparent"));
    } else {
      assert.ok(!html.includes("animate-spin"));
      assert.ok(html.includes(STATUS_DOT_CLASS[tone]));
    }
  }
  // 六种 tone 共用五套视觉颜色（info 与 running 同蓝色系，running 额外带旋转点）。
  assert.equal(
    new Set(STATUS_TONES.map((tone) => STATUS_BADGE_CLASS[tone])).size,
    5,
  );

  const unknownTone = renderDirect(StatusBadge, {
    tone: "something-else",
    children: "原始状态值",
  });
  assert.ok(unknownTone.includes('data-tone="neutral"'));
  assert.ok(unknownTone.includes("原始状态值"));
  assert.ok(!unknownTone.includes("animate-spin"));

  const missingTone = renderToStaticMarkup(
    React.createElement(StatusBadge, {}, "无 tone"),
  );
  assert.ok(missingTone.includes('data-tone="neutral"'));

  assert.equal(isStatusTone("danger"), true);
  assert.equal(isStatusTone("bogus"), false);
  assert.equal(statusToneOf("running"), "running");
  assert.equal(statusToneOf("queued"), "info");
  assert.equal(statusToneOf("paused"), "warning");
  assert.equal(statusToneOf("failed"), "danger");
  assert.equal(statusToneOf("archived"), "neutral");
  assert.equal(statusToneOf("成功"), "success");
  assert.equal(statusToneOf("执行中"), "running");
  assert.equal(statusToneOf("never-seen"), "neutral");
  assert.equal(statusToneOf(null), "neutral");
});

test("KpiCard: 数值排版、tone 与 href 链接化", () => {
  const plain = renderDirect(KpiCard, {
    label: "活跃 Agent",
    value: 12,
    unit: "个",
    hint: "过去 15 分钟有操作",
    tone: "info",
    delta: { value: "+3", label: "较昨日", tone: "success" },
  });
  assert.ok(plain.includes("活跃 Agent"));
  assert.ok(plain.includes(">12<"));
  assert.ok(plain.includes("个"));
  assert.ok(plain.includes("过去 15 分钟有操作"));
  assert.ok(plain.includes("+3"));
  assert.ok(plain.includes("较昨日"));
  assert.ok(plain.includes("text-2xl"));
  assert.ok(plain.includes("font-semibold"));
  assert.ok(plain.includes("tabular-nums"));
  assert.ok(plain.includes("text-sky-600"));
  assert.ok(plain.includes("text-emerald-600"));
  assert.ok(!plain.includes("<a "));
  assert.ok(!plain.includes('data-slot="kpi-card-spark"'));

  const linked = renderInRouter(KpiCard, {
    label: "待处理告警",
    value: 3,
    href: "/admin-v2/events?status=warning",
  });
  assert.ok(linked.includes('data-slot="kpi-card-link"'));
  assert.ok(linked.includes("<a "));
  assert.ok(linked.includes('href="/admin-v2/events?status=warning"'));
  assert.ok(linked.includes("待处理告警"));
  assert.ok(linked.includes(">3<"));
  // 整卡可点：标签与数值都在同一个 <a> 内。
  const firstAnchor = linked.indexOf("<a ");
  const lastAnchor = linked.lastIndexOf("</a>");
  assert.ok(firstAnchor >= 0 && lastAnchor > firstAnchor);
  assert.ok(linked.slice(firstAnchor, lastAnchor).includes("待处理告警"));

  const withSpark = renderDirect(KpiCard, {
    label: "趋势",
    value: 1,
    spark: React.createElement("span", null, "spark-slot"),
  });
  assert.ok(withSpark.includes('data-slot="kpi-card-spark"'));
  assert.ok(withSpark.includes("spark-slot"));
});

test("BarList: 条形宽度、>8 项折叠与空态", () => {
  assert.equal(BAR_LIST_DEFAULT_LIMIT, 8);
  assert.equal(barWidthPercent(50, 100), 50);
  assert.equal(barWidthPercent(150, 100), 100);
  assert.equal(barWidthPercent(0, 100), 0);
  assert.equal(barWidthPercent(5, 0), 0);

  const nine = Array.from({ length: 9 }, (_, index) => ({
    label: `来源 ${index + 1}`,
    value: 100 - index * 10,
    href: index === 0 ? "/admin-v2/agents" : undefined,
  }));
  const collapsed = renderInRouter(BarList, { items: nine });
  assert.equal(collapsed.split('data-slot="bar-list-item"').length - 1, 8);
  assert.ok(collapsed.includes("来源 1"));
  assert.ok(collapsed.includes("来源 8"));
  assert.ok(!collapsed.includes("来源 9"));
  assert.ok(collapsed.includes("查看全部"));
  assert.ok(collapsed.includes('aria-expanded="false"'));
  assert.ok(collapsed.includes('href="/admin-v2/agents"'));
  assert.ok(collapsed.includes('style="width:100%"'));
  assert.ok(collapsed.includes('style="width:90%"'));

  const expanded = renderInRouter(BarList, { items: nine, defaultExpanded: true });
  assert.equal(expanded.split('data-slot="bar-list-item"').length - 1, 9);
  assert.ok(expanded.includes("来源 9"));
  assert.ok(expanded.includes("收起"));
  assert.ok(expanded.includes('aria-expanded="true"'));
  assert.ok(!expanded.includes("查看全部"));

  assert.equal(visibleBarItems(nine).length, 8);
  assert.equal(visibleBarItems(nine, 8, true).length, 9);
  assert.equal(visibleBarItems(nine, 3).length, 3);

  const few = renderDirect(BarList, {
    items: [
      { label: "甲", value: 100 },
      { label: "乙", value: 50, tone: "danger" },
    ],
  });
  assert.ok(few.includes('style="width:100%"'));
  assert.ok(few.includes('style="width:50%"'));
  assert.ok(few.includes("bg-primary/70"));
  assert.ok(few.includes("bg-red-500"));
  assert.ok(!few.includes("查看全部"));
  assert.ok(!few.includes('aria-expanded'));

  const empty = renderDirect(BarList, { items: [] });
  assert.ok(empty.includes('data-slot="empty-state"'));
  assert.ok(empty.includes("暂无数据"));
});

test("ProgressMeter: 进度条语义、85% 基线标线与边界值", () => {
  assert.equal(PROGRESS_BASELINE_PCT, 85);
  const html = renderDirect(ProgressMeter, { value: 85, max: 100, label: "日线完整性" });
  assert.ok(html.includes('role="progressbar"'));
  assert.ok(html.includes('aria-valuemin="0"'));
  assert.ok(html.includes('aria-valuemax="100"'));
  assert.ok(html.includes('aria-valuenow="85"'));
  assert.ok(html.includes('aria-valuetext="85%"'));
  assert.ok(html.includes('aria-labelledby="'));
  assert.ok(html.includes("日线完整性"));
  assert.ok(html.includes('style="width:85%"'));
  assert.ok(html.includes('data-slot="progress-baseline"'));
  assert.ok(html.includes('style="left:85%"'));
  assert.ok(html.includes("基线 85%"));

  const over = renderDirect(ProgressMeter, { value: 120, max: 100, label: "超界" });
  assert.ok(over.includes('aria-valuenow="100"'));
  assert.ok(over.includes('style="width:100%"'));

  const zeroMax = renderDirect(ProgressMeter, { value: 10, max: 0, label: "空基数" });
  assert.ok(zeroMax.includes('aria-valuenow="0"'));
  assert.ok(zeroMax.includes('aria-valuemax="0"'));
  assert.ok(zeroMax.includes('style="width:0%"'));
  assert.ok(!zeroMax.includes("NaN"));
});

test("KeyValueList: 两列对齐、等宽值与缺值占位", () => {
  const html = renderDirect(KeyValueList, {
    items: [
      { label: "权限点", value: "agent:agent:read", mono: true },
      { label: "备注", value: "" },
      { label: "状态", value: "正常" },
    ],
  });
  assert.ok(html.includes("<dl"));
  assert.equal(html.split("<dt").length - 1, 3);
  assert.equal(html.split("<dd").length - 1, 3);
  assert.ok(html.includes("w-32 shrink-0"));
  assert.ok(html.includes("flex-1"));
  assert.ok(html.includes("font-mono"));
  assert.ok(html.includes("agent:agent:read"));
  assert.ok(html.includes(">—<"));

  const empty = renderDirect(KeyValueList, { items: [] });
  assert.ok(empty.includes('data-slot="empty-state"'));
  assert.ok(empty.includes("暂无字段"));
});

test("LastUpdated: 过期徽标阈值、time 语义与刷新按钮", () => {
  assert.equal(LAST_UPDATED_DEFAULT_INTERVAL_MS, 30_000);
  assert.equal(isLastUpdatedStale(FIXED_MS, 30_000, FIXED_MS + 60_000), false);
  assert.equal(isLastUpdatedStale(FIXED_MS, 30_000, FIXED_MS + 60_001), true);
  assert.equal(isLastUpdatedStale(FIXED_MS, 10_000, FIXED_MS + 20_000), false);
  assert.equal(isLastUpdatedStale(FIXED_MS, 10_000, FIXED_MS + 20_001), true);
  assert.equal(isLastUpdatedStale(0, 30_000, FIXED_MS), false);

  const fresh = renderDirect(LastUpdated, {
    dataUpdatedAt: FIXED_MS,
    isFetching: false,
    onRefresh: () => undefined,
    now: FIXED_MS + 60_000,
  });
  assert.ok(fresh.includes("更新于 11:04:05"));
  assert.ok(fresh.includes("<time"));
  assert.match(fresh, /datetime="2026-01-02T03:04:05\.000Z"/i);
  assert.ok(fresh.includes('aria-label="刷新"'));
  assert.ok(!fresh.includes("数据可能已过期"));
  assert.ok(!fresh.includes("animate-spin"));
  assert.ok(!fresh.includes('disabled=""'));

  const stale = renderDirect(LastUpdated, {
    dataUpdatedAt: FIXED_MS,
    isFetching: false,
    onRefresh: () => undefined,
    now: FIXED_MS + 60_001,
  });
  assert.ok(stale.includes("更新于 11:04:05"));
  assert.ok(stale.includes("数据可能已过期"));
  assert.ok(stale.includes('data-tone="warning"'));

  const customInterval = renderDirect(LastUpdated, {
    dataUpdatedAt: FIXED_MS,
    isFetching: false,
    onRefresh: () => undefined,
    intervalMs: 10_000,
    now: FIXED_MS + 20_001,
  });
  assert.ok(customInterval.includes("数据可能已过期"));

  const fetching = renderDirect(LastUpdated, {
    dataUpdatedAt: FIXED_MS,
    isFetching: true,
    onRefresh: () => undefined,
    now: FIXED_MS,
  });
  assert.ok(fetching.includes('aria-label="刷新"'));
  assert.ok(fetching.includes('aria-busy="true"'));
  assert.ok(fetching.includes("animate-spin"));
  assert.ok(fetching.includes('disabled=""'));

  const never = renderDirect(LastUpdated, {
    dataUpdatedAt: 0,
    isFetching: false,
    onRefresh: () => undefined,
    now: FIXED_MS,
  });
  assert.ok(never.includes("尚未更新"));
  assert.ok(!never.includes("<time"));
  assert.ok(!never.includes("数据可能已过期"));

  let refreshed = 0;
  const tree = LastUpdated({
    dataUpdatedAt: FIXED_MS,
    isFetching: false,
    onRefresh: () => {
      refreshed += 1;
    },
    now: FIXED_MS,
  });
  const refresh = findCallbackProp(tree, ["onClick"]);
  assert.ok(refresh);
  refresh();
  assert.equal(refreshed, 1);
});

test("PageHeader: props 渲染、插槽与不重写调用方按钮", () => {
  const html = renderToStaticMarkup(
    React.createElement(PageHeader, {
      title: "事件中心",
      purpose: "查看平台与 agent 之间的事件投递与失败重试",
      badges: React.createElement(StatusBadge, { tone: "success" }, "运行中"),
      lastUpdated: React.createElement("span", { "data-test": "last-updated" }, "更新于 10:00:00"),
      actions: [
        React.createElement(
          Button,
          { key: "export", variant: "outline", size: "sm" },
          "导出",
        ),
        React.createElement(
          Button,
          { key: "refresh", size: "sm" },
          "刷新",
        ),
      ],
      tabs: React.createElement("div", { "data-test": "tabs-slot" }, "tabs-slot"),
    }),
  );
  assert.ok(html.includes('data-slot="page-header"'));
  assert.equal(html.split("<h1").length - 1, 1);
  assert.ok(html.includes("text-xl"));
  assert.ok(html.includes("font-semibold"));
  assert.ok(html.includes("tracking-tight"));
  assert.ok(html.includes("事件中心"));
  assert.ok(html.includes("查看平台与 agent 之间的事件投递与失败重试"));
  assert.ok(html.includes("运行中"));
  assert.ok(html.includes('data-slot="page-header-badges"'));
  assert.ok(html.includes('data-slot="page-header-meta"'));
  assert.ok(html.includes('data-test="last-updated"'));
  assert.ok(html.includes('data-test="tabs-slot"'));
  // 调用方给的按钮原样渲染，组件不额外造主按钮。
  assert.ok(html.includes(">导出<"));
  assert.ok(html.includes(">刷新<"));
  assert.equal(html.split("<button").length - 1, 2);

  const minimal = renderToStaticMarkup(React.createElement(PageHeader, { title: "最小页头" }));
  assert.ok(minimal.includes("最小页头"));
  assert.ok(!minimal.includes('data-slot="page-header-purpose"'));
  assert.ok(!minimal.includes('data-slot="page-header-meta"'));
  assert.ok(!minimal.includes('data-slot="page-header-tabs"'));
  assert.equal(minimal.split("<button").length - 1, 0);
});

test("PageTabs: URL 查询驱动选中态与纯函数", () => {
  assert.equal(PAGE_TABS_DEFAULT_PARAM, "tab");
  assert.equal(tabFromSearch("?tab=events&page=2"), "events");
  assert.equal(tabFromSearch("?tab=%20"), undefined);
  assert.equal(tabFromSearch(new URLSearchParams("tab= overview ")), "overview");
  assert.equal(tabFromSearch("?page=2"), undefined);

  const fromTab = pageTabSearch("?tab=overview&page=3&q=abc", "events");
  assert.equal(fromTab.get("tab"), "events");
  assert.equal(fromTab.has("page"), false);
  assert.equal(fromTab.get("q"), "abc");
  const customParam = pageTabSearch("tab=overview", "events", "view");
  assert.equal(customParam.get("view"), "events");
  assert.equal(customParam.get("tab"), "overview");

  const tabs = [
    { value: "overview", label: "总览" },
    { value: "events", label: "事件" },
    { value: "archived", label: "归档", disabled: true },
  ];
  const html = renderInRouter(PageTabs, { tabs }, "/admin-v2/events?tab=events&page=3");
  assert.ok(html.includes('data-slot="page-tabs"'));
  assert.ok(html.includes('role="tablist"'));
  assert.equal(html.split('role="tab"').length - 1, 3);
  const activeTag = openTagForText(html, "事件");
  assert.ok(activeTag.includes('aria-selected="true"'));
  assert.ok(openTagForText(html, "总览").includes('aria-selected="false"'));
  assert.ok(openTagForText(html, "归档").includes("disabled"));

  const defaulted = renderInRouter(
    PageTabs,
    { tabs, defaultValue: "overview" },
    "/admin-v2/events",
  );
  assert.ok(openTagForText(defaulted, "总览").includes('aria-selected="true"'));

  const unknown = renderInRouter(
    PageTabs,
    { tabs, defaultValue: "events" },
    "/admin-v2/events?tab=missing",
  );
  assert.ok(openTagForText(unknown, "总览").includes('aria-selected="true"'));

  const disabledRequested = renderInRouter(
    PageTabs,
    { tabs },
    "/admin-v2/events?tab=archived",
  );
  assert.ok(openTagForText(disabledRequested, "总览").includes('aria-selected="true"'));

  const empty = renderInRouter(PageTabs, { tabs: [] });
  assert.equal(empty, "");
});

test("AuditTrail: 时间线、北京时间到秒、详情链接与空态", () => {
  const html = renderInRouter(AuditTrail, {
    entries: [
      {
        at: FIXED_ISO,
        actor: "admin@example.com",
        action: "更新赛制",
        summary: "把报名截止延后一天",
        href: "/admin-v2/contests/1",
      },
      {
        at: "2026-01-01T16:30:00.000Z",
        actor: "root",
        action: "禁用 Agent",
      },
    ],
  });
  assert.ok(html.includes("<ol"));
  assert.equal(html.split('data-slot="audit-trail-entry"').length - 1, 2);
  assert.equal(html.split("<li").length - 1, 2);
  assert.ok(html.includes("admin@example.com"));
  assert.ok(html.includes("更新赛制"));
  assert.ok(html.includes("把报名截止延后一天"));
  assert.ok(html.includes("2026-01-02 11:04:05"));
  assert.ok(html.includes("2026-01-02 00:30:00"));
  assert.match(html, /datetime="2026-01-02T03:04:05\.000Z"/i);
  assert.ok(html.includes('href="/admin-v2/contests/1"'));
  assert.ok(html.includes("查看详情"));
  assert.ok(html.includes("禁用 Agent"));
  assert.ok(!html.includes('data-slot="audit-trail-summary"') || html.includes("把报名截止延后一天"));
  assert.equal(html.split('data-slot="audit-trail-summary"').length - 1, 1);
  assert.equal(html.split("查看详情").length - 1, 1);

  const empty = renderInRouter(AuditTrail, { entries: [] });
  assert.ok(empty.includes('data-slot="empty-state"'));
  assert.ok(empty.includes("暂无变更记录"));
});

test("AsyncContent: 六态分支、旧数据错误横幅与 403 区块降级", () => {
  const Async = AsyncContent as React.ComponentType<AsyncContentProps>;
  const base = (partial: Partial<AsyncSnapshot>): AsyncSnapshot => ({
    data: undefined,
    error: null,
    refetch: () => undefined,
    ...partial,
  });
  const list = (data: AgentList) =>
    React.createElement(
      "ul",
      { "data-slot": "test-list" },
      data.items.map((item) => React.createElement("li", { key: item.id }, item.id)),
    );
  const sampleData: AgentList = { items: [{ id: "agent-1" }, { id: "agent-2" }] };

  // 1) 加载 → 默认骨架 / 自定义骨架
  const loading = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ isLoading: true, isPending: true, isFetching: true }),
      children: list,
    }),
  );
  assert.ok(loading.includes('data-slot="table-skeleton"'));
  assert.ok(loading.includes("加载中"));
  assert.ok(!loading.includes("test-list"));

  const customSkeleton = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ isLoading: true }),
      skeleton: React.createElement("span", null, "自定义骨架"),
      children: list,
    }),
  );
  assert.ok(customSkeleton.includes("自定义骨架"));
  assert.ok(!customSkeleton.includes('data-slot="table-skeleton"'));

  // 2) 无旧数据的错误 → ErrorState（role=alert + request_id + 重试）
  const errorNoData = Object.assign(new Error("unauthorized"), {
    status: 401,
    requestId: "req-401",
  });
  const failed = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ error: errorNoData }),
      children: list,
    }),
  );
  assert.ok(failed.includes('role="alert"'));
  assert.ok(failed.includes("登录状态已失效，请重新登录管理后台"));
  assert.ok(failed.includes("请求 ID：req-401"));
  assert.ok(failed.includes(">重试<"));
  assert.ok(!failed.includes("test-list"));

  // 3) 有旧数据的错误 → inline 横幅 + 旧数据标「非最新」+ 旧数据仍渲染
  const staleError = Object.assign(new Error("boom"), { status: 500 });
  const stale = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: sampleData, error: staleError, isFetching: true }),
      children: list,
    }),
  );
  assert.ok(stale.includes('role="alert"'));
  assert.ok(stale.includes("服务暂时不可用，请稍后重试，下面仍是上次的结果"));
  assert.ok(stale.includes("非最新"));
  assert.ok(stale.includes(">重试<"));
  assert.ok(stale.includes('data-slot="test-list"'));
  assert.ok(stale.includes("agent-1"));
  assert.ok(!stale.includes("正在更新…"));

  // 4) 刷新中有旧数据 → UpdatingNotice，旧数据保留
  const refreshing = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: sampleData, isFetching: true }),
      children: list,
    }),
  );
  assert.ok(refreshing.includes("正在更新…"));
  assert.ok(refreshing.includes('role="status"'));
  assert.ok(refreshing.includes("agent-1"));

  const noStaleNotice = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: sampleData, isFetching: true }),
      staleWhileRefresh: false,
      children: list,
    }),
  );
  assert.ok(!noStaleNotice.includes("正在更新…"));
  assert.ok(noStaleNotice.includes("agent-1"));

  // 5) 空 → EmptyState（默认 / 自定义谓词与文案 / action）
  const emptyDefault = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: { items: [] } }),
      empty: (data: AgentList) => data.items.length === 0,
      children: list,
    }),
  );
  assert.ok(emptyDefault.includes('data-slot="empty-state"'));
  assert.ok(emptyDefault.includes("暂无数据"));
  assert.ok(!emptyDefault.includes("test-list"));

  const emptyCustom = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: { items: [] } }),
      empty: {
        predicate: (data: AgentList) => data.items.length === 0,
        message: "还没有托管 Agent",
        action: React.createElement(Button, { size: "sm" }, "新建 Agent"),
      },
      children: list,
    }),
  );
  assert.ok(emptyCustom.includes("还没有托管 Agent"));
  assert.ok(emptyCustom.includes("新建 Agent"));
  assert.ok(emptyCustom.includes("<button"));

  const notEmpty = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({ data: { items: [] } }),
      empty: false,
      children: list,
    }),
  );
  assert.ok(notEmpty.includes('data-slot="test-list"'));
  assert.ok(!notEmpty.includes('data-slot="empty-state"'));

  // 6) 403 → 区块级 ForbiddenInline（不渲染旧数据、不显示重试）
  const denied = renderToStaticMarkup(
    React.createElement(Async, {
      query: base({
        data: sampleData,
        error: Object.assign(new Error("forbidden"), { status: 403 }),
      }),
      children: list,
    }),
  );
  assert.ok(denied.includes('data-slot="forbidden-inline"'));
  assert.ok(denied.includes("当前管理员没有这个区块的访问权限"));
  assert.ok(!denied.includes("test-list"));
  assert.ok(!denied.includes(">重试<"));
  assert.ok(!denied.includes('role="alert"'));
});

test("AsyncContent: 错误字段兜底与重试回调调用 refetch", () => {
  assert.equal(asyncErrorStatus(Object.assign(new Error("x"), { status: 403 })), 403);
  assert.equal(asyncErrorStatus({ response: { status: 503 } }), 503);
  assert.equal(asyncErrorStatus({ status: "404" }), 404);
  assert.equal(asyncErrorStatus(new Error("x")), undefined);
  assert.equal(asyncErrorRequestId({ requestId: " rid-1 " }), "rid-1");
  assert.equal(asyncErrorRequestId({ request_id: "rid-2" }), "rid-2");
  assert.equal(asyncErrorRequestId({ detail: { request_id: "rid-3" } }), "rid-3");
  assert.equal(asyncErrorRequestId({ response: { data: { request_id: "rid-4" } } }), "rid-4");
  assert.equal(asyncErrorRequestId({ requestId: "   " }), undefined);
  assert.equal(asyncErrorRequestId(new Error("x")), undefined);
  assert.equal(defaultIsEmptyData([]), true);
  assert.equal(defaultIsEmptyData(""), true);
  assert.equal(defaultIsEmptyData(null), true);
  assert.equal(defaultIsEmptyData([1]), false);
  assert.equal(defaultIsEmptyData({ items: [] }), false);

  let refetchCalls = 0;
  const query: AsyncSnapshot = {
    data: undefined,
    error: Object.assign(new Error("boom"), { status: 500 }),
    isLoading: false,
    isPending: false,
    isFetching: false,
    refetch: () => {
      refetchCalls += 1;
    },
  };
  const tree = AsyncContent<AgentList>({ query, children: () => null });
  const retry = findCallbackProp(tree, ["onRetry", "onClick"]);
  assert.ok(retry, "AsyncContent error state should wire retry to refetch");
  retry();
  assert.equal(refetchCalls, 1);

  const noDataTree = AsyncContent<AgentList>({
    query: { ...query, error: null },
    children: () => null,
  });
  assert.ok(React.isValidElement(noDataTree));
});
