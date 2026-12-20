/**
 * T0.1 路由元数据契约：24 条元数据、24 条 route path + contests 详情路径、权限抄录、侧栏分组。
 *
 * 测试内置的 `BACKEND_PERMISSION_SNAPSHOT` 是 2026-12-21 对 backend 所有
 * `require_admin("…")` 调用及权限常量的抄录（文件:行号）；后端权限点变更时需重抄此表。
 * 路由加载走 page-registry（T0.1 为空表），不在此测试真实页面。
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
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const {
  ADMIN_ROUTES,
  ADMIN_GROUPS,
  ADMIN_PLANNED_NAV_GROUPS,
  ADMIN_NAV_GROUPS,
  ADMIN_BREADCRUMBS,
  ADMIN_COMMANDS,
  adminNavGroupsFor,
  findAdminRouteByName,
} = await import("../routes.tsx");
const { ADMIN_V2_BASE, v2Path, v2PathParamNames } = await import("../paths.ts");
const {
  BACKEND_ADMIN_PERMISSION_SNAPSHOT,
  BACKEND_ADMIN_PERMISSIONS,
  can,
} = await import("../api/permissions.ts");
const { ADMIN_PAGE_REGISTRY } = await import("../page-registry.ts");

interface SnapshotEntry {
  readonly code: string;
  readonly source: string;
}

/** 测试内置抄录快照：backend `require_admin("…")` + 权限常量定义。 */
const BACKEND_PERMISSION_SNAPSHOT: readonly SnapshotEntry[] = [
  { code: "account:account:read", source: "backend/app/trading/api/admin_account_routes.py:43" },
  { code: "account:account:write", source: "backend/app/trading/api/admin_account_routes.py:44" },
  { code: "agent:agent:read", source: "backend/app/agent/api/admin_agent_routes.py:127" },
  { code: "agent:agent:write", source: "backend/app/agent/api/admin_agent_routes.py:128" },
  { code: "agent:agent:freeze", source: "backend/app/agent/api/admin_agent_routes.py:129" },
  { code: "risk:mandate:write", source: "backend/app/agent/api/admin_agent_routes.py:130" },
  { code: "agent:credential:rotate", source: "backend/app/agent/api/admin_agent_routes.py:131" },
  { code: "audit:log:read", source: "backend/app/system/api/admin_audit_routes.py:63" },
  { code: "agent:prompt:read", source: "backend/app/agent/api/admin_prompt_routes.py:42" },
  { code: "task:job:run", source: "backend/app/system/domain/task.py:37" },
  { code: "contest:contest:read", source: "backend/app/competition/api/admin_routes.py:60" },
  { code: "contest:contest:write", source: "backend/app/competition/api/admin_routes.py:61" },
  { code: "contest:settle:write", source: "backend/app/competition/api/admin_routes.py:62" },
  { code: "identity:user:read", source: "backend/app/identity/api/admin_user_routes.py:59" },
  { code: "identity:user:write", source: "backend/app/identity/api/admin_user_routes.py:60" },
  {
    code: "notification:notification:read",
    source: "backend/app/notification/api/admin_routes.py:51",
  },
  {
    code: "notification:notification:write",
    source: "backend/app/notification/api/admin_routes.py:52",
  },
  { code: "notification:*", source: "backend/app/notification/api/channel_admin_routes.py:333" },
  { code: "event:stream:read", source: "backend/app/shared/events/api/admin_events_routes.py:60" },
  {
    code: "event:stream:replay",
    source: "backend/app/shared/events/api/admin_events_routes.py:61",
  },
  { code: "event:dlq:write", source: "backend/app/shared/events/api/admin_events_routes.py:62" },
  { code: "audit:log:export", source: "backend/app/system/api/admin_audit_routes.py:64" },
  { code: "config:param:read", source: "backend/app/system/domain/config.py:27" },
  { code: "config:param:write", source: "backend/app/system/domain/config.py:28" },
  { code: "config:param:rollback", source: "backend/app/system/domain/config.py:29" },
  { code: "datasource:endpoint:read", source: "backend/app/system/domain/datasource.py:34" },
  { code: "datasource:endpoint:write", source: "backend/app/system/domain/datasource.py:35" },
  { code: "datasource:task:run", source: "backend/app/system/domain/datasource.py:36" },
  { code: "task:job:read", source: "backend/app/system/domain/task.py:36" },
  { code: "task:job:pause", source: "backend/app/system/domain/task.py:38" },
  { code: "risk:param:write", source: "backend/app/trading/api/admin_risk_routes.py:44" },
  { code: "risk:killswitch:write", source: "backend/app/trading/api/admin_risk_routes.py:45" },
  { code: "*", source: "backend/app/identity/api/admin_deps.py:116" },
];

const SOURCE_PATTERN = /^backend\/.+:\d+$/;

function paramsForTemplate(template: string): Record<string, string> {
  return Object.fromEntries(
    v2PathParamNames(template).map((key) => [key, `value-${key}`]),
  );
}

