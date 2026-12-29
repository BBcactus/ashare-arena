/**
 * T0.2 壳的纯逻辑测试：偏好读写、权限中文标签、错误摘要清洗、路由匹配、命令模型、⌘K 判断。
 * 用 node:test + registerHooks（同 routes-contract.test.ts）解析 `@/` 与 .tsx。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync, statSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";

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

const {
  ADMIN_PERMISSION_LABELS,
  BACKEND_ADMIN_PERMISSIONS,
  adminPermissionLabel,
} = await import("../api/permissions.ts");
const preferences = await import("../shell/preferences.ts");
const { DEFAULT_ERROR_SUMMARY, sanitizeErrorSummary } = await import("../shell/error-summary.ts");
const { adminRouteHrefForLocation, matchAdminRouteName } = await import("../shell/route-match.ts");
const {
  ADMIN_COMMAND_GROUP_LABELS,
  buildAdminCommandGroups,
  commandShortcutHint,
  isCommandMenuShortcut,
} = await import("../shell/command-model.ts");
const { ADMIN_ROUTES, ADMIN_BREADCRUMBS, adminNavGroupsFor } = await import("../routes.tsx");
const { v2Path } = await import("../paths.ts");

type PreferenceStorage = import("../shell/preferences.ts").PreferenceStorage;
type AdminRoute = import("../routes.tsx").AdminRoute;
type AdminPageAction = import("../shell/command-model.ts").AdminPageAction;

function fakeStorage(entries: Record<string, string> = {}): PreferenceStorage & {
  readonly data: Map<string, string>;
} {
  const data = new Map(Object.entries(entries));
  return {
    data,
    getItem(key: string) {
      return data.has(key) ? (data.get(key) as string) : null;
    },
    setItem(key: string, value: string) {
      data.set(key, value);
    },
  };
}

function throwingStorage(): PreferenceStorage {
  return {
    getItem() {
      throw new Error("storage denied");
    },
    setItem() {
      throw new Error("storage denied");
    },
  };
}

function routeByName(name: string): AdminRoute {
  const route = ADMIN_ROUTES.find((candidate) => candidate.name === name);
  assert.ok(route, `缺少路由 ${name}`);
  return route;
}

test("权限点中文标签覆盖 33 个后端权限快照且无多余键", () => {
  const snapshot = [...BACKEND_ADMIN_PERMISSIONS].sort();
  assert.equal(snapshot.length, 33);
  assert.deepEqual(Object.keys(ADMIN_PERMISSION_LABELS).sort(), snapshot);
  for (const code of snapshot) {
    assert.ok((ADMIN_PERMISSION_LABELS[code] ?? "").length > 0, `缺少 ${code} 的中文标签`);
  }
  assert.equal(adminPermissionLabel(undefined), "登录即可");
  assert.equal(adminPermissionLabel("contest:contest:read"), "比赛读取");
  assert.equal(adminPermissionLabel("custom:unknown"), "custom:unknown");
});

test("侧栏偏好：键名固定、默认展开、collapsed/expanded 往返", () => {
  assert.equal(preferences.ADMIN_SIDEBAR_STORAGE_KEY, "admin-v2:sidebar");
  assert.equal(preferences.ADMIN_THEME_STORAGE_KEY, "admin-v2:theme");

  assert.equal(preferences.readStoredSidebarCollapsed(fakeStorage()), false);
  assert.equal(
    preferences.readStoredSidebarCollapsed(fakeStorage({ "admin-v2:sidebar": "collapsed" })),
    true,
  );
  assert.equal(
    preferences.readStoredSidebarCollapsed(fakeStorage({ "admin-v2:sidebar": "expanded" })),
    false,
  );
  assert.equal(
    preferences.readStoredSidebarCollapsed(fakeStorage({ "admin-v2:sidebar": "garbage" })),
    false,
  );
  assert.equal(preferences.readStoredSidebarCollapsed(null), false);
  assert.equal(preferences.readStoredSidebarCollapsed(throwingStorage()), false);

  const storage = fakeStorage();
  preferences.writeStoredSidebarCollapsed(true, storage);
  assert.equal(storage.data.get("admin-v2:sidebar"), "collapsed");
  assert.equal(preferences.readStoredSidebarCollapsed(storage), true);
  preferences.writeStoredSidebarCollapsed(false, storage);
  assert.equal(storage.data.get("admin-v2:sidebar"), "expanded");
  assert.equal(preferences.readStoredSidebarCollapsed(storage), false);
  assert.doesNotThrow(() => preferences.writeStoredSidebarCollapsed(true, throwingStorage()));
});

test("主题偏好：存过的值优先、缺省/非法回退系统偏好、写入与 document class 切换", () => {
  assert.equal(
    preferences.readStoredTheme(fakeStorage({ "admin-v2:theme": "dark" }), false),
    "dark",
  );
  assert.equal(
    preferences.readStoredTheme(fakeStorage({ "admin-v2:theme": "light" }), true),
    "light",
  );
  assert.equal(preferences.readStoredTheme(fakeStorage(), true), "dark");
  assert.equal(preferences.readStoredTheme(fakeStorage(), false), "light");
  assert.equal(
    preferences.readStoredTheme(fakeStorage({ "admin-v2:theme": "neon" }), true),
    "dark",
  );
  assert.equal(preferences.readStoredTheme(throwingStorage(), false), "light");

  const storage = fakeStorage();
  preferences.writeStoredTheme("dark", storage);
  assert.equal(storage.data.get("admin-v2:theme"), "dark");
  preferences.writeStoredTheme("light", storage);
  assert.equal(storage.data.get("admin-v2:theme"), "light");
  assert.doesNotThrow(() => preferences.writeStoredTheme("dark", throwingStorage()));

  const classes = new Set<string>(["dark"]);
  const target = {
    classList: {
      toggle(token: string, force?: boolean) {
        const next = force === undefined ? !classes.has(token) : force;
        if (next) classes.add(token);
        else classes.delete(token);
        return next;
      },
    },
  };
  preferences.applyThemeToDocument("light", target);
  assert.equal(classes.has("dark"), false);
  preferences.applyThemeToDocument("dark", target);
  assert.equal(classes.has("dark"), true);
  // 无 document 的 SSR 渲染期调用不应抛错
  assert.doesNotThrow(() => preferences.applyThemeToDocument("dark"));

  // admin-v2 作用域 class：挂到 <html>（供 .dark.admin-v2 暗色 token 覆盖），卸载时移除
  assert.equal(classes.has("admin-v2"), false);
  preferences.applyAdminScopeToDocument(true, target);
  assert.equal(classes.has("admin-v2"), true);
  assert.equal(classes.has("dark"), true, "作用域切换不动主题 class");
  preferences.applyAdminScopeToDocument(false, target);
  assert.equal(classes.has("admin-v2"), false);
  assert.doesNotThrow(() => preferences.applyAdminScopeToDocument(true));
});

test("错误摘要清洗：取首行、去堆栈/绝对路径/相对路径、空值回退、超长截断", () => {
  assert.equal(DEFAULT_ERROR_SUMMARY, "页面渲染时发生异常，请重试。");
  assert.equal(sanitizeErrorSummary(new Error("boom")), "boom");
  assert.equal(
    sanitizeErrorSummary(
      new Error("Cannot read properties of undefined\n    at Page (/Users/secret/app/src/pages/Foo.tsx:12:3)"),
    ),
    "Cannot read properties of undefined",
  );
  const withPath = sanitizeErrorSummary(new Error("加载失败 /Users/alice/app/src/foo.tsx:12:3"));
  assert.equal(withPath.includes("/Users"), false);
  assert.equal(withPath.includes(".tsx"), false);
  assert.equal(withPath.includes("src/"), false);
  assert.ok(withPath.includes("加载失败"));

  const winPath = sanitizeErrorSummary(new Error("读取失败 C:\\Users\\alice\\app\\src\\foo.tsx:12"));
  assert.equal(winPath.includes("C:\\"), false);
  assert.equal(winPath.includes("foo.tsx"), false);
  assert.ok(winPath.includes("读取失败"));

  const relativePath = sanitizeErrorSummary(new Error("失败 src/admin-v2/shell/App.tsx:9:2 结束"));
  assert.equal(relativePath.includes("src/"), false);

  assert.equal(sanitizeErrorSummary(new Error("at Page (/Users/x/app/src/page.tsx:1:1)")), DEFAULT_ERROR_SUMMARY);
  assert.equal(sanitizeErrorSummary(new Error("\n    at foo (/Users/x/a.ts:1:1)")), DEFAULT_ERROR_SUMMARY);
  assert.equal(sanitizeErrorSummary(new Error("/Users/alice/app/src/foo.tsx:12:3")), DEFAULT_ERROR_SUMMARY);
  assert.equal(sanitizeErrorSummary(null), DEFAULT_ERROR_SUMMARY);
  assert.equal(sanitizeErrorSummary("admin-v2 页面尚未注册：overview"), "admin-v2 页面尚未注册：overview");

  const long = sanitizeErrorSummary(new Error("长".repeat(300)));
  assert.equal(long.length, 160);
  assert.ok(long.endsWith("…"));
});

test("路由匹配：静态页 / 详情路径 / 隐藏页 / 未知路径", () => {
  assert.equal(matchAdminRouteName("/admin-v2"), "overview");
  assert.equal(matchAdminRouteName("/admin-v2/"), "overview");
  assert.equal(matchAdminRouteName("/admin-v2?tab=1"), "overview");
  assert.equal(matchAdminRouteName("/admin-v2/accounts"), "accounts");
  assert.equal(matchAdminRouteName("/admin-v2/contests"), "contests");
  assert.equal(matchAdminRouteName("/admin-v2/contests/c-1"), "contests");
  assert.equal(matchAdminRouteName("/admin-v2/agents/a-1"), "agent-detail");
  assert.equal(matchAdminRouteName("/admin-v2/agents/a-1/context/sess-1"), "context-session");
  assert.equal(matchAdminRouteName("/admin-v2/agents/a-1/memory/topic/topic-9"), "memory-topic");
  assert.equal(matchAdminRouteName("/admin-v2/login"), "login");
  assert.equal(matchAdminRouteName("/admin-v2/403"), "forbidden");
  assert.equal(matchAdminRouteName("/admin-v2/unknown"), null);
  assert.equal(matchAdminRouteName("/admin-v1/accounts"), null);
});

test("面包屑祖先链接：从当前 location 还原参数，取不到返回 null", () => {
  assert.equal(adminRouteHrefForLocation(routeByName("overview"), "/admin-v2"), "/admin-v2");
  assert.equal(
    adminRouteHrefForLocation(routeByName("agents"), "/admin-v2/agents/a-1/context/sess-1"),
    "/admin-v2/agents",
  );
  assert.equal(
    adminRouteHrefForLocation(routeByName("agent-detail"), "/admin-v2/agents/a-1/context/sess-1"),
    "/admin-v2/agents/a-1",
  );
  assert.equal(
    adminRouteHrefForLocation(routeByName("context-session"), "/admin-v2/agents/a-1/context/sess-1"),
    "/admin-v2/agents/a-1/context/sess-1",
  );
  assert.equal(
    adminRouteHrefForLocation(routeByName("agent-detail"), "/admin-v2/agents/a%20b"),
    "/admin-v2/agents/a%20b",
  );
  assert.equal(
    adminRouteHrefForLocation(routeByName("contests"), "/admin-v2/contests/c-1?tab=2"),
    "/admin-v2/contests",
  );
  assert.equal(adminRouteHrefForLocation(routeByName("login"), "/admin-v2/login"), "/admin-v2/login");
  assert.equal(adminRouteHrefForLocation(routeByName("agents"), "/admin-v2/accounts"), null);
});

test("命令模型：只列有权限的已实现页面，value 覆盖标题/分组/权限中文标签", () => {
  const routes: readonly AdminRoute[] = ADMIN_ROUTES.map((route) => ({
    ...route,
    implemented: true,
  }));
  const principal = {
    role: { name: "operator" },
    permissions: ["contest:contest:read", "agent:agent:read", "agent:agent:freeze"],
  };
  const groups = buildAdminCommandGroups({ principal, routes, theme: "light" });

  assert.deepEqual(
    groups.pages.map((entry) => entry.id),
    [
      "page:overview",
      "page:contests",
      "page:leaderboard",
      "page:agents",
      "page:strategy",
      "page:agent-tasks",
    ],
  );
  for (const entry of groups.pages) {
    assert.equal(entry.group, "pages");
    assert.ok(entry.to?.startsWith("/admin-v2"));
  }
  const contests = groups.pages.find((entry) => entry.id === "page:contests");
  assert.ok(contests);
  assert.equal(contests.groupLabel, "运营");
  assert.equal(contests.to, v2Path("contests"));
  for (const fragment of ["比赛管理", "运营", "contests", "比赛读取"]) {
    assert.ok(contests.value.includes(fragment), `contests.value 缺少 ${fragment}`);
  }
  const agents = groups.pages.find((entry) => entry.id === "page:agents");
  assert.ok(agents);
  assert.equal(agents.groupLabel, "Agent");
  for (const fragment of ["Agent 管理", "Agent", "Agent 读取", "agents"]) {
    assert.ok(agents.value.includes(fragment), `agents.value 缺少 ${fragment}`);
  }
  const overview = groups.pages.find((entry) => entry.id === "page:overview");
  assert.ok(overview?.value.includes("登录即可"));
  assert.equal(groups.pages.some((entry) => entry.id === "page:accounts"), false);
  assert.equal(groups.pages.some((entry) => entry.id === "page:admins"), false);

  assert.equal(groups.pageActions.length, 0);
  assert.deepEqual(
    groups.globalActions.map((entry) => [entry.action, entry.label]),
    [["toggle-theme", "切换到暗色主题"]],
  );
  const themeValue = groups.globalActions[0].value;
  for (const fragment of ["切换主题", "主题", "亮色", "暗色", "全局动作"]) {
    assert.ok(themeValue.includes(fragment), `theme.value 缺少 ${fragment}`);
  }
  assert.equal(
    buildAdminCommandGroups({ principal, routes, theme: "dark" }).globalActions[0].label,
    "切换到亮色主题",
  );

  // 超管看到全部 19 个侧栏项
  const superGroups = buildAdminCommandGroups({
    principal: { role: { name: "super_admin" }, permissions: ["*"] },
    routes,
    theme: "light",
  });
  assert.equal(superGroups.pages.length, 19);
  assert.ok(superGroups.pages.some((entry) => entry.id === "page:admins"));

  // 未登录 -> 只能看到无需权限的三项（登录即可 / 公开只读）
  const anonymousGroups = buildAdminCommandGroups({ principal: null, routes, theme: "light" });
  assert.deepEqual(
    anonymousGroups.pages.map((entry) => entry.id),
    ["page:overview", "page:leaderboard", "page:strategy"],
  );

  // 真实注册表：导航/命令面板只列已实现路由，且两者口径一致（S1 逐页落地时不断言固定数量）
  const operatorNav = adminNavGroupsFor(principal, ADMIN_ROUTES);
  assert.deepEqual(
    buildAdminCommandGroups({ principal, theme: "light" }).pages.map((entry) => entry.id),
    operatorNav.flatMap((group) => group.routes.map((route) => `page:${route.name}`)),
  );
  // 未实现的路由不进导航/命令面板
  const unimplementedRoutes = ADMIN_ROUTES.map((route) => ({ ...route, implemented: false }));
  assert.equal(adminNavGroupsFor(principal, unimplementedRoutes).length, 0);
  assert.equal(
    buildAdminCommandGroups({ principal, routes: unimplementedRoutes, theme: "light" }).pages.length,
    0,
  );
});

test("命令模型：当前页操作按权限过滤并保留禁用原因；分组文案固定", () => {
  const routes: readonly AdminRoute[] = ADMIN_ROUTES.map((route) => ({
    ...route,
    implemented: true,
  }));
  const principal = {
    role: { name: "operator" },
    permissions: ["contest:contest:read", "agent:agent:freeze"],
  };
  let selected = 0;
  const actions: readonly AdminPageAction[] = [
    {
      id: "refresh",
      label: "刷新数据",
      permission: "contest:contest:read",
      keywords: ["reload"],
      onSelect: () => {
        selected += 1;
      },
    },
    {
      id: "settle",
      label: "立即结算",
      permission: "contest:settle:write",
      onSelect: () => {
        selected += 100;
      },
    },
    {
      id: "freeze",
      label: "批量冻结",
      permission: "agent:agent:freeze",
      disabled: true,
      disabledReason: "先选择 Agent",
      onSelect: () => {},
    },
  ];
  const groups = buildAdminCommandGroups({ principal, routes, theme: "light", pageActions: actions });
  assert.deepEqual(
    groups.pageActions.map((entry) => entry.id),
    ["page-action:refresh", "page-action:freeze"],
  );
  const refresh = groups.pageActions[0];
  assert.ok(refresh.value.includes("刷新数据"));
  assert.ok(refresh.value.includes("当前页操作"));
  assert.ok(refresh.value.includes("reload"));
  assert.ok(refresh.value.includes("比赛读取"));
  refresh.onSelect?.();
  assert.equal(selected, 1);

  const freeze = groups.pageActions[1];
  assert.equal(freeze.disabled, true);
  assert.equal(freeze.disabledReason, "先选择 Agent");
  assert.equal(freeze.onSelect?.(), undefined);
  assert.equal(selected, 1);

  assert.deepEqual(ADMIN_COMMAND_GROUP_LABELS, {
    pages: "页面跳转",
    pageActions: "当前页操作",
    globalActions: "全局动作",
  });
});

test("⌘K 快捷键判断与平台提示", () => {
  assert.equal(isCommandMenuShortcut({ key: "k", ctrlKey: true }), true);
  assert.equal(isCommandMenuShortcut({ key: "K", metaKey: true }), true);
  assert.equal(isCommandMenuShortcut({ key: "k", ctrlKey: true, metaKey: true }), true);
  assert.equal(isCommandMenuShortcut({ key: "k" }), false);
  assert.equal(isCommandMenuShortcut({ key: "j", ctrlKey: true }), false);
  assert.equal(isCommandMenuShortcut({ key: "k", ctrlKey: true, shiftKey: true }), false);
  assert.equal(isCommandMenuShortcut({ key: "k", ctrlKey: true, altKey: true }), false);
  assert.equal(isCommandMenuShortcut({ key: "k", ctrlKey: true, isComposing: true }), false);

  assert.equal(commandShortcutHint("MacIntel"), "⌘K");
  assert.equal(commandShortcutHint("iPhone"), "⌘K");
  assert.equal(commandShortcutHint("Win32"), "Ctrl K");
  assert.equal(commandShortcutHint("Linux x86_64"), "Ctrl K");
  assert.equal(["⌘K", "Ctrl K"].includes(commandShortcutHint()), true);
});

test("面包屑链元数据与命令面板页面分组一致（T0.1 契约回顾）", () => {
  assert.deepEqual(
    ADMIN_BREADCRUMBS["agent-detail"].map((route) => route.name),
    ["agents", "agent-detail"],
  );
  assert.deepEqual(
    ADMIN_BREADCRUMBS["context-session"].map((route) => route.name),
    ["agents", "agent-detail", "context-session"],
  );
});
