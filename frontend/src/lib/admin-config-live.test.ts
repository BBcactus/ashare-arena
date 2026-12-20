/**
 * 配置中心 / 数据接口页的实时刷新与直达定位：
 * - URL `q` 搜索过滤、`focus` 高亮「已定位」；
 * - 配置页与数据接口页挂载 10s 轮询（页面隐藏暂停）+ 窗口 focus 重取 + 显示上次更新时间；
 * - 保存/开关成功立即回显（setQueryData）并给一次性 toast；失败留在弹窗内可重试。
 *
 * 用假查询对象顶掉 useQuery（SSR 不发请求），只验证渲染结果与 mutation 回调。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";
import type { AdminDatasourceItem } from "./admin-api.ts";

const queryModule = "data:text/javascript," + encodeURIComponent(
  `const emptyQuery = () => ({
     data: undefined, isLoading: false, isPending: false, isFetching: false,
     isError: false, error: null, isPlaceholderData: false, dataUpdatedAt: 0,
     refetch() {},
   });
   export const useQuery = (options) => {
     const key = options.queryKey.join(":");
     (globalThis.__adminLiveOptions ||= {})[key] = options;
     return (globalThis.__adminLiveQueries || {})[key] ?? emptyQuery();
   };
   export const useMutation = (options) => {
     globalThis.__adminMutations.push(options);
     return {
       isPending: Boolean(globalThis.__adminMutationPending),
       isError: Boolean(globalThis.__adminMutationError),
       error: globalThis.__adminMutationError ?? null,
       variables: globalThis.__adminMutationVariables,
       mutate() {},
       reset() {},
     };
   };
   export const useQueryClient = () => ({
     invalidateQueries(call) {
       globalThis.__adminInvalidations.push(call);
       return Promise.resolve();
     },
     setQueryData(key, updater) {
       const mapKey = key.join(":");
       const current = (globalThis.__adminLiveQueries || {})[mapKey]?.data;
       const next = typeof updater === "function" ? updater(current) : updater;
       globalThis.__adminDataWrites.push({ key: mapKey, next });
       return next;
     },
   });`,
);

const apiModule = "data:text/javascript," + encodeURIComponent(
  `const fail = () => { throw new Error("渲染测试不该发请求"); };
   export const adminMeQueryOptions = { queryKey: ["admin", "me"], queryFn: fail };
   export const listAdminConfig = fail;
   export const listAdminConfigHistory = fail;
   export const updateAdminConfig = fail;
   export const rollbackAdminConfig = fail;
   export const listAdminDatasources = fail;
   export const getAdminDatasourceHealth = fail;
   export const updateAdminDatasource = fail;
   export const probeAdminDatasource = fail;
   export const runAdminDatasource = fail;
   export const getAdminRouting = fail;
   export const listAdminSources = fail;
   export const setAdminRouting = fail;
   export const updateAdminSourceCapability = fail;`,
);

const sonnerModule = "data:text/javascript," + encodeURIComponent(
  `export const toast = {
     success: (message) => globalThis.__adminToasts.push(message),
     error: (message) => globalThis.__adminToasts.push("error:" + message),
   };`,
);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@tanstack/react-query") return nextResolve(queryModule, context);
    if (specifier === "@/lib/admin-api") return nextResolve(apiModule, context);
    if (specifier === "sonner") return nextResolve(sonnerModule, context);
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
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

const { AdminConfigPage } = await import("../pages/admin/AdminConfigPage.tsx");
const { AdminDatasourcesPage } = await import("../pages/admin/AdminDatasourcesPage.tsx");
const { DatasourceToggleConfirm } = await import(
  "../components/admin/datasource-toggle-dialog.tsx"
);

const UPDATED_AT = Date.parse("2026-12-20T10:00:00+08:00");

const ME = {
  admin: { id: "a1", username: "alice", display_name: "Alice" },
  role: { name: "operator", description: "运营" },
  permissions: [
    "config:param:read",
    "config:param:write",
    "config:param:rollback",
    "datasource:endpoint:read",
    "datasource:endpoint:write",
    "datasource:task:run",
  ],
  session_id: "s1",
};

function configEntry(
  key: string,
  value: unknown,
  group: string,
  valueType = "float"
) {
  return {
    key,
    scope: "global",
    value,
    value_type: valueType,
    description: null,
    group,
    editable: true,
    readonly_reason: null,
    updated_by: "alice",
    updated_at: "2026-12-20T09:00:00+08:00",
  };
}

const CONFIG_LIST = {
  items: [
    configEntry("risk.kill_switch", false, "risk", "bool"),
    configEntry("risk.default.max_position_pct", 0.2, "risk"),
    configEntry("agent.allow_web", true, "agent", "bool"),
  ],
  groups: ["agent", "risk"],
  hardcoded: [],
  as_of: "2026-12-20T10:00:00+08:00",
};

function health(state = "never") {
  return {
    state,
    job: null,
    jobs: ["auction-process"],
    started_at: null,
    finished_at: null,
    duration_ms: null,
    result: null,
    error: null,
    last_success_at: null,
  };
}

const AUCTION: AdminDatasourceItem = {
  id: "auction_process",
  source: "sina",
  source_label: "新浪",
  kind: "竞价过程帧（09:15–09:25）",
  description: "逐帧虚拟匹配价/量 + 五档，落 auction_frame 与 09:25 定盘快照 auction_daily 分工",
  url: null,
  schedule: "interval",
  schedule_label: "间隔",
  weekly: false,
  at: null,
  job_names: ["auction-process"],
  stored: {},
  effective: { enabled: false, interval_seconds: 20 },
  defaults: { enabled: false, interval_seconds: 20 },
  editable: ["enabled", "interval_seconds"],
  limits: {},
  config_keys: { enabled: "collection.auction_process.enabled" },
  note: "09:15–09:25 竞价过程逐帧采集，只交易时段；默认关，在「数据接口」页打开即时生效，不需要改 env / 重启",
  health: health(),
};

const QUOTE: AdminDatasourceItem = {
  ...AUCTION,
  id: "quote_snapshot",
  source: "eastmoney",
  source_label: "东财",
  kind: "个股实时快照",
  description: "五档盘口与逐笔成交",
  job_names: ["quote-snapshot"],
  effective: { enabled: true, interval_seconds: 5 },
  defaults: { enabled: true, interval_seconds: 5 },
  config_keys: { enabled: "collection.quote_snapshot.enabled" },
  note: null,
  health: health("ok"),
};

const DATASOURCE_LIST = {
  items: [AUCTION, QUOTE],
  sources: [
    { id: "sina", label: "新浪" },
    { id: "eastmoney", label: "东财" },
  ],
  schedules: [{ id: "interval", label: "间隔" }],
  health_baseline: "客户端健康基线",
  as_of: "2026-12-20T10:00:00+08:00",
};

const HEALTH_BOARD = {
  items: [
    {
      id: "auction_process",
      kind: AUCTION.kind,
      source: "sina",
      source_label: "新浪",
      schedule: "interval",
      at: null,
      interval_seconds: 20,
      health: health(),
    },
  ],
  scheduler: {
    enabled: true,
    force_session: false,
    interval_seconds: 60,
    running: [],
    done: 0,
    server_time: "2026-12-20T10:00:00+08:00",
  },
  health_baseline: "客户端健康基线",
  as_of: "2026-12-20T10:00:00+08:00",
};

function query(data: unknown, overrides: Record<string, unknown> = {}) {
  return {
    data,
    isLoading: false,
    isPending: false,
    isFetching: false,
    isError: false,
    error: null,
    isPlaceholderData: false,
    dataUpdatedAt: UPDATED_AT,
    refetch() {},
    ...overrides,
  };
}

function render(
  Component: () => JSX.Element,
  entry: string,
  queries: Record<string, unknown>,
  mutationError?: Error | null,
  mutationPending = false,
  mutationVariables?: unknown
) {
  Object.assign(globalThis, {
    __adminLiveQueries: queries,
    __adminLiveOptions: {},
    __adminMutations: [],
    __adminInvalidations: [],
    __adminDataWrites: [],
    __adminToasts: [],
    __adminMutationError: mutationError ?? null,
    __adminMutationPending: mutationPending,
    __adminMutationVariables: mutationVariables,
  });
  const html = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      { initialEntries: [entry] },
      createElement(Component)
    )
  );
  return {
    html,
    options: (globalThis as any).__adminLiveOptions as Record<string, any>,
    mutations: (globalThis as any).__adminMutations as Array<Record<string, any>>,
    invalidations: (globalThis as any).__adminInvalidations as Array<Record<string, any>>,
    writes: (globalThis as any).__adminDataWrites as Array<{ key: string; next: any }>,
    toasts: (globalThis as any).__adminToasts as string[],
  };
}

function liveInterval(options: Record<string, any> | undefined) {
  assert.ok(options, "应存在实时轮询配置");
  assert.equal(typeof options.refetchInterval, "function", "应挂实时轮询函数");
  assert.equal(options.refetchOnWindowFocus, true, "切回窗口应重取");
  const previous = (globalThis as any).document;
  try {
    delete (globalThis as any).document;
    assert.equal(options.refetchInterval(), 10_000, "无 document（SSR）时按可见处理");
    (globalThis as any).document = { visibilityState: "hidden" };
    assert.equal(options.refetchInterval(), false, "页面隐藏时暂停轮询");
    (globalThis as any).document = { visibilityState: "visible" };
    assert.equal(options.refetchInterval(), 10_000, "页面可见时 10s 轮询");
  } finally {
    if (previous === undefined) delete (globalThis as any).document;
    else (globalThis as any).document = previous;
  }
}

test("配置中心：q 搜索过滤 + focus 高亮定位 + 实时刷新状态与保存即时回显", () => {
  const { html, options, mutations, writes, toasts, invalidations } = render(
    AdminConfigPage,
    "/admin/config?q=%E7%86%94%E6%96%AD&focus=risk.kill_switch",
    {
      "admin:me": query(ME),
      "admin:config:": query(CONFIG_LIST),
    }
  );
  assert.match(html, /紧急停止开关/);
  assert.match(html, /risk\.kill_switch/);
  assert.match(html, /已定位/);
  assert.match(html, /bg-accent\/60/);
  assert.doesNotMatch(html, /risk\.default\.max_position_pct/, "q 过滤掉不匹配配置项");
  assert.doesNotMatch(html, /没有符合条件的配置/);
  assert.match(html, /上次更新 10:00:00/);
  assert.match(html, /每 10 秒自动刷新/);

  liveInterval(options["admin:config:"]);

  const updated = { ...CONFIG_LIST.items[0], value: true, updated_by: "bob" };
  const save = mutations[0];
  assert.equal(typeof save.onSuccess, "function");
  save.onSuccess(updated);
  assert.deepEqual(toasts, ["已保存「紧急停止开关」，新值从下一次判断开始生效"]);
  assert.equal(writes[0]?.key, "admin:config:");
  assert.equal(
    writes[0]?.next.items.find((item: any) => item.key === "risk.kill_switch")
      ?.value,
    true,
    "保存成功后先用返回值替换该行，不等下一次轮询"
  );
  assert.ok(
    invalidations.some(
      (call) =>
        JSON.stringify(call.queryKey) === JSON.stringify(["admin", "config"])
    ),
    "保存后 invalidate 配置查询与后端对账"
  );
});

test("配置中心：搜索无结果走 EmptyState 并可清除搜索，刷新失败标在更新时间旁", () => {
  const { html } = render(AdminConfigPage, "/admin/config?q=zzz-no-such-key", {
    "admin:me": query(ME),
    "admin:config:": query(CONFIG_LIST, {
      isError: true,
      error: new Error("请求失败：HTTP 500"),
      isFetching: true,
    }),
  });
  assert.match(html, /没有匹配「zzz-no-such-key」的配置项/);
  assert.match(html, /清除搜索/);
  assert.match(html, /刷新失败/);
  assert.match(html, /刷新失败，下面仍是上次的结果/);
});

test("数据接口：focus=auction_process 显示竞价行实际状态/默认值/说明并高亮，挂 10s 实时刷新", () => {
  const { html, options, mutations, writes, toasts, invalidations } = render(
    AdminDatasourcesPage,
    "/admin/datasources?focus=auction_process",
    {
      "admin:me": query(ME),
      "admin:datasources": query(DATASOURCE_LIST),
      "admin:datasources:health": query(HEALTH_BOARD),
    }
  );
  assert.match(html, /竞价过程帧（09:15–09:25）/);
  assert.match(html, /auction_process/);
  assert.match(html, /已暂停/);
  assert.match(html, /默认关/);
  assert.match(html, /已定位/);
  assert.match(html, /bg-accent\/60/);
  assert.match(html, /打开即时生效，不需要改 env \/ 重启/);
  assert.match(html, /上次更新 10:00:00/);
  assert.match(html, /quote_snapshot/, "聚焦模式不隐藏其它端点");

  liveInterval(options["admin:datasources"]);
  liveInterval(options["admin:datasources:health"]);

  // mutation 顺序：save(0) → toggleEnabled(1) → probe/run；后面是路由卡的 mutation。
  const toggle = mutations[1];
  assert.equal(typeof toggle.onSuccess, "function");
  const updated = {
    ...AUCTION,
    stored: { enabled: true },
    effective: { enabled: true, interval_seconds: 20 },
    changed: ["enabled"],
  };
  toggle.onSuccess(updated, AUCTION);
  assert.deepEqual(toasts, [
    "已启用「竞价过程帧（09:15–09:25）」，立即生效",
  ]);
  assert.equal(writes[0]?.key, "admin:datasources");
  assert.equal(
    writes[0]?.next.items.find((item: any) => item.id === "auction_process")
      ?.effective.enabled,
    true,
    "开关成功后立即用返回值更新该行"
  );
  assert.ok(
    invalidations.some(
      (call) =>
        JSON.stringify(call.queryKey) ===
        JSON.stringify(["admin", "datasources"])
    )
  );
});

test("数据接口：q=竞价 只留竞价端点；无匹配走 EmptyState 并提供清除搜索", () => {
  const hit = render(AdminDatasourcesPage, "/admin/datasources?q=%E7%AB%9E%E4%BB%B7", {
    "admin:me": query(ME),
    "admin:datasources": query(DATASOURCE_LIST),
    "admin:datasources:health": query(HEALTH_BOARD),
  });
  assert.match(hit.html, /竞价过程帧（09:15–09:25）/);
  assert.doesNotMatch(hit.html, /quote_snapshot/);
  assert.doesNotMatch(hit.html, /个股实时快照/);

  const miss = render(AdminDatasourcesPage, "/admin/datasources?q=no-such-endpoint", {
    "admin:me": query(ME),
    "admin:datasources": query(DATASOURCE_LIST),
    "admin:datasources:health": query(HEALTH_BOARD),
  });
  assert.match(miss.html, /没有匹配「no-such-endpoint」的采集端点/);
  assert.match(miss.html, /清除搜索/);
  assert.doesNotMatch(miss.html, /<table/);
});

test("开关确认内容：默认关/立即生效说明 + 失败内联可重试 + 进行中禁用", () => {
  const noop = () => {};
  const normal = renderToStaticMarkup(
    createElement(DatasourceToggleConfirm, {
      target: AUCTION,
      pending: false,
      error: null,
      onCancel: noop,
      onConfirm: noop,
    })
  );
  assert.match(normal, /已暂停/);
  assert.match(normal, /已启用/);
  assert.match(normal, /默认关/);
  assert.match(normal, /保存后立即生效，无需重启/);
  assert.match(normal, /打开即时生效，不需要改 env \/ 重启/);
  assert.match(normal, /确认启用/);
  assert.match(normal, /取消/);
  assert.doesNotMatch(normal, /重试/);

  const failed = renderToStaticMarkup(
    createElement(DatasourceToggleConfirm, {
      target: AUCTION,
      pending: false,
      error: Object.assign(new Error("无权限执行该操作"), { status: 403 }),
      onCancel: noop,
      onConfirm: noop,
    })
  );
  assert.match(failed, /role="alert"/);
  assert.match(
    failed,
    /启用失败：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号/
  );
  assert.match(failed, /重试/);
  assert.doesNotMatch(failed, /确认启用/);

  const pending = renderToStaticMarkup(
    createElement(DatasourceToggleConfirm, {
      target: AUCTION,
      pending: true,
      error: null,
      onCancel: noop,
      onConfirm: noop,
    })
  );
  assert.match(pending, /处理中…/);
  assert.match(pending, /disabled=""/);
});
