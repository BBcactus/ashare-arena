/**
 * T5.1 旧 `/admin/*` → v2 路由表最终切换的映射门禁。
 *
 * 覆盖：
 * 1. §3 parity 表里全部旧 URL（含详情深链、`?tab=`/`?group=`/`?action=` 等 query）
 *    经 `matchAdminRouteName` 全部落到 v2 对应路由名，不出现 404 路由；
 * 2. base 激活后 `v2Path` / `adminRouteHrefForLocation` 在 `/admin` 前缀下仍生成
 *    `/admin/...` 内链（书签深链进来不跳回 `/admin-v2`），`/admin-v2` 口径不变；
 * 3. 旧前缀下守卫与登录页落点：401 → `/admin/login?next=…`、403 / 权限不足 →
 *    `/admin/403`，`resolveLoginTarget` 回退当前挂载 base；
 * 4. 共用 `AgentMemoryTopicPage` 在 `/admin`、`/admin-v2`、`/me` 三个前缀下都生成
 *    同前缀的返回/主题链接，并保持 `tab=memory&view=graph`（含 status 透传）。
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
  ADMIN_LEGACY_BASE,
  ADMIN_V2_BASE,
  activateAdminBase,
  currentAdminBase,
  resetAdminBase,
  v2Path,
} = await import("../paths.ts");
const { findAdminRouteByName } = await import("../routes.tsx");
const { adminRouteHrefForLocation, matchAdminRouteName } = await import(
  "../shell/route-match.ts"
);
const { adminLoginPathFor, resolveAdminGuard } = await import(
  "../shell/guard-model.ts"
);
const { resolveLoginTarget } = await import("../pages/login/login-model.ts");
const { AgentMemoryTopicPage } = await import(
  "@/pages/AgentMemoryTopicPage.tsx"
);

const makePrincipal = (permissions: readonly string[] = []): AdminPrincipal => ({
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
  permissions: [...permissions],
  session_id: "sess-1",
});

/** 旧 `/admin/*` 全部入口 → v2 路由名（对齐 plan §3 parity 矩阵）。 */
const LEGACY_URL_CASES: readonly (readonly [string, string])[] = [
  ["/admin", "overview"],
  ["/admin/", "overview"],
  ["/admin?tab=overview", "overview"],
  ["/admin/login", "login"],
  ["/admin/accounts", "accounts"],
  ["/admin/accounts?include_archived=false&q=a+b", "accounts"],
  ["/admin/capital", "capital"],
  ["/admin/contests", "contests"],
  ["/admin/contests/c-1", "contests"],
  ["/admin/leaderboard", "leaderboard"],
  ["/admin/users", "users"],
  ["/admin/agents", "agents"],
  ["/admin/agents/a-1", "agent-detail"],
  ["/admin/agents/a-1?tab=config", "agent-detail"],
  ["/admin/agents/a-1?tab=channels", "agent-detail"],
  ["/admin/agents/a-1/context/sess-1?turn=run-2", "context-session"],
  ["/admin/agents/a-1/memory/topic/topic-9?status=active", "memory-topic"],
  ["/admin/data-health", "data-health"],
  ["/admin/datasources", "datasources"],
  ["/admin/datasources?q=akshare&source=tushare", "datasources"],
  ["/admin/config", "config"],
  ["/admin/config?group=platform&q=limit", "config"],
  ["/admin/risk", "risk"],
  ["/admin/risk#kill-switch", "risk"],
  ["/admin/strategy?tab=roles", "strategy"],
  ["/admin/strategy?tab=playbooks", "strategy"],
  ["/admin/events?tab=dlq", "events"],
  ["/admin/notifications", "notifications"],
  ["/admin/channels?tab=channels", "channels"],
  ["/admin/channels?tab=deliveries&provider=wecom&status=failed&page=2", "channels"],
  ["/admin/tasks?task=t-1&page=2", "tasks"],
  ["/admin/agent-tasks", "agent-tasks"],
  ["/admin/audit?action=login&from=2026-12-01&to=2026-12-21&page=3", "audit"],
  ["/admin/admins", "admins"],
  ["/admin/403", "forbidden"],
];