function fillExpected(template: string, params: Record<string, string>): string {
  const filled = template.replace(/:([A-Za-z0-9_]+)/g, (_m, key: string) => params[key]);
  return `${ADMIN_V2_BASE}/${filled}`;
}

test("24 条路由元数据：name/path 唯一，字段齐全", () => {
  assert.equal(ADMIN_ROUTES.length, 24);
  assert.equal(new Set(ADMIN_ROUTES.map((route) => route.name)).size, 24);

  const groupIds = new Set(ADMIN_GROUPS.map((group) => group.id));
  const allPaths = ADMIN_ROUTES.flatMap((route) =>
    route.detailPath ? [route.path, route.detailPath] : [route.path],
  );
  assert.equal(allPaths.length, 25); // 24 条 route path + contests/:contestId
  assert.equal(new Set(allPaths).size, allPaths.length, "path 必须唯一");

  for (const route of ADMIN_ROUTES) {
    assert.ok(groupIds.has(route.group), `${route.name}: group 非法`);
    assert.ok(route.label.trim().length > 0, `${route.name}: label 为空`);
    assert.equal(typeof route.implemented, "boolean");
    assert.equal(typeof route.element, "function", `${route.name}: element 加载器缺失`);
    assert.equal(route.path.startsWith("/"), false, `${route.name}: path 应相对 /admin-v2`);
    assert.equal(route.path.includes("?"), false, `${route.name}: path 不应带 query`);
    if (!route.hidden) {
      assert.ok(route.icon, `${route.name}: 侧栏项必须有图标`);
    }
    if (route.parent) {
      assert.notEqual(route.parent, route.name, `${route.name}: parent 不能指向自己`);
      assert.ok(findAdminRouteByName(route.parent), `${route.name}: parent 不存在`);
    }
  }
  assert.equal(ADMIN_ROUTES.filter((route) => route.hidden).length, 5);
});

test("v2Path 能还原每个 path 与 contests 详情路径，并正确编码/拼 query", () => {
  assert.equal(v2Path("overview"), "/admin-v2");
  assert.equal(v2Path("accounts"), "/admin-v2/accounts");
  assert.equal(v2Path("contests"), "/admin-v2/contests");
  assert.equal(v2Path("contests", { contestId: "c-1" }), "/admin-v2/contests/c-1");

  for (const route of ADMIN_ROUTES) {
    const params = paramsForTemplate(route.path);
    assert.equal(
      v2Path(route.name, params),
      route.path ? fillExpected(route.path, params) : ADMIN_V2_BASE,
      `${route.name}: path 还原失败`,
    );
    if (route.detailPath) {
      const detailParams = paramsForTemplate(route.detailPath);
      assert.equal(
        v2Path(route.name, detailParams),
        fillExpected(route.detailPath, detailParams),
      );
    }
  }

  assert.equal(
    v2Path("agent-detail", { agentId: "a/1 2" }, { tab: "risk", tag: ["x", "y"], empty: "", skip: undefined }),
    "/admin-v2/agents/a%2F1%202?tab=risk&tag=x&tag=y",
  );
  assert.equal(v2Path("config", {}, { group: undefined, keyword: null, tab: "risk" }), "/admin-v2/config?tab=risk");
  assert.throws(() => v2Path("agent-detail"), /缺少路径参数 agentId/);
});

test("权限点抄录：路由 permission 全部属于后端 require_admin 快照", () => {
  const snapshotCodes = BACKEND_PERMISSION_SNAPSHOT.map((entry) => entry.code);
  assert.equal(new Set(snapshotCodes).size, snapshotCodes.length, "抄录快照自身不能重复");
  assert.equal(snapshotCodes.length, 33);
  for (const entry of BACKEND_PERMISSION_SNAPSHOT) {
    assert.match(entry.source, SOURCE_PATTERN, `${entry.code}: 来源缺文件:行号`);
  }
  const snapshotSet = new Set(snapshotCodes);

  assert.deepEqual(
    [...BACKEND_ADMIN_PERMISSIONS].sort(),
    [...snapshotSet].sort(),
    "permissions.ts 的抄录表与测试内置快照不一致",
  );
  assert.equal(BACKEND_ADMIN_PERMISSION_SNAPSHOT.length, snapshotCodes.length);
  for (const entry of BACKEND_ADMIN_PERMISSION_SNAPSHOT) {
    assert.ok(entry.sources.length > 0, `${entry.permission}: 缺少来源`);
    assert.ok(snapshotSet.has(entry.permission), `${entry.permission}: 不在测试快照`);
    for (const source of entry.sources) {
      assert.match(source, SOURCE_PATTERN, `${entry.permission}: 来源格式 ${source}`);
    }
  }

  for (const route of ADMIN_ROUTES) {
    if (route.permission === undefined) continue;
    assert.ok(
      snapshotSet.has(route.permission),
      `${route.name}: 路由权限 ${route.permission} 不在后端 require_admin 快照`,
    );
  }
  assert.equal(findAdminRouteByName("admins")?.permission, "*");

  const operator = { role: { name: "operator" }, permissions: ["account:account:read"] };
  assert.equal(can(operator, "account:account:read"), true);
  assert.equal(can(operator, "account:account:write"), false);
  assert.equal(can(operator, undefined), true);
  assert.equal(can(null, "account:account:read"), false);
  assert.equal(can({ role: { name: "custom" }, permissions: ["*"] }, "anything:any:write"), true);
  assert.equal(
    can({ role: { name: "custom" }, permissions: ["notification:*"] }, "notification:notification:read"),
    true,
  );
});

