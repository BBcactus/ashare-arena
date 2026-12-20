/**
 * T0.3 守卫 + 登录 + 错误页测试。
 *
 * 覆盖三层：
 * 1. 纯模型：`safeAdminNext` / `adminLoginPathFor` / `resolveAdminGuard` / 强制改密校验 /
 *    登录落点与 429 倒计时 / `Retry-After` 解析（含 429 envelope 兜底）；
 * 2. 登录 API：`loginAdminV2` 的请求头、Cookie 凭据与 429 错误对象（stub fetch）；
 * 3. SSR：StatePage 族错误页、LoginPage（`?changed=1`、密码显隐切换按钮）、
 *    ForcePasswordChange、RequireAdminV2 的 loading / 连接失败 / 强制改密 / 放行分支；
 *    401/403 跳转目标通过纯函数断言（Navigate 的副作用在 SSR 不执行）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, join, resolve } from "node:path";
import ts from "typescript";
import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { AdminLoginResult, AdminPrincipal } from "../../lib/admin-api";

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
  ADMIN_FORBIDDEN_PATH,
  ADMIN_LOGIN_PATH,
  adminErrorStatus,
  adminLoginPathFor,
  resolveAdminGuard,
  safeAdminNext,
} = await import("../shell/guard-model.ts");
const { readAdminForbiddenState } = await import("../pages/errors/forbidden-state.ts");
const { MIN_PASSWORD_LENGTH, validatePasswordChange } = await import(
  "../shell/change-password-model.ts"
);
const {
  loginPasswordChanged,
  rateLimitCountdownSeconds,
  rateLimitMessage,
  resolveLoginTarget,
} = await import("../pages/login/login-model.ts");
const {
  AdminLoginError,
  DEFAULT_LOGIN_RETRY_AFTER_SECONDS,
  isRateLimitedLoginError,
  loginAdminV2,
  loginRetryAfterSecondsOf,
  parseRetryAfterSeconds,
} = await import("../api/login.ts");
const { StatePage } = await import("../ui/state-page.tsx");
const { ForbiddenPage } = await import("../pages/errors/ForbiddenPage.tsx");
const { NotFoundPage } = await import("../pages/errors/NotFoundPage.tsx");
const { ConnectionError } = await import("../pages/errors/ConnectionError.tsx");
const { LoginPage } = await import("../pages/login/LoginPage.tsx");
const { ForcePasswordChange } = await import("../shell/ForcePasswordChange.tsx");
const { RequireAdminV2 } = await import("../shell/RequireAdminV2.tsx");
const { ADMIN_ROUTES, findAdminRouteByName } = await import("../routes.tsx");
const { loadAdminPage } = await import("../page-registry.ts");
const { adminMeQueryOptions } = await import("../../lib/admin-api.ts");
const { FileQuestion } = await import("lucide-react");

type InitialEntry = NonNullable<
  React.ComponentProps<typeof MemoryRouter>["initialEntries"]
>[number];

const PERMISSIONS = [
  "contest:contest:read",
  "agent:agent:read",
  "account:account:read",
  "audit:log:read",
];

function makePrincipal(
  options: {
    readonly mustChangePassword?: boolean;
    readonly permissions?: readonly string[];
    readonly displayName?: string | null;
  } = {},
): AdminPrincipal {
  return {
    admin: {
      id: "admin-7",
      username: "ops_li",
      display_name: options.displayName === undefined ? "李运营" : options.displayName,
      role: "operator",
      status: "active",
      must_change_password: options.mustChangePassword ?? false,
      last_login_at: null,
      created_at: "2026-01-01T00:00:00Z",
    },
    role: { name: "operator", description: null },
    permissions: [...(options.permissions ?? PERMISSIONS)],
    session_id: "sess-1",
  };
}

function makeClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      // retryOnMount: false 模拟「已挂载的查询处于 error 态」：SSR 首帧不会再被乐观态改成 pending。
      queries: { retry: false, retryOnMount: false, staleTime: Infinity, gcTime: Infinity },
    },
  });
}

function renderRoutes(
  client: QueryClient,
  initialEntry: InitialEntry,
  routes: readonly React.ReactElement[],
): string {
  return renderToStaticMarkup(
    React.createElement(
      QueryClientProvider,
      { client },
      React.createElement(
        MemoryRouter,
        { initialEntries: [initialEntry] },
        React.createElement(Routes, null, ...routes),
      ),
    ),
  );
}

function renderPage(
  initialEntry: InitialEntry,
  page: React.ReactElement,
  client: QueryClient = makeClient(),
): string {
  return renderRoutes(client, initialEntry, [
    React.createElement(Route, { path: "*", element: page }),
  ]);
}

interface FetchCall {
  readonly url: string;
  readonly init: RequestInit | undefined;
}

function stubFetch(
  handler: (url: string, init?: RequestInit) => Response | Promise<Response>,
): { readonly calls: readonly FetchCall[]; restore: () => void } {
  const original = globalThis.fetch;
  const calls: FetchCall[] = [];
  globalThis.fetch = (async (
    input: Parameters<typeof fetch>[0],
    init?: Parameters<typeof fetch>[1],
  ) => {
    const url =
      typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    calls.push({ url, init });
    return handler(url, init);
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = original; } };
}

async function captureError(promise: Promise<unknown>): Promise<unknown> {
  let captured: unknown;
  let threw = false;
  try {
    await promise;
  } catch (error) {
    captured = error;
    threw = true;
  }
  assert.equal(threw, true, "期望抛出错误但调用成功");
  return captured;
}

async function seedMeClient(
  handler: (url: string, init?: RequestInit) => Response | Promise<Response>,
): Promise<QueryClient> {
  const stub = stubFetch(handler);
  const client = makeClient();
  try {
    await client.fetchQuery(adminMeQueryOptions);
  } catch {
    // 401/403/5xx/断网都留在 QueryClient 缓存里供 useQuery 读取。
  } finally {
    stub.restore();
  }
  return client;
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

// ---------------------------------------------------------------------------
// 纯模型：next 白名单与守卫判定
// ---------------------------------------------------------------------------

test("safeAdminNext：只接受 /admin-v2 与 /admin 边界前缀的站内路径", () => {
  assert.equal(safeAdminNext("/admin-v2"), "/admin-v2");
  assert.equal(
    safeAdminNext("/admin-v2/accounts?tab=1&page=2"),
    "/admin-v2/accounts?tab=1&page=2",
  );
  assert.equal(safeAdminNext("/admin-v2/agents/agent-1#memory"), "/admin-v2/agents/agent-1#memory");
  assert.equal(safeAdminNext("/admin/users/3?x=1"), "/admin/users/3?x=1");
  assert.equal(safeAdminNext("/admin"), "/admin");

  for (const bad of [
    "//evil.example/admin-v2",
    "https://evil.example/admin-v2",
    "http://127.0.0.1/admin-v2",
    "javascript:alert(1)",
    "/\\evil.example/admin-v2",
    "/admin-v2\\evil",
    "/admin-v2/\u0000x",
    "/admin-v2\n/evil",
    "/admin-v2x/evil",
    "/administrator",
    "/admin-v2/../..//evil.example",
    "/admin-v2/%2e%2e/%2e%2e//evil.example",
    "/admin-v2/%ZZ",
    "admin-v2/accounts",
    "",
    "   ",
    null,
    undefined,
  ]) {
    assert.equal(safeAdminNext(bad), null, `应拒绝 ${JSON.stringify(bad)}`);
  }
});

test("adminLoginPathFor：401 目标带完整 pathname+search 的 next，已在登录页不带 next", () => {
  assert.equal(ADMIN_LOGIN_PATH, "/admin-v2/login");
  assert.equal(ADMIN_FORBIDDEN_PATH, "/admin-v2/403");

  const fullPath = "/admin-v2/accounts?tab=holdings&q=a+b&page=2";
  assert.equal(
    adminLoginPathFor(fullPath),
    `/admin-v2/login?next=${encodeURIComponent(fullPath)}`,
  );
  assert.equal(adminLoginPathFor("/admin-v2/agents?tab=memory"), `/admin-v2/login?next=${encodeURIComponent("/admin-v2/agents?tab=memory")}`);
  assert.equal(adminLoginPathFor("/admin-v2"), "/admin-v2/login?next=%2Fadmin-v2");

  assert.equal(adminLoginPathFor(ADMIN_LOGIN_PATH), ADMIN_LOGIN_PATH);
  assert.equal(adminLoginPathFor(`${ADMIN_LOGIN_PATH}?next=%2Fadmin-v2%2Faccounts`), ADMIN_LOGIN_PATH);
  assert.equal(adminLoginPathFor(`${ADMIN_LOGIN_PATH}/extra`), ADMIN_LOGIN_PATH);
  assert.equal(adminLoginPathFor("//evil.example"), ADMIN_LOGIN_PATH);
  assert.equal(adminLoginPathFor("https://evil.example"), ADMIN_LOGIN_PATH);
  assert.equal(adminLoginPathFor("/other"), ADMIN_LOGIN_PATH);
});

test("adminErrorStatus：读取数字 status，其它一律 0", () => {
  assert.equal(adminErrorStatus({ status: 401 }), 401);
  assert.equal(adminErrorStatus({ status: 0 }), 0);
  assert.equal(adminErrorStatus(new Error("x")), 0);
  assert.equal(adminErrorStatus(null), 0);
  assert.equal(adminErrorStatus(undefined), 0);
  assert.equal(adminErrorStatus({ status: "401" }), 0);
});

test("resolveAdminGuard：loading / 401 / 403 / 5xx / 断网 / 强制改密 / 权限不足 / 放行", () => {
  const accountsRoute = findAdminRouteByName("accounts");
  const agentsRoute = findAdminRouteByName("agents");
  const overviewRoute = findAdminRouteByName("overview");
  assert.ok(accountsRoute && agentsRoute && overviewRoute);
  assert.equal(accountsRoute.permission, "account:account:read");

  const base = {
    isPending: false,
    error: null as unknown,
    principal: makePrincipal(),
    pathname: "/admin-v2/accounts",
    search: "?tab=2&q=a+b",
    route: accountsRoute,
  };

  // 1. pending 优先于任何错误/数据
  assert.deepEqual(
    resolveAdminGuard({ ...base, isPending: true, error: { status: 401 }, principal: null }),
    { kind: "loading" },
  );

  // 2. 401 → 登录页，next 保留 pathname+search
  {
    const decision = resolveAdminGuard({ ...base, error: { status: 401 }, principal: null });
    assert.deepEqual(decision, {
      kind: "login",
      to: `/admin-v2/login?next=${encodeURIComponent("/admin-v2/accounts?tab=2&q=a+b")}`,
    });
  }

  // 3. 403（/admin/me 被拒）→ 403 页，不跳登录
  {
    const decision = resolveAdminGuard({ ...base, error: { status: 403 }, principal: null });
    assert.deepEqual(decision, {
      kind: "forbidden",
      to: "/admin-v2/403",
      state: { from: "/admin-v2/accounts?tab=2&q=a+b" },
    });
  }

  // 4. 5xx / 断网 / 其它非 401/403 错误 → 连接失败页
  assert.deepEqual(resolveAdminGuard({ ...base, error: { status: 503 }, principal: null }), {
    kind: "connection",
    status: 503,
  });
  assert.deepEqual(resolveAdminGuard({ ...base, error: new TypeError("Failed to fetch"), principal: null }), {
    kind: "connection",
    status: 0,
  });
  assert.deepEqual(resolveAdminGuard({ ...base, error: { status: 404 }, principal: null }), {
    kind: "connection",
    status: 404,
  });

  // 5. 无错误但也没有 principal → 连接失败（不当作已登录）
  assert.deepEqual(resolveAdminGuard({ ...base, principal: undefined }), {
    kind: "connection",
    status: 0,
  });
  assert.deepEqual(resolveAdminGuard({ ...base, principal: null }), {
    kind: "connection",
    status: 0,
  });

  // 6. must_change_password 优先于路由权限校验
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal({ mustChangePassword: true, permissions: [] }),
    }),
    { kind: "force-password" },
  );

  // 7. 路由要求的权限点不在 principal.permissions → 403，带所需权限点与来源路径
  assert.deepEqual(
    resolveAdminGuard({ ...base, principal: makePrincipal({ permissions: [] }) }),
    {
      kind: "forbidden",
      to: "/admin-v2/403",
      state: { permission: "account:account:read", from: "/admin-v2/accounts?tab=2&q=a+b" },
    },
  );
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal({ permissions: ["audit:log:read"] }),
      pathname: "/admin-v2/agents",
      search: "",
      route: agentsRoute,
    }),
    {
      kind: "forbidden",
      to: "/admin-v2/403",
      state: { permission: "agent:agent:read", from: "/admin-v2/agents" },
    },
  );

  // 8. 有权限 / 路由无权限要求 / 未知路由 → 放行
  assert.deepEqual(resolveAdminGuard(base), { kind: "allow" });
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal({ permissions: [] }),
      pathname: "/admin-v2",
      search: "",
      route: overviewRoute,
    }),
    { kind: "allow" },
  );
  assert.deepEqual(
    resolveAdminGuard({
      ...base,
      principal: makePrincipal({ permissions: [] }),
      route: undefined,
    }),
    { kind: "allow" },
  );
});

test("readAdminForbiddenState：只读非空字符串，from 走站内白名单", () => {
  assert.deepEqual(readAdminForbiddenState(null), {});
  assert.deepEqual(readAdminForbiddenState("x"), {});
  assert.deepEqual(readAdminForbiddenState({}), {});
  assert.deepEqual(readAdminForbiddenState({ permission: "", from: "" }), {});
  assert.deepEqual(readAdminForbiddenState({ permission: 1, from: ["/admin-v2"] }), {});
  assert.deepEqual(
    readAdminForbiddenState({
      permission: "audit:log:read",
      from: "/admin-v2/audit?page=2",
    }),
    { permission: "audit:log:read", from: "/admin-v2/audit?page=2" },
  );
  assert.deepEqual(readAdminForbiddenState({ from: "//evil.example/x" }), {});
  assert.deepEqual(readAdminForbiddenState({ from: "https://evil.example/admin-v2" }), {});
  assert.deepEqual(readAdminForbiddenState({ from: "/other" }), {});
});

// ---------------------------------------------------------------------------
// 纯模型：强制改密 + 登录页落点 / 429 文案
// ---------------------------------------------------------------------------

test("validatePasswordChange：当前密码必填、新密码至少 12 位、两次输入一致", () => {
  assert.equal(MIN_PASSWORD_LENGTH, 12);
  assert.equal(validatePasswordChange({ oldPassword: "", newPassword: "", confirm: "" }), "请输入当前密码");
  assert.equal(
    validatePasswordChange({ oldPassword: "old", newPassword: "short", confirm: "short" }),
    "新密码至少 12 位",
  );
  assert.equal(
    validatePasswordChange({ oldPassword: "old", newPassword: "12345678901", confirm: "12345678901" }),
    "新密码至少 12 位",
  );
  assert.equal(
    validatePasswordChange({ oldPassword: "old", newPassword: "123456789012", confirm: "123456789013" }),
    "两次输入的新密码不一致",
  );
  assert.equal(
    validatePasswordChange({ oldPassword: "old", newPassword: "123456789012", confirm: "123456789012" }),
    null,
  );
});

test("resolveLoginTarget / loginPasswordChanged：?next= 只认站内路径，非法回运行总览", () => {
  const path = "/admin-v2/agents?tab=memory&id=7";
  assert.equal(
    resolveLoginTarget(`?next=${encodeURIComponent(path)}`),
    path,
  );
  assert.equal(
    resolveLoginTarget(`?next=${encodeURIComponent("/admin/audit?page=3")}`),
    "/admin/audit?page=3",
  );
  assert.equal(resolveLoginTarget("?next=%2Fadmin-v2"), "/admin-v2");
  assert.equal(resolveLoginTarget(""), "/admin-v2");
  assert.equal(resolveLoginTarget("?next="), "/admin-v2");
  assert.equal(resolveLoginTarget("?next=%2F%2Fevil.example%2Fx"), "/admin-v2");
  assert.equal(resolveLoginTarget("?next=https%3A%2F%2Fevil.example%2Fadmin-v2"), "/admin-v2");
  assert.equal(resolveLoginTarget("?next=javascript%3Aalert(1)"), "/admin-v2");
  assert.equal(resolveLoginTarget("?next=%2Fother"), "/admin-v2");

  assert.equal(loginPasswordChanged("?changed=1"), true);
  assert.equal(loginPasswordChanged("?changed=0"), false);
  assert.equal(loginPasswordChanged(""), false);
  assert.equal(loginPasswordChanged("?next=%2Fadmin-v2%3Fchanged%3D1"), false);
});

test("429 倒计时：剩余秒数取整向上、归零后文案与可重试状态", () => {
  assert.equal(rateLimitCountdownSeconds(null, 1_000), 0);
  assert.equal(rateLimitCountdownSeconds(10_000, 4_001), 6);
  assert.equal(rateLimitCountdownSeconds(10_000, 10_000), 0);
  assert.equal(rateLimitCountdownSeconds(10_000, 12_000), 0);

  assert.equal(rateLimitMessage(7), "尝试次数过多，请在 7 秒后重试");
  assert.equal(rateLimitMessage(1), "尝试次数过多，请在 1 秒后重试");
  assert.equal(rateLimitMessage(0), "尝试次数过多，请稍后重试");
});

// ---------------------------------------------------------------------------
// Retry-After 解析 + 登录 API
// ---------------------------------------------------------------------------

test("parseRetryAfterSeconds：整数秒、HTTP-date、非法值", () => {
  assert.equal(parseRetryAfterSeconds("30"), 30);
  assert.equal(parseRetryAfterSeconds(" 9 "), 9);
  assert.equal(parseRetryAfterSeconds("0"), null);
  assert.equal(parseRetryAfterSeconds("-5"), null);
  assert.equal(parseRetryAfterSeconds("abc"), null);
  assert.equal(parseRetryAfterSeconds(""), null);
  assert.equal(parseRetryAfterSeconds(null), null);
  assert.equal(parseRetryAfterSeconds(undefined), null);

  const now = 1_700_000_000_000;
  assert.equal(parseRetryAfterSeconds(new Date(now + 12_000).toUTCString(), now), 12);
  assert.equal(parseRetryAfterSeconds(new Date(now - 1_000).toUTCString(), now), 1);
});

test("AdminLoginError：loginRetryAfterSecondsOf / isRateLimitedLoginError", () => {
  const rateLimited = new AdminLoginError("尝试次数过多", 429, 17);
  assert.equal(rateLimited.status, 429);
  assert.equal(loginRetryAfterSecondsOf(rateLimited), 17);
  assert.equal(isRateLimitedLoginError(rateLimited), true);

  const bare429 = new AdminLoginError("尝试次数过多", 429);
  assert.equal(loginRetryAfterSecondsOf(bare429), null);
  assert.equal(isRateLimitedLoginError(bare429), true);

  assert.equal(loginRetryAfterSecondsOf({ retryAfterSeconds: 5 }), 5);
  assert.equal(loginRetryAfterSecondsOf({ retryAfterSeconds: 0 }), null);
  assert.equal(loginRetryAfterSecondsOf({ status: 429 }), null);
  assert.equal(loginRetryAfterSecondsOf(null), null);
  assert.equal(isRateLimitedLoginError({ status: 429 }), true);
  assert.equal(isRateLimitedLoginError({ status: 401 }), false);
  assert.equal(isRateLimitedLoginError(null), false);
});

test("loginAdminV2：POST /admin/auth/login，带 Cookie 凭据与 X-Admin-Request 头，成功返回 data", async () => {
  const result: AdminLoginResult = {
    ...makePrincipal(),
    expires_at: "2026-12-22T00:00:00Z",
  };
  const stub = stubFetch(() => jsonResponse({ code: 0, message: "ok", data: result }));
  try {
    const actual = await loginAdminV2("ops_li", "secret-pass-999");
    assert.deepEqual(actual, result);
    assert.equal(stub.calls.length, 1);
    assert.equal(stub.calls[0].url, "/api/v1/admin/auth/login");
    const init = stub.calls[0].init;
    assert.equal(init?.method, "POST");
    assert.equal(init?.credentials, "include");
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("Accept"), "application/json");
    assert.equal(headers.get("Content-Type"), "application/json");
    assert.equal(headers.get("X-Admin-Request"), "1");
    assert.deepEqual(JSON.parse(String(init?.body)), {
      username: "ops_li",
      password: "secret-pass-999",
    });
  } finally {
    stub.restore();
  }
});

test("loginAdminV2：429 优先取 Retry-After 响应头，缺失时回退 envelope detail，默认 60 秒", async () => {
  // 1. 响应头优先
  {
    const stub = stubFetch(() =>
      jsonResponse(
        {
          code: 429,
          message: "登录尝试次数过多，请稍后再试",
          data: { code: "auth.rate_limited", detail: { retry_after_seconds: 99 } },
        },
        429,
        { "Retry-After": "7" },
      ),
    );
    try {
      const error = await captureError(loginAdminV2("ops_li", "bad-pass-000"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.status, 429);
      assert.equal(error.retryAfterSeconds, 7);
      assert.equal(error.message, "登录尝试次数过多，请稍后再试");
      assert.equal(isRateLimitedLoginError(error), true);
      assert.equal(loginRetryAfterSecondsOf(error), 7);
    } finally {
      stub.restore();
    }
  }

  // 2. 没有响应头 → envelope detail
  {
    const stub = stubFetch(() =>
      jsonResponse({
        code: 429,
        message: "登录尝试次数过多，请稍后再试",
        data: { code: "auth.rate_limited", detail: { retry_after_seconds: 42 } },
      }, 429),
    );
    try {
      const error = await captureError(loginAdminV2("ops_li", "bad-pass-000"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.retryAfterSeconds, 42);
    } finally {
      stub.restore();
    }
  }

  // 3. 两者都没有 → 默认 60 秒；消息缺省回退 HTTP 状态文案
  {
    const stub = stubFetch(() => jsonResponse({ code: 429, message: "", data: null }, 429));
    try {
      const error = await captureError(loginAdminV2("ops_li", "bad-pass-000"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.retryAfterSeconds, DEFAULT_LOGIN_RETRY_AFTER_SECONDS);
      assert.equal(error.message, "请求失败：HTTP 429");
    } finally {
      stub.restore();
    }
  }
});

test("loginAdminV2：401 错误文案、非 JSON 响应与业务错误码", async () => {
  // 401 账号密码错误
  {
    const stub = stubFetch(() => jsonResponse({ code: 401, message: "用户名或密码错误", data: null }, 401));
    try {
      const error = await captureError(loginAdminV2("ops_li", "wrong-pass-000"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.status, 401);
      assert.equal(error.retryAfterSeconds, null);
      assert.equal(error.message, "用户名或密码错误");
      assert.equal(isRateLimitedLoginError(error), false);
    } finally {
      stub.restore();
    }
  }

  // 200 但返回非 JSON
  {
    const stub = stubFetch(() => new Response("not-json", { status: 200, headers: { "Content-Type": "text/plain" } }));
    try {
      const error = await captureError(loginAdminV2("ops_li", "secret-pass-999"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.message, "响应不是合法 JSON");
      assert.equal(error.retryAfterSeconds, null);
    } finally {
      stub.restore();
    }
  }

  // 200 但业务 code !== 0
  {
    const stub = stubFetch(() => jsonResponse({ code: 40301, message: "账号已被禁用", data: null }));
    try {
      const error = await captureError(loginAdminV2("ops_li", "secret-pass-999"));
      assert.ok(error instanceof AdminLoginError);
      assert.equal(error.message, "账号已被禁用");
      assert.equal(error.status, 200);
      assert.equal(isRateLimitedLoginError(error), false);
    } finally {
      stub.restore();
    }
  }
});

// ---------------------------------------------------------------------------
// SSR：错误页 / 登录页 / 强制改密
// ---------------------------------------------------------------------------

test("StatePage 族：403 显示所需权限点且不渲染业务内容，非法 from 不进入登录链接", () => {
  const forbiddenHtml = renderRoutes(
    makeClient(),
    {
      pathname: "/admin-v2/403",
      state: { permission: "audit:log:read", from: "/admin-v2/audit?page=2" },
    },
    [
      React.createElement(Route, {
        path: "/admin-v2/403",
        element: React.createElement(ForbiddenPage),
      }),
    ],
  );
  assert.ok(forbiddenHtml.includes('role="alert"'), "403 页应有 role=alert");
  assert.ok(forbiddenHtml.includes("当前管理员没有访问这个页面的权限"));
  assert.ok(forbiddenHtml.includes("需要权限点："));
  assert.ok(forbiddenHtml.includes("审计日志读取"));
  assert.ok(forbiddenHtml.includes("audit:log:read"));
  assert.ok(forbiddenHtml.includes("回运行总览"));
  assert.ok(forbiddenHtml.includes('href="/admin-v2"'));
  assert.ok(forbiddenHtml.includes("重新登录为其它账号"));
  assert.ok(
    forbiddenHtml.includes(
      `href="/admin-v2/login?next=${encodeURIComponent("/admin-v2/audit?page=2")}"`,
    ),
    "403 页的重新登录链接应带上原始站内路径",
  );
  assert.ok(!forbiddenHtml.includes("admin-v2-login-username"), "403 页不包含登录表单");
  assert.ok(!forbiddenHtml.includes("BUSINESS"), "403 页不渲染任何业务数据");

  // 直接访问 403（无 state）：无权限点提示，登录链接不带 next
  const bareHtml = renderPage("/admin-v2/403", React.createElement(ForbiddenPage));
  assert.ok(bareHtml.includes("当前管理员没有访问这个页面的权限"));
  assert.ok(!bareHtml.includes("需要权限点："));
  assert.ok(bareHtml.includes('href="/admin-v2/login"'));

  // 非法 from（协议相对地址）被过滤，不进入登录链接
  const badFromHtml = renderRoutes(
    makeClient(),
    {
      pathname: "/admin-v2/403",
      state: { permission: "agent:agent:read", from: "//evil.example/x" },
    },
    [
      React.createElement(Route, {
        path: "/admin-v2/403",
        element: React.createElement(ForbiddenPage),
      }),
    ],
  );
  assert.ok(badFromHtml.includes("Agent 读取"));
  assert.ok(badFromHtml.includes("agent:agent:read"));
  assert.ok(badFromHtml.includes('href="/admin-v2/login"'));
  assert.ok(!badFromHtml.includes("evil.example"));
  assert.ok(!badFromHtml.includes("next="));
});

test("StatePage 族：404 / 连接失败 / StatePage 统一角色与出口", () => {
  const notFoundHtml = renderPage("/admin-v2/does-not-exist", React.createElement(NotFoundPage));
  assert.ok(notFoundHtml.includes('role="alert"'));
  assert.ok(notFoundHtml.includes("页面不存在"));
  assert.ok(notFoundHtml.includes("回运行总览"));
  assert.ok(notFoundHtml.includes('href="/admin-v2"'));
  assert.ok(!notFoundHtml.includes("admin-v2-root"), "壳内 404 不重复整屏根节点");

  const serverErrorHtml = renderPage(
    "/admin-v2/accounts",
    React.createElement(ConnectionError, {
      error: Object.assign(new Error("upstream exploded"), { status: 503 }),
      status: 503,
    }),
  );
  assert.ok(serverErrorHtml.includes("后台连接失败"));
  assert.ok(serverErrorHtml.includes("服务暂时不可用，请稍后重试"));
  assert.ok(serverErrorHtml.includes("重试"));
  assert.ok(serverErrorHtml.includes('href="/admin-v2/login"'));
  assert.ok(serverErrorHtml.includes("重新登录"));

  const networkHtml = renderPage(
    "/admin-v2/accounts",
    React.createElement(ConnectionError, { error: new TypeError("Failed to fetch") }),
  );
  assert.ok(networkHtml.includes("后台连接失败"));
  assert.ok(networkHtml.includes("网络连接失败，请检查网络后重试"));

  // StatePage 可直接内嵌渲染并带 detail
  const stateHtml = renderToStaticMarkup(
    React.createElement(StatePage, {
      icon: FileQuestion,
      title: "自定义状态",
      description: "说明文字",
      detail: React.createElement("span", null, "DETAIL"),
      actions: React.createElement("button", { type: "button" }, "动作"),
      fullPage: true,
    }),
  );
  assert.ok(stateHtml.includes("admin-v2-root"));
  assert.ok(stateHtml.includes('role="alert"'));
  assert.ok(stateHtml.includes("自定义状态"));
  assert.ok(stateHtml.includes("DETAIL"));
  assert.ok(stateHtml.includes("动作"));
});

test("LoginPage：?changed=1 提示改密完成；密码显隐切换按钮与禁用态；错误文案不内联写死", () => {
  const changedHtml = renderRoutes(
    makeClient(),
    "/admin-v2/login?changed=1",
    [
      React.createElement(Route, {
        path: "/admin-v2/login",
        element: React.createElement(LoginPage),
      }),
    ],
  );
  assert.ok(changedHtml.includes("管理后台"));
  assert.ok(changedHtml.includes("密码已修改"));
  assert.ok(changedHtml.includes("原会话已全部失效，请用新密码重新登录。"));
  assert.ok(changedHtml.includes('id="admin-v2-login-username"'));
  assert.ok(changedHtml.includes('id="admin-v2-login-password"'));
  assert.ok(changedHtml.includes('type="password"'));
  assert.ok(changedHtml.includes("显示密码"));
  assert.ok(changedHtml.includes('aria-pressed="false"'));
  assert.ok(changedHtml.includes("登录"));
  assert.ok(changedHtml.includes("disabled"), "空表单时登录按钮应禁用");

  const plainHtml = renderRoutes(makeClient(), "/admin-v2/login", [
    React.createElement(Route, {
      path: "/admin-v2/login",
      element: React.createElement(LoginPage),
    }),
  ]);
  assert.ok(!plainHtml.includes("密码已修改"), "没有 ?changed=1 时不显示改密提示");
  assert.ok(plainHtml.includes("请使用管理员账号登录"));
  assert.ok(!plainHtml.includes("adminErrorMessage"), "页面不应把错误文案函数名漏到可见文案");
});

test("ForcePasswordChange：整屏强制改密（不进壳、不显示业务），复用统一表单字段与 12 位提示", () => {
  const html = renderPage(
    "/admin-v2/accounts",
    React.createElement(ForcePasswordChange, { principal: makePrincipal({ mustChangePassword: true }) }),
  );
  assert.ok(html.includes('class="admin-v2-root'), "强制改密应是整屏根节点");
  assert.ok(html.includes("首次登录需修改密码"));
  assert.ok(html.includes("李运营"));
  assert.ok(html.includes("改密后所有会话失效"));
  assert.ok(html.includes('id="admin-v2-old-password"'));
  assert.ok(html.includes('id="admin-v2-new-password"'));
  assert.ok(html.includes('id="admin-v2-confirm-password"'));
  assert.ok(html.includes("新密码（至少 12 位）"));
  assert.ok(html.includes("修改密码并重新登录"));
  assert.ok(!html.includes("取消"), "强制改密页不能取消");
  assert.ok(!html.includes("BUSINESS"));

  // display_name 为空时回退 username
  const fallbackHtml = renderPage(
    "/admin-v2/accounts",
    React.createElement(ForcePasswordChange, {
      principal: makePrincipal({ mustChangePassword: true, displayName: null }),
    }),
  );
  assert.ok(fallbackHtml.includes("ops_li"));

  // 对话框与强制改密共用表单（不重复实现校验/提交）
  const dialogSource = readFileSync(
    resolve(import.meta.dirname, "../shell/ChangePasswordDialog.tsx"),
    "utf8",
  );
  assert.ok(dialogSource.includes("ChangePasswordForm"));
  assert.ok(!dialogSource.includes("validatePasswordChange"));
  assert.ok(!dialogSource.includes("admin-v2-old-password"), "字段 id 只在共享表单里定义一次");
});

// ---------------------------------------------------------------------------
// RequireAdminV2 SSR：真实查询缓存下的分支渲染
// ---------------------------------------------------------------------------

function requireRoutes(): readonly React.ReactElement[] {
  return [
    React.createElement(
      Route,
      { element: React.createElement(RequireAdminV2) },
      React.createElement(Route, {
        path: "/admin-v2/accounts",
        element: React.createElement("div", { "data-testid": "business" }, "BUSINESS"),
      }),
    ),
  ];
}

test("RequireAdminV2：pending 显示骨架屏且不渲染业务", () => {
  const html = renderRoutes(makeClient(), "/admin-v2/accounts", requireRoutes());
  assert.ok(html.includes("正在确认管理员身份"));
  assert.ok(html.includes('aria-busy="true"'));
  assert.ok(!html.includes("BUSINESS"));
});

test("RequireAdminV2：已登录且有权 → 渲染业务；改密未完成 → 整屏强制改密；权限不足/403/401 → 不渲染业务", async () => {
  // 放行
  {
    const client = makeClient();
    client.setQueryData(adminMeQueryOptions.queryKey, makePrincipal());
    const html = renderRoutes(client, "/admin-v2/accounts?tab=2", requireRoutes());
    assert.ok(html.includes("BUSINESS"));
    assert.ok(!html.includes("正在确认管理员身份"));
    assert.ok(!html.includes("首次登录需修改密码"));
  }

  // must_change_password → 强制改密，不渲染业务
  {
    const client = makeClient();
    client.setQueryData(
      adminMeQueryOptions.queryKey,
      makePrincipal({ mustChangePassword: true }),
    );
    const html = renderRoutes(client, "/admin-v2/accounts", requireRoutes());
    assert.ok(html.includes("首次登录需修改密码"));
    assert.ok(html.includes("admin-v2-new-password"));
    assert.ok(!html.includes("BUSINESS"));
  }

  // 路由权限不足 → Navigate（SSR 无副作用）→ 不渲染业务、不渲染登录表单
  {
    const client = makeClient();
    client.setQueryData(
      adminMeQueryOptions.queryKey,
      makePrincipal({ permissions: ["audit:log:read"] }),
    );
    const html = renderRoutes(client, "/admin-v2/accounts", requireRoutes());
    assert.equal(html, "");
    assert.ok(!html.includes("BUSINESS"));
  }

  // /admin/me 403 → Navigate 到 403（不跳登录）→ 不渲染业务
  {
    const client = await seedMeClient(() =>
      jsonResponse({ code: 403, message: "缺少权限", data: null }, 403),
    );
    const html = renderRoutes(client, "/admin-v2/accounts", requireRoutes());
    assert.equal(html, "");
    assert.ok(!html.includes("BUSINESS"));
    assert.ok(!html.includes("admin-v2-login-username"));
  }

  // /admin/me 401 → Navigate 到登录（带 next）→ 不渲染业务
  {
    const client = await seedMeClient(() =>
      jsonResponse({ code: 401, message: "未登录", data: null }, 401),
    );
    const html = renderRoutes(client, "/admin-v2/accounts?tab=2", requireRoutes());
    assert.equal(html, "");
    assert.ok(!html.includes("BUSINESS"));
  }
});

test("RequireAdminV2：/admin/me 5xx 与断网 → 连接失败页（可重试/重新登录）", async () => {
  {
    const client = await seedMeClient(() =>
      jsonResponse({ code: 500, message: "upstream error", data: null }, 500),
    );
    const html = renderRoutes(client, "/admin-v2/accounts", requireRoutes());
    assert.ok(html.includes("后台连接失败"));
    assert.ok(html.includes("服务暂时不可用，请稍后重试"));
    assert.ok(html.includes("重试"));
    assert.ok(html.includes('href="/admin-v2/login"'));
    assert.ok(!html.includes("BUSINESS"));
  }

  {
    const client = await seedMeClient(() => {
      throw new TypeError("Failed to fetch");
    });
    const html = renderRoutes(client, "/admin-v2/accounts", requireRoutes());
    assert.ok(html.includes("后台连接失败"));
    assert.ok(html.includes("网络连接失败，请检查网络后重试"));
    assert.ok(!html.includes("BUSINESS"));
  }
});

// ---------------------------------------------------------------------------
// 路由接线 + 隔离约束
// ---------------------------------------------------------------------------

test("登录/403 路由已启用并注册 loader；App 把业务路由包进 RequireAdminV2", async () => {
  const loginRoute = findAdminRouteByName("login");
  const forbiddenRoute = findAdminRouteByName("forbidden");
  assert.ok(loginRoute && forbiddenRoute);
  assert.equal(loginRoute.implemented, true);
  assert.equal(forbiddenRoute.implemented, true);
  assert.equal(ADMIN_ROUTES.find((route) => route.name === "login")?.implemented, true);
  assert.equal(ADMIN_ROUTES.find((route) => route.name === "forbidden")?.implemented, true);

  const loginModule = await loadAdminPage("login");
  const forbiddenModule = await loadAdminPage("forbidden");
  assert.equal(typeof loginModule.default, "function");
  assert.equal(typeof forbiddenModule.default, "function");

  const appSource = readFileSync(resolve(import.meta.dirname, "../App.tsx"), "utf8");
  assert.ok(appSource.includes('new Set(["login", "forbidden"])'));
  assert.ok(
    /element=\{<RequireAdminV2 \/>\}[\s\S]*?element=\{<AdminShell \/>\}/.test(appSource),
    "RequireAdminV2 必须包在 AdminShell 外层",
  );
  assert.ok(appSource.includes("element={<NotFoundPage />}"), "壳内 * 兜底应是 404 页");
  assert.ok(!appSource.includes('Navigate to={ADMIN_V2_BASE} replace />'), "兜底不再静默跳回总览");
});

test("隔离约束：admin-v2 源码不 import 旧 admin / 旧布局与行情组件", () => {
  const root = resolve(import.meta.dirname, "..");
  const files: string[] = [];
  const walk = (dir: string) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === "__tests__") continue;
      const full = join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.(ts|tsx)$/.test(entry.name)) files.push(full);
    }
  };
  walk(root);
  assert.ok(files.length > 0);

  const forbiddenImport =
    /(?:from\s+|import\s*\(\s*)["']@\/(?:pages\/admin|components\/admin|components\/market|components\/layout)(?:\/|["'])/;
  for (const file of files) {
    const source = readFileSync(file, "utf8");
    assert.ok(
      !forbiddenImport.test(source),
      `${file} 不得 import 旧 admin / 旧布局 / 行情组件`,
    );
  }
});