test("旧 /admin/* URL 清单逐一命中 v2 对应路由（含详情与 query）", () => {
  for (const [url, expected] of LEGACY_URL_CASES) {
    assert.equal(matchAdminRouteName(url), expected, `${url} 应落到 ${expected}`);
  }
  // 新前缀口径不回归
  for (const [url, expected] of LEGACY_URL_CASES) {
    const v2Url = `${ADMIN_V2_BASE}${url.slice(ADMIN_LEGACY_BASE.length)}`;
    assert.equal(matchAdminRouteName(v2Url), expected, `${v2Url} 应落到 ${expected}`);
  }
  // 未登记路径不会误命中（调用方按 unknown → 404 兜底）
  assert.equal(matchAdminRouteName("/admin/not-a-page"), null);
  assert.equal(matchAdminRouteName("/admin-v2/not-a-page"), null);
  assert.equal(matchAdminRouteName("/administrator"), null);
});

test("base 激活：旧 /admin 前缀下内链保持 /admin，新 /admin-v2 口径不变", () => {
  try {
    activateAdminBase("/admin/accounts");
    assert.equal(currentAdminBase(), "/admin");
    assert.equal(v2Path("overview"), "/admin");
    assert.equal(v2Path("accounts"), "/admin/accounts");
    assert.equal(
      v2Path("agent-detail", { agentId: "a 1" }, { tab: "channels" }),
      "/admin/agents/a%201?tab=channels",
    );
    assert.equal(v2Path("contests", { contestId: "c-1" }), "/admin/contests/c-1");

    const agentsRoute = findAdminRouteByName("agents");
    const agentDetailRoute = findAdminRouteByName("agent-detail");
    const contestsRoute = findAdminRouteByName("contests");
    assert.ok(agentsRoute && agentDetailRoute && contestsRoute);
    assert.equal(
      adminRouteHrefForLocation(agentsRoute, "/admin/agents/a-1/context/sess-1"),
      "/admin/agents",
    );
    assert.equal(
      adminRouteHrefForLocation(agentDetailRoute, "/admin/agents/a-1/memory/topic/t-1"),
      "/admin/agents/a-1",
    );
    assert.equal(
      adminRouteHrefForLocation(contestsRoute, "/admin/contests/c-1?tab=2"),
      "/admin/contests",
    );

    activateAdminBase("/admin-v2/accounts");
    assert.equal(currentAdminBase(), "/admin-v2");
    assert.equal(v2Path("overview"), "/admin-v2");
    assert.equal(v2Path("accounts"), "/admin-v2/accounts");
    assert.equal(
      adminRouteHrefForLocation(agentDetailRoute, "/admin-v2/agents/a-1/memory/topic/t-1"),
      "/admin-v2/agents/a-1",
    );
  } finally {
    resetAdminBase();
  }
  assert.equal(currentAdminBase(), "/admin-v2");
  assert.equal(v2Path("accounts"), "/admin-v2/accounts");
});