test("19 个侧栏项归 6 组（顺序与计数固定），运行期侧栏只收 implemented", () => {
  assert.equal(ADMIN_GROUPS.length, 6);
  assert.equal(ADMIN_PLANNED_NAV_GROUPS.length, 6);
  assert.deepEqual(
    ADMIN_PLANNED_NAV_GROUPS.map((group) => group.id),
    ADMIN_GROUPS.map((group) => group.id),
  );
  assert.deepEqual(
    Object.fromEntries(
      ADMIN_PLANNED_NAV_GROUPS.map((group) => [group.id, group.routes.length]),
    ),
    { overview: 1, operations: 5, agents: 3, platform: 5, messaging: 3, governance: 2 },
  );
  const planned = ADMIN_PLANNED_NAV_GROUPS.flatMap((group) => group.routes);
  assert.equal(planned.length, 19);
  assert.equal(new Set(planned.map((route) => route.name)).size, 19);
  for (const group of ADMIN_PLANNED_NAV_GROUPS) {
    for (const route of group.routes) {
      assert.equal(route.hidden, undefined, `${route.name}: hidden 不该进规划侧栏`);
      assert.equal(route.group, group.id);
      assert.ok(route.icon, `${route.name}: 侧栏项缺图标`);
    }
  }

  const visible = ADMIN_NAV_GROUPS.flatMap((group) => group.routes);
  const expectedVisible = ADMIN_ROUTES.filter(
    (route) => route.implemented && !route.hidden && route.icon,
  );
  assert.deepEqual(
    visible.map((route) => route.name),
    expectedVisible.map((route) => route.name),
  );
  for (const route of visible) {
    assert.equal(route.implemented, true, `${route.name}: 未实现的路由进了侧栏`);
    assert.equal(route.hidden, undefined);
  }
  for (const route of ADMIN_ROUTES) {
    if (!route.implemented || route.hidden) {
      assert.equal(
        visible.some((navRoute) => navRoute.name === route.name),
        false,
        `${route.name}: 未实现/隐藏路由不应进侧栏`,
      );
    }
  }

  // 合成探测：只把 accounts 标成 implemented（其余强制 false，隔离已落地页面），
  // 验证只有它出现在运营组，且受权限过滤约束。
  const probeRoutes = ADMIN_ROUTES.map((route) =>
    route.name === "accounts"
      ? { ...route, implemented: true }
      : { ...route, implemented: false },
  );
  const withPermission = adminNavGroupsFor(
    { role: { name: "operator" }, permissions: ["account:account:read"] },
    probeRoutes,
  );
  assert.equal(withPermission.length, 1);
  assert.equal(withPermission[0].id, "operations");
  assert.deepEqual(
    withPermission[0].routes.map((route) => route.name),
    ["accounts"],
  );
  assert.deepEqual(adminNavGroupsFor({ role: { name: "viewer" }, permissions: [] }, probeRoutes), []);
});

test("page-registry 与面包屑：空表契约、父级链完整", () => {
  const registered = Object.keys(ADMIN_PAGE_REGISTRY).sort();
  const implemented = ADMIN_ROUTES.filter((route) => route.implemented)
    .map((route) => route.name)
    .sort();
  assert.deepEqual(registered, implemented, "implemented 路由与注册表必须一一对应");

  for (const route of ADMIN_ROUTES) {
    if (route.implemented) {
      assert.equal(typeof ADMIN_PAGE_REGISTRY[route.name], "function");
    } else {
      assert.equal(ADMIN_PAGE_REGISTRY[route.name], undefined);
      assert.equal(typeof route.element, "function");
    }
  }

  assert.deepEqual(
    ADMIN_BREADCRUMBS["context-session"].map((route) => route.name),
    ["agents", "agent-detail", "context-session"],
  );
  assert.deepEqual(
    ADMIN_BREADCRUMBS["memory-topic"].map((route) => route.name),
    ["agents", "agent-detail", "memory-topic"],
  );
  for (const route of ADMIN_ROUTES) {
    const crumbs = ADMIN_BREADCRUMBS[route.name];
    assert.equal(crumbs[crumbs.length - 1]?.name, route.name);
  }
  assert.equal(ADMIN_COMMANDS.length, expectedVisibleCount());
});

function expectedVisibleCount(): number {
  return ADMIN_ROUTES.filter((route) => route.implemented && !route.hidden).length;
}
