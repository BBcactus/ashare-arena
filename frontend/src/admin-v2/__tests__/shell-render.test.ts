/**
 * T0.2 壳的 SSR 渲染测试：
 * - AdminShell 在 1440 / 1280 / 1024 / 800 / 375 视口下的布局类名与挂载结构（假 matchMedia）；
 * - 侧栏展开/折叠（含 localStorage 刷新保留）、折叠态可访问名与 Tooltip 入口；
 * - 顶栏控件、面包屑尾项与 useBreadcrumbTail、ErrorBoundary + RouteErrorPage；
 * - App.tsx 把 `/admin/*`（T5.1 切换）与 `/admin-v2/*` 都懒加载挂到同一个 AdminV2App。
 *
 * 共享 DropdownMenu 内容走 portal 无法在 SSR 看到；这里用 resolve hook 把它换成
 * 直出子节点的桩（仅测试进程内），这样用户菜单的显示名/@username/角色/操作也能被断言。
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
import { MemoryRouter, Route, Routes } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { AdminPrincipal } from "../../lib/admin-api";

const dropdownStubSource = `
import React from ${JSON.stringify(import.meta.resolve("react"))};
const h = React.createElement;
const Root = ({ children }) => h(React.Fragment, null, children);
const Trigger = ({ children, asChild, ...rest }) =>
  asChild
    ? React.cloneElement(React.Children.only(children), rest)
    : h("button", rest, children);
const Content = ({ children }) => h("div", { "data-slot": "dropdown-content" }, children);
const Group = ({ children }) => h("div", null, children);
const Label = ({ children, ...rest }) => h("div", rest, children);
const Item = ({ children, disabled, ...rest }) =>
  h("div", { "data-disabled": disabled ? "true" : undefined, ...rest }, children);
const Separator = () => h("hr");
export const DropdownMenu = Root;
export const DropdownMenuTrigger = Trigger;
export const DropdownMenuContent = Content;
export const DropdownMenuGroup = Group;
export const DropdownMenuLabel = Label;
export const DropdownMenuItem = Item;
export const DropdownMenuSeparator = Separator;
export const DropdownMenuCheckboxItem = Item;
export const DropdownMenuRadioGroup = Group;
export const DropdownMenuRadioItem = Item;
export const DropdownMenuSub = Root;
export const DropdownMenuSubTrigger = Item;
export const DropdownMenuSubContent = Content;
export const DropdownMenuPortal = Root;
export const DropdownMenuShortcut = ({ children, ...rest }) => h("span", rest, children);
`;
const DROPDOWN_STUB_URL = `data:text/javascript;base64,${Buffer.from(dropdownStubSource).toString("base64")}`;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/ui/dropdown-menu") {
      return { url: DROPDOWN_STUB_URL, shortCircuit: true };
    }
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

const { AdminShell } = await import("../shell/AdminShell.tsx");
const { AdminSidebar } = await import("../shell/AdminSidebar.tsx");
const { Breadcrumbs, BreadcrumbTailContext, useBreadcrumbTail } = await import(
  "../shell/Breadcrumbs.tsx"
);
const {
  AdminRouteErrorBoundary,
  RouteErrorPage,
  routeErrorResetKeysChanged,
} = await import("../shell/ErrorBoundary.tsx");
const { ADMIN_ROUTES } = await import("../routes.tsx");

type AdminRoute = import("../routes.tsx").AdminRoute;
type AdminSidebarProps = import("../shell/AdminSidebar.tsx").AdminSidebarProps;
type AdminShellProps = import("../shell/AdminShell.tsx").AdminShellProps;

const AdminShellComponent = AdminShell as React.ComponentType<AdminShellProps>;

const PRINCIPAL: AdminPrincipal = {
  admin: {
    id: "admin-7",
    username: "ops_li",
    display_name: "李运营",
    role: "operator",
    status: "active",
    must_change_password: false,
    last_login_at: null,
    created_at: "2026-01-01T00:00:00Z",
  },
  role: { name: "operator", description: null },
  permissions: [
    "contest:contest:read",
    "agent:agent:read",
    "account:account:read",
    "identity:user:read",
    "config:param:read",
    "risk:param:write",
    "datasource:endpoint:read",
    "task:job:read",
    "event:stream:read",
    "notification:notification:read",
    "audit:log:read",
  ],
  session_id: "sess-1",
};

const ENABLED_ROUTES: readonly AdminRoute[] = ADMIN_ROUTES.map((route) => ({
  ...route,
  implemented: true,
}));

function fakeStorage(entries: Record<string, string> = {}) {
  const data = new Map(Object.entries(entries));
  return {
    getItem(key: string) {
      return data.has(key) ? (data.get(key) as string) : null;
    },
    setItem(key: string, value: string) {
      data.set(key, value);
    },
    removeItem(key: string) {
      data.delete(key);
    },
    clear() {
      data.clear();
    },
    key(index: number) {
      return Array.from(data.keys())[index] ?? null;
    },
    get length() {
      return data.size;
    },
  };
}

function mediaMatches(width: number, query: string): boolean {
  if (query.includes("prefers-color-scheme")) return false;
  const mins = [...query.matchAll(/min-width:\s*([\d.]+)px/g)].map((match) => Number(match[1]));
  const maxs = [...query.matchAll(/max-width:\s*([\d.]+)px/g)].map((match) => Number(match[1]));
  return mins.every((min) => width >= min) && maxs.every((max) => width <= max);
}

function withFakeWindow<T>(
  width: number,
  storageEntries: Record<string, string>,
  run: () => T,
): T {
  const key = "window";
  const previous = Object.getOwnPropertyDescriptor(globalThis, key);
  const fakeWindow = {
    localStorage: fakeStorage(storageEntries),
    matchMedia: (query: string) => ({
      matches: mediaMatches(width, query),
      media: query,
      onchange: null,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
      dispatchEvent() {
        return false;
      },
    }),
    scrollY: 0,
    addEventListener() {},
    removeEventListener() {},
  };
  Object.defineProperty(globalThis, key, {
    value: fakeWindow,
    configurable: true,
    writable: true,
  });
  try {
    return run();
  } finally {
    if (previous) Object.defineProperty(globalThis, key, previous);
    else delete (globalThis as Record<string, unknown>)[key];
  }
}

interface RenderShellOptions {
  readonly width?: number;
  readonly storageEntries?: Record<string, string>;
  readonly initialEntry?: string;
  readonly principal?: AdminPrincipal | null;
  readonly routes?: readonly AdminRoute[];
}

function renderShell(options: RenderShellOptions = {}): string {
  const {
    width = 1440,
    storageEntries = {},
    initialEntry = "/admin-v2",
    principal = PRINCIPAL,
    routes = ENABLED_ROUTES,
  } = options;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  if (principal) client.setQueryData(["admin", "me"], principal);
  return withFakeWindow(width, storageEntries, () =>
    renderToStaticMarkup(
      React.createElement(
        QueryClientProvider,
        { client },
        React.createElement(
          MemoryRouter,
          { initialEntries: [initialEntry] },
          React.createElement(
            Routes,
            null,
            React.createElement(
              Route,
              {
                path: "/admin-v2/*",
                element: React.createElement(AdminShellComponent, { routes }),
              },
              React.createElement(Route, {
                index: true,
                element: React.createElement("div", { "data-testid": "outlet" }, "页面内容"),
              }),
              React.createElement(Route, {
                path: "*",
                element: React.createElement("div", { "data-testid": "outlet" }, "页面内容"),
              }),
            ),
          ),
        ),
      ),
    ),
  );
}

function asideTagOf(html: string): string {
  const match = html.match(/<aside[^>]*aria-label="管理后台侧栏"[^>]*>/);
  assert.ok(match, "找不到侧栏 aside");
  return match[0];
}

function renderSidebar(props: Partial<AdminSidebarProps> = {}): string {
  return renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ["/admin-v2/contests"] },
      React.createElement(AdminSidebar, {
        principal: PRINCIPAL,
        routes: ENABLED_ROUTES,
        ...props,
      }),
    ),
  );
}

test("1440 桌面：壳结构、SkipToMain、顶栏控件、侧栏分组、用户菜单与插槽", () => {
  const html = renderShell({ width: 1440 });
  assert.ok(html.startsWith('<div class="admin-v2-root '), "根节点应以 admin-v2-root 开头");
  const rootEnd = html.indexOf(">") + 1;
  assert.ok(
    html.slice(rootEnd).startsWith('<a href="#admin-v2-main"'),
    "SkipToMain 必须是壳内第一个可聚焦元素",
  );
  assert.ok(html.includes("跳到主要内容"));

  const mainTag = html.match(/<main[^>]*>/)?.[0] ?? "";
  assert.ok(mainTag.includes('id="admin-v2-main"'), "main 缺少 id=admin-v2-main");
  for (const cls of [
    "max-w-[1440px]",
    "px-4",
    "py-4",
    "md:px-6",
    "md:py-6",
    "space-y-6",
    "min-w-0",
  ]) {
    assert.ok(mainTag.includes(cls), `main 缺少 ${cls}`);
  }

  const headerTag = html.match(/<header[^>]*>/)?.[0] ?? "";
  for (const cls of ["sticky", "top-0", "z-30", "h-14", "border-b", "backdrop-blur"]) {
    assert.ok(headerTag.includes(cls), `header 缺少 ${cls}`);
  }
  assert.equal(headerTag.includes("shadow-sm"), false, "未滚动时顶栏不应带阴影");

  const asideTag = asideTagOf(html);
  assert.ok(asideTag.includes('data-collapsed="false"'));
  assert.match(asideTag, /\bw-60\b/);
  assert.equal(/\bw-14\b/.test(asideTag), false);

  assert.ok(html.includes("缅A竞技台"));
  assert.ok(html.includes("管理后台"));
  assert.ok(html.includes("返回交易台"));
  assert.ok(html.includes('href="/chat"'));

  assert.ok(html.includes('aria-label="打开导航菜单"'));
  assert.ok(html.includes('aria-label="打开命令面板"'));
  assert.ok(html.includes('aria-keyshortcuts="Control+K Meta+K"'));
  assert.ok(html.includes('aria-label="切换到暗色主题"'));
  assert.match(html, /Ctrl K|⌘K/);

  for (const text of ["李运营", "@ops_li", "运营", "修改密码", "退出登录"]) {
    assert.ok(html.includes(text), `用户菜单缺少 ${text}`);
  }

  assert.match(html, /<nav aria-label="面包屑"/);
  assert.match(html, /<span aria-current="page"[^>]*>运行总览<\/span>/);

  for (const groupLabel of ["总览", "运营", "Agent", "平台", "消息与事件", "治理"]) {
    assert.ok(html.includes(`>${groupLabel}<`), `侧栏缺少分组标题 ${groupLabel}`);
  }

  assert.ok(html.includes("页面内容"));
  assert.equal(html.includes('role="dialog"'), false, "移动端 Sheet 默认关闭不应渲染内容");
});

for (const width of [1280, 1024]) {
  test(`${width} 桌面：侧栏保持 w-60 展开，主区 max-w 容器`, () => {
    const html = renderShell({ width });
    const asideTag = asideTagOf(html);
    assert.match(asideTag, /\bw-60\b/);
    assert.equal(/\bw-14\b/.test(asideTag), false);
    assert.ok((html.match(/<main[^>]*>/)?.[0] ?? "").includes("max-w-[1440px]"));
    assert.equal(html.includes('aria-label="展开侧栏"'), false);
  });
}

test("800 平板：默认折叠为 w-14 图标列，顶栏给「展开侧栏」入口", () => {
  const html = renderShell({ width: 800 });
  const asideTag = asideTagOf(html);
  assert.ok(asideTag.includes('data-collapsed="true"'));
  assert.match(asideTag, /\bw-14\b/);
  assert.equal(/\bw-60\b/.test(asideTag), false);
  assert.ok(html.includes('aria-label="展开侧栏"'));
  assert.ok(html.includes('aria-label="打开导航菜单"'));
});

test("375 移动端：侧栏外层 hidden md:block，顶栏左侧有菜单按钮，Sheet 默认关闭", () => {
  const html = renderShell({ width: 375 });
  assert.ok(html.includes('aria-label="打开导航菜单"'));
  assert.equal(html.includes('aria-label="展开侧栏"'), false);
  assert.match(html, /<div class="hidden shrink-0 md:block[^"]*"/);
  const mainTag = html.match(/<main[^>]*>/)?.[0] ?? "";
  assert.ok(mainTag.includes("px-4"));
  assert.ok(mainTag.includes("py-4"));
  assert.ok(mainTag.includes("max-w-[1440px]"));
  const headerTag = html.match(/<header[^>]*>/)?.[0] ?? "";
  assert.ok(headerTag.includes("sticky"));
  assert.ok(headerTag.includes("h-14"));
  assert.equal(html.includes('role="dialog"'), false);
});

test("侧栏折叠状态写入 localStorage 后刷新仍保留；主题偏好同样从存储读取", () => {
  const collapsed = renderShell({
    width: 1440,
    storageEntries: { "admin-v2:sidebar": "collapsed" },
  });
  const collapsedAside = asideTagOf(collapsed);
  assert.ok(collapsedAside.includes('data-collapsed="true"'));
  assert.match(collapsedAside, /\bw-14\b/);
  assert.equal(/\bw-60\b/.test(collapsedAside), false);
  assert.ok(collapsed.includes('aria-label="展开侧栏"'));

  const expanded = renderShell({
    width: 1440,
    storageEntries: { "admin-v2:sidebar": "expanded" },
  });
  const expandedAside = asideTagOf(expanded);
  assert.ok(expandedAside.includes('data-collapsed="false"'));
  assert.match(expandedAside, /\bw-60\b/);
  assert.equal(expanded.includes('aria-label="展开侧栏"'), false);

  const dark = renderShell({
    width: 1440,
    storageEntries: { "admin-v2:theme": "dark" },
  });
  assert.ok(dark.includes('aria-label="切换到亮色主题"'));
  assert.equal(dark.includes('aria-label="切换到暗色主题"'), false);
});

test("无 principal 时顶栏用户位退化为骨架，不抛错", () => {
  const html = renderShell({ principal: null });
  assert.ok(html.includes("admin-v2-root"));
  assert.equal(html.includes("@ops_li"), false);
  assert.ok(html.includes('aria-label="打开命令面板"'));
});

test("侧栏展开：分组标题、当前页高亮、徽标计数与底部返回交易台", () => {
  const html = renderSidebar({ badgeCounts: { pendingEntries: 3 } });
  assert.match(asideTagOf(html), /\bw-60\b/);
  assert.ok(html.includes('href="/admin-v2/contests"'));
  assert.ok(html.includes('aria-current="page"'));
  assert.ok(html.includes("bg-primary"));
  assert.ok(html.includes(">比赛管理<"));
  assert.ok(html.includes(">3<"));
  assert.ok(html.includes(">运营<"));
  assert.ok(html.includes(">总览<"));
  assert.ok(html.includes("返回交易台"));
  assert.ok(html.includes('href="/chat"'));
  assert.ok(html.includes("管理后台"));
});

test("侧栏折叠：w-14 图标列、分组标题隐去、入口带 aria-label 与 Tooltip 触发器、徽标退化圆点", () => {
  const html = renderSidebar({ collapsed: true, badgeCounts: { pendingEntries: 3 } });
  const asideTag = asideTagOf(html);
  assert.ok(asideTag.includes('data-collapsed="true"'));
  assert.match(asideTag, /\bw-14\b/);
  assert.equal(/\bw-60\b/.test(asideTag), false);
  assert.ok(html.includes('aria-label="缅A竞技台管理后台"'));
  assert.ok(html.includes('aria-label="比赛管理，3 项待处理"'));
  assert.ok(html.includes('aria-label="运行总览"'));
  assert.ok(html.includes('aria-label="账户管理"'));
  assert.ok(html.includes('aria-label="返回交易台"'));
  // Tooltip 触发器存在（Radix 关闭态不渲染浮层内容，这里核对触发器按钮节点）
  assert.ok(html.includes('data-slot="sidebar"'));
  // 折叠态不渲染分组标题 / 徽标数字
  assert.equal(html.includes(">运营<"), false);
  assert.equal(html.includes(">3<"), false);
});

test("面包屑：祖先可点、当前页/尾项不可点、尾项按 sm 断点隐藏祖先层", () => {
  const items = [
    { label: "运营", to: "/admin-v2/contests" },
    { label: "比赛管理", to: "/admin-v2/contests" },
  ];
  const withTail = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ["/admin-v2/contests"] },
      React.createElement(Breadcrumbs, { items, tail: "  2026 秋季赛 " }),
    ),
  );
  assert.match(withTail, /<nav aria-label="面包屑"/);
  assert.match(withTail, /<span aria-current="page"[^>]*>2026 秋季赛<\/span>/);
  assert.equal((withTail.match(/<a /g) ?? []).length, 2);
  assert.ok(withTail.includes("运营"));
  assert.ok(withTail.includes("比赛管理"));
  assert.match(withTail, /class="min-w-0 items-center gap-1 hidden sm:flex"/);

  const noTail = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ["/admin-v2/contests"] },
      React.createElement(Breadcrumbs, { items, tail: "   " }),
    ),
  );
  assert.match(noTail, /<span aria-current="page"[^>]*>比赛管理<\/span>/);
  assert.equal((noTail.match(/<a /g) ?? []).length, 1);

  const single = renderToStaticMarkup(
    React.createElement(Breadcrumbs, { items: [{ label: "运行总览" }] }),
  );
  assert.match(single, /<span aria-current="page"[^>]*>运行总览<\/span>/);
  assert.equal(single.includes("<a "), false);

  const empty = renderToStaticMarkup(React.createElement(Breadcrumbs, { items: [] }));
  assert.equal(empty, "");
});

test("useBreadcrumbTail：Shell 外调用报错，Provider 内可用", () => {
  function HookProbe() {
    const setTail = useBreadcrumbTail();
    return React.createElement("span", null, typeof setTail);
  }
  assert.throws(
    () => renderToStaticMarkup(React.createElement(HookProbe)),
    /useBreadcrumbTail 只能在 AdminShell 内使用/,
  );
  const value = renderToStaticMarkup(
    React.createElement(
      BreadcrumbTailContext.Provider,
      { value: () => {} },
      React.createElement(HookProbe),
    ),
  );
  assert.equal(value, "<span>function</span>");
});

test("RouteErrorPage：错误摘要不含堆栈/内部路径，保留重试与回运行总览", () => {
  const html = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ["/admin-v2"] },
      React.createElement(RouteErrorPage, {
        error: new Error(
          "Cannot read properties of undefined\n    at Page (/Users/secret/app/src/pages/Foo.tsx:12:3)",
        ),
      }),
    ),
  );
  assert.ok(html.includes("这个页面出错了"));
  assert.ok(html.includes("Cannot read properties of undefined"));
  assert.ok(html.includes("重试"));
  assert.ok(html.includes("回运行总览"));
  assert.ok(html.includes('href="/admin-v2"'));
  for (const leaked of ["/Users", ".tsx", "at Page", "src/pages", "secret"]) {
    assert.equal(html.includes(leaked), false, `错误页泄露了 ${leaked}`);
  }
});

test("AdminRouteErrorBoundary：正常子节点直出；出错渲染兜底；resetKeys 变化清错", () => {
  const normal = renderToStaticMarkup(
    React.createElement(
      AdminRouteErrorBoundary,
      { resetKeys: ["/admin-v2", ""] },
      React.createElement("div", null, "正常内容"),
    ),
  );
  assert.equal(normal, "<div>正常内容</div>");

  const stringState = AdminRouteErrorBoundary.getDerivedStateFromError("字符串错误");
  assert.equal(stringState.error?.message, "字符串错误");
  const nullState = AdminRouteErrorBoundary.getDerivedStateFromError(null);
  assert.equal(nullState.error?.message, "未知错误");

  const boundary = new AdminRouteErrorBoundary({
    children: React.createElement("div", null, "恢复内容"),
    resetKeys: ["/admin-v2/b", "?x=1"],
  });
  boundary.state = AdminRouteErrorBoundary.getDerivedStateFromError(
    new Error("崩溃 /Users/secret/app/src/Page.tsx:8:2"),
  );
  const fallback = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ["/admin-v2"] },
      boundary.render() as React.ReactElement,
    ),
  );
  assert.ok(fallback.includes("这个页面出错了"));
  assert.equal(fallback.includes("/Users/secret"), false);
  assert.equal(fallback.includes("Page.tsx"), false);

  // 相同 resetKeys 不清错
  let setStateCalls = 0;
  boundary.setState = ((state: unknown) => {
    setStateCalls += 1;
    boundary.state = state as typeof boundary.state;
  }) as unknown as typeof boundary.setState;
  boundary.componentDidUpdate({ children: null, resetKeys: ["/admin-v2/b", "?x=1"] });
  assert.equal(setStateCalls, 0);
  assert.ok(boundary.state.error);

  // 路径或查询变化 -> 清错
  boundary.componentDidUpdate({ children: null, resetKeys: ["/admin-v2/a", "?x=1"] });
  assert.equal(setStateCalls, 1);
  assert.deepEqual(boundary.state, { error: null });
  assert.equal(renderToStaticMarkup(boundary.render() as React.ReactElement), "<div>恢复内容</div>");

  assert.equal(routeErrorResetKeysChanged(["/a", "?x=1"], ["/a", "?x=1"]), false);
  assert.equal(routeErrorResetKeysChanged(undefined, []), false);
  assert.equal(routeErrorResetKeysChanged(["/a", "?x=1"], ["/a", "?x=2"]), true);
  assert.equal(routeErrorResetKeysChanged(["/a"], ["/b"]), true);
  assert.equal(routeErrorResetKeysChanged(["/a"], ["/a", "?x=1"]), true);
  assert.equal(routeErrorResetKeysChanged(undefined, ["/a"]), true);
});

test("App.tsx：T5.1 把 /admin/* 与 /admin-v2/* 都挂到 AdminV2App", () => {
  const source = readFileSync(resolve(import.meta.dirname, "../../App.tsx"), "utf8");
  assert.match(source, /import\("@\/admin-v2\/App"\)/);
  assert.match(source, /module\.AdminV2App/);
  assert.match(source, /function AdminV2Mount\(\)/);
  assert.match(source, /path="\/admin-v2\/\*" element=\{<AdminV2Mount \/>\} \/>/);
  assert.match(source, /path="\/admin\/\*" element=\{<AdminV2Mount \/>\} \/>/);
  assert.match(source, /<Suspense[\s\S]*<AdminV2App \/>[\s\S]*<\/Suspense>/);
  assert.match(source, /<AdminV2App \/>[\s\S]*<AdminV2Mount \/>/);
  // 旧 /admin 页面与旧壳不再从 App.tsx 挂载（文件保留，T5.2 再删）。
  assert.doesNotMatch(source, /@\/pages\/admin\//);
  assert.doesNotMatch(source, /@\/components\/admin\/admin-layout/);
  assert.doesNotMatch(source, /@\/components\/admin\/require-admin/);
  assert.doesNotMatch(source, /<Route path="\/admin\/login"/);
  assert.doesNotMatch(source, /<AdminLayout\b/);
  assert.doesNotMatch(source, /<RequireAdmin\b/);
  assert.ok(
    source.indexOf('path="/admin/*"') < source.indexOf('<Route path="/login"'),
    "/admin/* 必须挂在用户端 /login 路由前",
  );
});