test("旧 /admin 前缀下守卫与登录落点保持前缀（401/403/权限/登录回退）", () => {
  const accountsRoute = findAdminRouteByName("accounts");
  assert.ok(accountsRoute);

  // 401 → 旧前缀登录页并带完整 next
  assert.equal(
    adminLoginPathFor("/admin/agents/a-1?tab=config"),
    `/admin/login?next=${encodeURIComponent("/admin/agents/a-1?tab=config")}`,
  );
  assert.equal(adminLoginPathFor("/admin"), `/admin/login?next=${encodeURIComponent("/admin")}`);
  assert.equal(adminLoginPathFor("/admin/login"), "/admin/login");
  assert.equal(
    adminLoginPathFor("/admin/login?next=%2Fadmin%2Faudit"),
    "/admin/login",
  );

  const base = {
    isPending: false,
    error: null as unknown,
    principal: makePrincipal(),
    pathname: "/admin/audit",
    search: "?page=2",
    route: findAdminRouteByName("audit"),
  };
  assert.deepEqual(resolveAdminGuard({ ...base, error: { status: 401 }, principal: null }), {
    kind: "login",
    to: `/admin/login?next=${encodeURIComponent("/admin/audit?page=2")}`,
  });
  assert.deepEqual(resolveAdminGuard({ ...base, error: { status: 403 }, principal: null }), {
    kind: "forbidden",
    to: "/admin/403",
    state: { from: "/admin/audit?page=2" },
  });
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal([]),
      route: accountsRoute,
      pathname: "/admin/accounts",
      search: "?q=x",
    }),
    {
      kind: "forbidden",
      to: "/admin/403",
      state: { permission: "account:account:read", from: "/admin/accounts?q=x" },
    },
  );
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal(["audit:log:read"]),
    }),
    { kind: "allow" },
  );

  // 登录页回退到当前挂载 base（/admin 进来不会掉回 /admin-v2）
  assert.equal(resolveLoginTarget("", "/admin"), "/admin");
  assert.equal(resolveLoginTarget("?next=", "/admin"), "/admin");
  assert.equal(resolveLoginTarget("?next=%2F%2Fevil.example%2Fx", "/admin"), "/admin");
  assert.equal(
    resolveLoginTarget(`?next=${encodeURIComponent("/admin/contests/c-1")}`, "/admin"),
    "/admin/contests/c-1",
  );
  // 默认口径仍是 /admin-v2
  assert.equal(resolveLoginTarget(""), "/admin-v2");
});

test("AdminV2App 不在 effect cleanup 复位 base（严格模式 mount→cleanup→mount 不串前缀）", () => {
  const source = readFileSync(resolve(import.meta.dirname, "../App.tsx"), "utf8");
  assert.match(source, /activateAdminBase\(location\.pathname\)/);
  const code = source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:])\/\/.*$/gm, "$1");
  assert.doesNotMatch(
    code,
    /resetAdminBase\s*\(/,
    "AdminV2App 内不得调用 resetAdminBase()：严格模式 simulated cleanup 会把 base 复位成 /admin-v2",
  );
});

test("共用 AgentMemoryTopicPage：三个前缀各自生成同前缀返回/状态链接", () => {
  const renderAt = (path: string): string => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return renderToStaticMarkup(
      React.createElement(
        QueryClientProvider,
        { client },
        React.createElement(
          MemoryRouter,
          { initialEntries: [path] },
          React.createElement(
            Routes,
            null,
            React.createElement(Route, {
              path: "/admin/agents/:agentId/memory/topic/:slug",
              element: React.createElement(AgentMemoryTopicPage),
            }),
            React.createElement(Route, {
              path: "/admin-v2/agents/:agentId/memory/topic/:slug",
              element: React.createElement(AgentMemoryTopicPage),
            }),
            React.createElement(Route, {
              path: "/me/agents/:agentId/memory/topic/:slug",
              element: React.createElement(AgentMemoryTopicPage),
            }),
          ),
        ),
      ),
    );
  };

  const escaped = (href: string) => href.replace(/&/g, "&amp;");

  const legacyHtml = renderAt("/admin/agents/a-1/memory/topic/t-9?status=active");
  assert.ok(
    legacyHtml.includes(
      `href="${escaped("/admin/agents/a-1?tab=memory&view=graph&status=active")}"`,
    ),
    `旧前缀共用页返回链接应留在 /admin：${legacyHtml}`,
  );
  assert.ok(!legacyHtml.includes("/admin-v2/"));

  const v2Html = renderAt("/admin-v2/agents/a-1/memory/topic/t-9?status=active");
  assert.ok(
    v2Html.includes(
      `href="${escaped("/admin-v2/agents/a-1?tab=memory&view=graph&status=active")}"`,
    ),
    `v2 前缀共用页返回链接应在 /admin-v2：${v2Html}`,
  );

  const ownerHtml = renderAt("/me/agents/a-1/memory/topic/t-9");
  assert.ok(
    ownerHtml.includes(`href="${escaped("/me/agents/a-1?tab=memory&view=graph")}"`),
    `owner 共用页返回链接应留在 /me：${ownerHtml}`,
  );
  assert.ok(!ownerHtml.includes("/admin"));
});
