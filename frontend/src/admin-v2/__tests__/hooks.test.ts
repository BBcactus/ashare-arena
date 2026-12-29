/**
 * T0.5 hooks 与 API 层测试（设计文档 §5.2）。
 *
 * 覆盖验收点：
 * - `api/query-keys.ts`：filter 规范化（去空、排序、数组去空）、key 根隔离、tab 前缀；
 * - `api/invalidate.ts`：每个 mutation 都有失效映射、未知 mutation 抛错、代表性映射口径；
 * - `api/use-admin-mutation.ts`：纯构造器调用 invalidate 映射、成功/失败 toast、409 冲突不走 toast；
 * - `api/use-live-query.ts`：轮询/暂停/focus 口径与 `lastUpdatedAt` / `isStale`（严格超过 2× 间隔）；
 * - `api/use-url-list-state.ts`：默认值不进 URL、序列化顺序稳定、改筛选/关键词重置 page、保留无关参数；
 * - hooks 的 SSR 渲染探针（`useAdminMutation` / `useLiveQuery` / `useUrlListState`）。
 *
 * 被测模块必须在静态 import helper 之后动态加载（helper 注册 `@/` 与 .tsx 解析钩子）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";

// `useAdminMutation` 依赖 sonner；SSR 测试进程里换成无害桩，避免加载浏览器侧运行时。
stubSsrModule(
  "sonner",
  "export const toast = { success() {}, error() {}, message() {}, warning() {} }; export default toast;",
);

const { ADMIN_V2_QUERY_ROOT, normalizeQueryFilter, qk } = await import(
  "../api/query-keys.ts"
);
const {
  ADMIN_MUTATION_INVALIDATIONS,
  ADMIN_MUTATION_NAMES,
  adminInvalidationKeys,
} = await import("../api/invalidate.ts");
const {
  createAdminMutationOptions,
  isAdminConflictError,
  useAdminMutation,
} = await import("../api/use-admin-mutation.ts");
const { liveQueryMeta, liveQueryOptions, useLiveQuery } = await import(
  "../api/use-live-query.ts"
);
const {
  buildUrlListSearch,
  resetUrlListSearch,
  urlListFilterSearch,
  urlListKeywordSearch,
  urlListPageSearch,
  urlListStateFromSearch,
  urlListStateHasActiveFilters,
  useUrlListState,
} = await import("../api/use-url-list-state.ts");
const { LAST_UPDATED_DEFAULT_INTERVAL_MS } = await import(
  "../ui/last-updated.tsx"
);

type MutationKey = Parameters<typeof adminInvalidationKeys>[0];

function keyIds(keys: readonly (readonly unknown[])[]): string[] {
  return keys.map((key) => JSON.stringify(key));
}

function assertHasKey(
  keys: readonly (readonly unknown[])[],
  expected: readonly unknown[],
  label: string,
): void {
  assert.ok(
    keyIds(keys).includes(JSON.stringify(expected)),
    `${label} 应包含 key ${JSON.stringify(expected)}，实际 ${JSON.stringify(keys)}`,
  );
}

// ---------------------------------------------------------------------------
// query-keys
// ---------------------------------------------------------------------------

test("query-keys：filter 规范化去掉 undefined/null/空串/空数组并按键排序", () => {
  assert.deepEqual(normalizeQueryFilter(), {});
  assert.deepEqual(normalizeQueryFilter(null), {});
  assert.deepEqual(normalizeQueryFilter({}), {});
  assert.deepEqual(
    normalizeQueryFilter({
      status: "",
      keyword: "   ",
      owner: undefined,
      agentId: null,
      page: 2,
      includeArchived: false,
      count: 0,
    }),
    { count: 0, includeArchived: false, page: 2 },
  );
  assert.deepEqual(Object.keys(normalizeQueryFilter({ b: "2", a: "1", c: "3" })), [
    "a",
    "b",
    "c",
  ]);
  assert.deepEqual(
    normalizeQueryFilter({
      status: ["open", "", undefined, "closed"],
      tags: [],
      nested: ["", null],
    }),
    { status: ["open", "closed"] },
  );
});

test("query-keys：同义 filter 命中同一 key，空 filter 与无参一致", () => {
  assert.deepEqual(
    qk.accounts.list({ status: "active", keyword: "alice" }),
    qk.accounts.list({ keyword: "alice", status: "active" }),
  );
  assert.deepEqual(qk.accounts.list(), qk.accounts.list({}));
  assert.deepEqual(
    qk.accounts.list({ status: "active", keyword: "  ", ownerId: undefined }),
    qk.accounts.list({ status: "active" }),
  );
  assert.deepEqual(qk.events.list({ page: 2 }), qk.events.list({ page: 2, type: "" }));
});

test("query-keys：所有 key 以 admin-v2 为根，tab / tabPrefix / detail 关系正确", () => {
  const samples: readonly (readonly unknown[])[] = [
    qk.overview(),
    qk.accounts.all(),
    qk.accounts.list(),
    qk.accounts.list({ status: "active" }),
    qk.accounts.detail("a1"),
    qk.accounts.positions("a1"),
    qk.accounts.orders("a1", { page: 2 }),
    qk.accounts.trades("a1"),
    qk.accounts.triggers("a1"),
    qk.accounts.ledger("a1"),
    qk.accounts.rules("a1"),
    qk.agents.all(),
    qk.agents.list(),
    qk.agents.detail("g1"),
    qk.agents.tabPrefix("g1", "tools"),
    qk.agents.tab("g1", "tools"),
    qk.agents.tab("g1", "tools", 2),
    qk.agents.runs("g1"),
    qk.agents.audit("g1"),
    qk.agents.apiKeys("g1"),
    qk.agents.subscriptions("g1"),
    qk.contests.all(),
    qk.contests.list(),
    qk.contests.detail(7),
    qk.contests.entries(7, { page: 3 }),
    qk.leaderboard.all(),
    qk.leaderboard.list(),
    qk.leaderboard.history(),
    qk.capital.all(),
    qk.capital.list(),
    qk.users.all(),
    qk.users.list(),
    qk.users.detail("u1"),
    qk.config.all(),
    qk.config.list(),
    qk.config.list("risk"),
    qk.config.history("risk.max", { page: 1 }),
    qk.risk.all(),
    qk.risk.status(),
    qk.risk.breakers(),
    qk.datasources.all(),
    qk.datasources.list(),
    qk.datasources.health(),
    qk.datasources.routing(),
    qk.datasources.sources(),
    qk.dataHealth.all(),
    qk.dataHealth.overview(),
    qk.dataHealth.tables(),
    qk.tasks.all(),
    qk.tasks.list(),
    qk.tasks.history(),
    qk.events.all(),
    qk.events.list(),
    qk.events.detail(9),
    qk.events.deliveries(9),
    qk.dlq.all(),
    qk.dlq.list(),
    qk.subscriptions.all(),
    qk.subscriptions.list(),
    qk.audit.all(),
    qk.audit.list(),
    qk.audit.trace("trace-1"),
    qk.admins.all(),
    qk.admins.list(),
    qk.admins.roles(),
    qk.admins.sessions(),
    qk.admins.sessions("adm1"),
    qk.notifications.all(),
    qk.notifications.stats(),
    qk.notifications.channels(),
    qk.notifications.list(),
  ];
  for (const key of samples) {
    assert.equal(key[0], ADMIN_V2_QUERY_ROOT, `key 根应为 ${ADMIN_V2_QUERY_ROOT}`);
  }

  const prefix = qk.agents.tabPrefix("g1", "tools");
  const tab = qk.agents.tab("g1", "tools", 2);
  assert.deepEqual(tab.slice(0, prefix.length), [...prefix]);
  assert.equal(prefix.length, 5);
  assert.equal(tab[5], 2);
  assert.equal(qk.agents.tab("g1", "tools")[5], null);
  assert.deepEqual(qk.agents.detail("g1").slice(0, 4), [
    ADMIN_V2_QUERY_ROOT,
    "agents",
    "detail",
    "g1",
  ]);
  assert.notDeepEqual(qk.agents.detail("g1"), qk.agents.tabPrefix("g1", "tools"));
  assert.equal(qk.config.list()[3], null);
  assert.equal(qk.config.list("risk")[3], "risk");
  assert.equal(qk.admins.sessions()[3], null);
});

// ---------------------------------------------------------------------------
// invalidate
// ---------------------------------------------------------------------------

test("invalidate：每个 mutation 都有失效条目，未知名字直接抛错", () => {
  assert.ok(ADMIN_MUTATION_NAMES.length > 0);
  assert.deepEqual(
    [...Object.keys(ADMIN_MUTATION_INVALIDATIONS)].sort(),
    [...ADMIN_MUTATION_NAMES].sort(),
  );
  for (const name of ADMIN_MUTATION_NAMES) {
    const keys = adminInvalidationKeys(name);
    assert.ok(Array.isArray(keys) && keys.length > 0, `${name} 应至少失效一个 key`);
    for (const key of keys) {
      assert.equal(key[0], ADMIN_V2_QUERY_ROOT, `${name} 的 key 根应为 ${ADMIN_V2_QUERY_ROOT}`);
    }
  }
  assert.throws(
    () => adminInvalidationKeys("nope" as MutationKey),
    /未知的管理端 mutation：nope/,
  );
});

test("invalidate：账户 / 本金池映射", () => {
  assert.deepEqual(adminInvalidationKeys("accounts.create"), [
    qk.accounts.all(),
    qk.overview(),
  ]);
  const bound = adminInvalidationKeys("accounts.bind", {
    accountId: "acc-1",
    agentId: "agent-1",
  });
  assertHasKey(bound, qk.accounts.all(), "accounts.bind");
  assertHasKey(bound, qk.overview(), "accounts.bind");
  assertHasKey(bound, qk.accounts.detail("acc-1"), "accounts.bind");
  assertHasKey(bound, qk.agents.detail("agent-1"), "accounts.bind");

  const unbound = adminInvalidationKeys("accounts.unbind", { accountId: "acc-1" });
  assertHasKey(unbound, qk.accounts.detail("acc-1"), "accounts.unbind");
  assert.ok(!keyIds(unbound).includes(JSON.stringify(qk.agents.all())));

  assert.deepEqual(adminInvalidationKeys("capital.grant"), [
    qk.capital.all(),
    qk.audit.all(),
    qk.overview(),
  ]);
});

test("invalidate：赛事映射带排行榜与账户列表，按 contestId 带详情", () => {
  const created = adminInvalidationKeys("contests.create");
  assert.deepEqual(created, [
    qk.contests.all(),
    qk.leaderboard.all(),
    qk.accounts.list(),
    qk.overview(),
  ]);

  const cancelled = adminInvalidationKeys("contests.cancel", { contestId: 42 });
  assertHasKey(cancelled, qk.contests.detail(42), "contests.cancel");
});

test("invalidate：Agent 映射按 tab 前缀 / 详情 / 全部 handler 分流", () => {
  const tabbed = adminInvalidationKeys("agents.setWebAccess", {
    agentId: "agent-1",
    agentTab: "tools",
  });
  assertHasKey(tabbed, qk.agents.list(), "agents.setWebAccess");
  assertHasKey(tabbed, qk.audit.all(), "agents.setWebAccess");
  assertHasKey(tabbed, qk.agents.tabPrefix("agent-1", "tools"), "agents.setWebAccess");
  assert.ok(!keyIds(tabbed).includes(JSON.stringify(qk.agents.detail("agent-1"))));

  const detail = adminInvalidationKeys("agents.update", { agentId: "agent-1" });
  assertHasKey(detail, qk.agents.detail("agent-1"), "agents.update");
  assert.ok(!keyIds(detail).includes(JSON.stringify(qk.agents.all())));

  const all = adminInvalidationKeys("agents.updateStatus", {});
  assertHasKey(all, qk.agents.all(), "agents.updateStatus");
  assertHasKey(all, qk.agents.list(), "agents.updateStatus");
  assertHasKey(all, qk.audit.all(), "agents.updateStatus");
});

test("invalidate：配置 / 风控 / 数据源 / 任务 / 管理员 / 通知走 resource + audit + overview", () => {
  const config = adminInvalidationKeys("config.update", { configKey: "risk.max" });
  assertHasKey(config, qk.config.all(), "config.update");
  assertHasKey(config, qk.audit.all(), "config.update");
  assertHasKey(config, qk.overview(), "config.update");
  assertHasKey(config, qk.config.history("risk.max"), "config.update");

  const kill = adminInvalidationKeys("risk.setKillSwitch");
  assertHasKey(kill, qk.risk.all(), "risk.setKillSwitch");
  assertHasKey(kill, qk.audit.all(), "risk.setKillSwitch");
  assertHasKey(kill, qk.overview(), "risk.setKillSwitch");

  const routing = adminInvalidationKeys("datasources.setRouting");
  assertHasKey(routing, qk.datasources.all(), "datasources.setRouting");

  const task = adminInvalidationKeys("tasks.run");
  assertHasKey(task, qk.tasks.all(), "tasks.run");

  const admin = adminInvalidationKeys("admins.forceLogout", { adminId: "adm-1" });
  assertHasKey(admin, qk.admins.all(), "admins.forceLogout");
  assertHasKey(admin, qk.admins.sessions("adm-1"), "admins.forceLogout");
  assertHasKey(admin, qk.audit.all(), "admins.forceLogout");

  const user = adminInvalidationKeys("users.resetPassword", { userId: "u-1" });
  assertHasKey(user, qk.users.all(), "users.resetPassword");
  assertHasKey(user, qk.users.detail("u-1"), "users.resetPassword");

  const notify = adminInvalidationKeys("notifications.sendTest");
  assertHasKey(notify, qk.notifications.all(), "notifications.sendTest");
  assertHasKey(notify, qk.audit.all(), "notifications.sendTest");

  const orphan = adminInvalidationKeys("dataHealth.archiveOrphanAccount", {
    accountId: "acc-9",
  });
  assertHasKey(orphan, qk.dataHealth.all(), "dataHealth.archiveOrphanAccount");
  assertHasKey(orphan, qk.accounts.all(), "dataHealth.archiveOrphanAccount");
});

test("invalidate：事件重放 / 发布 / DLQ 映射", () => {
  const replay = adminInvalidationKeys("events.replay", { eventId: 9 });
  assertHasKey(replay, qk.events.all(), "events.replay");
  assertHasKey(replay, qk.dlq.all(), "events.replay");
  assertHasKey(replay, qk.subscriptions.all(), "events.replay");
  assertHasKey(replay, qk.audit.all(), "events.replay");
  assertHasKey(replay, qk.events.detail(9), "events.replay");

  const publish = adminInvalidationKeys("events.publish");
  assert.deepEqual(publish, [qk.events.all(), qk.audit.all(), qk.overview()]);

  for (const name of ["events.requeueDeadLetter", "events.discardDeadLetter"] as const) {
    const keys = adminInvalidationKeys(name);
    assertHasKey(keys, qk.events.all(), name);
    assertHasKey(keys, qk.dlq.all(), name);
    assertHasKey(keys, qk.subscriptions.all(), name);
    assertHasKey(keys, qk.audit.all(), name);
  }
});

// ---------------------------------------------------------------------------
// useAdminMutation（纯构造器）
// ---------------------------------------------------------------------------

function makeRuntime(options: {
  readonly failKeys?: readonly string[];
} = {}) {
  const invalidated: unknown[] = [];
  const successes: string[] = [];
  const errors: string[] = [];
  const runtime = {
    queryClient: {
      invalidateQueries(filters: { queryKey: readonly unknown[] }) {
        invalidated.push(filters.queryKey);
        const marker = String(filters.queryKey[1]);
        if (options.failKeys?.includes(marker)) {
          return Promise.reject(new Error(`invalidate failed: ${marker}`));
        }
        return Promise.resolve();
      },
    },
    notify: {
      success(message: string) {
        successes.push(message);
      },
      error(message: string) {
        errors.push(message);
      },
    },
  };
  return { runtime, invalidated, successes, errors };
}

test("useAdminMutation 构造器：成功后按映射 invalidate 并提示 successToast", async () => {
  const rt = makeRuntime();
  const calls: string[] = [];
  const mutationFn = async (value: string) => ({ saved: value.toUpperCase() });
  const built = createAdminMutationOptions(
    {
      mutationFn,
      invalidates: ((value: string) => [
        qk.accounts.all(),
        qk.accounts.detail(value),
      ]) as (variables: string, data: { saved: string }) => readonly (readonly unknown[])[],
      successToast: (value: string, data: { saved: string }) =>
        `已保存 ${value} → ${data.saved}`,
      onSuccess: (data, value) => {
        calls.push(`${value}:${data.saved}`);
      },
    },
    rt.runtime,
  );

  assert.equal(built.mutationFn, mutationFn);
  await built.onSuccess({ saved: "A1" }, "a1");

  assert.deepEqual(rt.invalidated, [qk.accounts.all(), qk.accounts.detail("a1")]);
  assert.deepEqual(rt.successes, ["已保存 a1 → A1"]);
  assert.deepEqual(calls, ["a1:A1"]);
  assert.deepEqual(rt.errors, []);
});

test("useAdminMutation 构造器：字符串/空 successToast 与 invalidate 失败不阻塞成功回调", async () => {
  const rt = makeRuntime({ failKeys: ["overview"] });
  let onSuccessCalled = false;
  const built = createAdminMutationOptions(
    {
      mutationFn: async () => 1,
      invalidates: () => [qk.overview(), qk.accounts.all()],
      successToast: "已归档账户",
      onSuccess: () => {
        onSuccessCalled = true;
      },
    },
    rt.runtime,
  );
  await built.onSuccess(1, undefined);
  assert.equal(onSuccessCalled, true);
  assert.deepEqual(rt.successes, ["已归档账户"]);
  assert.equal(rt.invalidated.length, 2);

  const silent = makeRuntime();
  const builtSilent = createAdminMutationOptions(
    {
      mutationFn: async () => 1,
      invalidates: () => [qk.overview()],
      successToast: "",
    },
    silent.runtime,
  );
  await builtSilent.onSuccess(1, undefined);
  assert.deepEqual(silent.successes, []);
});

test("useAdminMutation 构造器：409 命中 onConflict 时不弹错误 toast、不上报 onError", () => {
  const rt = makeRuntime();
  const conflicts: { vars: string; message: string }[] = [];
  const errorHooks: unknown[] = [];
  const built = createAdminMutationOptions(
    {
      mutationFn: async (value: string) => value,
      invalidates: () => [],
      onConflict: (_error, vars, message) => {
        conflicts.push({ vars, message });
      },
      onError: (error) => {
        errorHooks.push(error);
      },
    },
    rt.runtime,
  );
  const conflictError = Object.assign(new Error("名称已存在"), { status: 409 });
  built.onError(conflictError, "acc-1");
  assert.deepEqual(rt.errors, []);
  assert.deepEqual(conflicts, [{ vars: "acc-1", message: "名称已存在" }]);
  assert.deepEqual(errorHooks, []);
});

test("useAdminMutation 构造器：非 409 走 adminErrorMessage + 错误 toast；toastOnError:false 静默", () => {
  const rt = makeRuntime();
  const errorHooks: unknown[] = [];
  const built = createAdminMutationOptions(
    {
      mutationFn: async (value: string) => value,
      invalidates: () => [],
      onError: (error, vars) => {
        errorHooks.push([error, vars]);
      },
    },
    rt.runtime,
  );
  const forbidden = Object.assign(new Error("forbidden"), { status: 403 });
  built.onError(forbidden, "acc-1");
  assert.deepEqual(rt.errors, [
    "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  ]);
  assert.equal(errorHooks.length, 1);

  const rt409 = makeRuntime();
  const built409 = createAdminMutationOptions(
    {
      mutationFn: async (value: string) => value,
      invalidates: () => [],
    },
    rt409.runtime,
  );
  built409.onError(Object.assign(new Error("版本冲突"), { status: 409 }), "acc-1");
  assert.deepEqual(rt409.errors, ["版本冲突"]);

  const rtQuiet = makeRuntime();
  const builtQuiet = createAdminMutationOptions(
    {
      mutationFn: async (value: string) => value,
      invalidates: () => [],
      toastOnError: false,
    },
    rtQuiet.runtime,
  );
  builtQuiet.onError(forbidden, "acc-1");
  assert.deepEqual(rtQuiet.errors, []);
});

test("isAdminConflictError：只认 status === 409 的数字", () => {
  assert.equal(isAdminConflictError({ status: 409 }), true);
  assert.equal(isAdminConflictError(Object.assign(new Error("x"), { status: 409 })), true);
  assert.equal(isAdminConflictError({ status: 403 }), false);
  assert.equal(isAdminConflictError({ status: "409" }), false);
  assert.equal(isAdminConflictError(null), false);
  assert.equal(isAdminConflictError(undefined), false);
  assert.equal(isAdminConflictError("409"), false);
  assert.equal(isAdminConflictError(new Error("boom")), false);
});

// ---------------------------------------------------------------------------
// useLiveQuery（纯函数 + SSR 探针）
// ---------------------------------------------------------------------------

test("liveQueryOptions：默认 30s 轮询 + 窗口聚焦刷新；paused 时暂停轮询", () => {
  assert.equal(LAST_UPDATED_DEFAULT_INTERVAL_MS, 30_000);
  const queryFn = async () => ({ ok: true });
  const base = liveQueryOptions({
    queryKey: ["probe", "live"],
    queryFn,
    staleTime: 5_000,
  });
  assert.equal(base.refetchInterval, LAST_UPDATED_DEFAULT_INTERVAL_MS);
  assert.equal(base.refetchOnWindowFocus, true);
  assert.deepEqual(base.queryKey, ["probe", "live"]);
  assert.equal(base.queryFn, queryFn);
  assert.equal(base.staleTime, 5_000);
  assert.equal("intervalMs" in base, false);
  assert.equal("paused" in base, false);

  const custom = liveQueryOptions({
    queryKey: ["probe", "live"],
    queryFn,
    intervalMs: 5_000,
  });
  assert.equal(custom.refetchInterval, 5_000);
  assert.equal(custom.refetchOnWindowFocus, true);

  const paused = liveQueryOptions({
    queryKey: ["probe", "live"],
    queryFn,
    intervalMs: 5_000,
    paused: true,
  });
  assert.equal(paused.refetchInterval, false);
  assert.equal(paused.refetchOnWindowFocus, true);
});

test("liveQueryMeta：严格超过 2× 间隔才算过期，非法 dataUpdatedAt 回落 0", () => {
  const interval = 30_000;
  const t0 = 1_000_000;
  const atBoundary = liveQueryMeta(t0, interval, t0 + interval * 2);
  assert.equal(atBoundary.lastUpdatedAt, t0);
  assert.equal(atBoundary.isStale, false);

  const justPast = liveQueryMeta(t0, interval, t0 + interval * 2 + 1);
  assert.equal(justPast.isStale, true);

  const custom = liveQueryMeta(t0, 5_000, t0 + 10_001);
  assert.equal(custom.isStale, true);

  assert.deepEqual(liveQueryMeta(undefined, interval, t0), {
    lastUpdatedAt: 0,
    isStale: false,
  });
  assert.deepEqual(liveQueryMeta(0, interval, t0), {
    lastUpdatedAt: 0,
    isStale: false,
  });
  assert.deepEqual(liveQueryMeta(Number.NaN, interval, t0), {
    lastUpdatedAt: 0,
    isStale: false,
  });
  assert.equal(liveQueryMeta(t0, 0, t0 + 999_999).isStale, false);
  assert.equal(
    liveQueryMeta(t0, LAST_UPDATED_DEFAULT_INTERVAL_MS, t0 + 60_001).isStale,
    true,
  );
});

test("useLiveQuery SSR：返回查询结果并附加 lastUpdatedAt / isStale", () => {
  function LiveProbe() {
    const live = useLiveQuery(
      {
        queryKey: ["probe", "live"],
        queryFn: async () => ({ ok: true }),
        intervalMs: 10_000,
      },
      50_000,
    );
    return createElement(
      "span",
      { "data-testid": "live" },
      `${String(live.lastUpdatedAt)}|${String(live.isStale)}|${String(live.data?.ok)}`,
    );
  }
  const html = renderSsr(createElement(LiveProbe), {
    router: false,
    queries: [[["probe", "live"], query({ ok: true }, { dataUpdatedAt: 1_000 })]],
  });
  assert.match(html, />1000\|true\|true</);
});

test("useAdminMutation SSR：hook 正常返回 idle 状态（不触发 mutation）", () => {
  function MutationProbe() {
    const mutation = useAdminMutation({
      mutationFn: async (value: string) => value.toUpperCase(),
      invalidates: () => [],
    });
    return createElement("span", { "data-testid": "mutation" }, mutation.status);
  }
  const html = renderSsr(createElement(MutationProbe), { router: false });
  assert.match(html, />idle</);
});

// ---------------------------------------------------------------------------
// useUrlListState
// ---------------------------------------------------------------------------

const LIST_SCHEMA = { filterKeys: ["status", "owner"] } as const;

test("useUrlListState：解析默认值、非法 page 回落、关键词不裁剪", () => {
  assert.deepEqual(urlListStateFromSearch("", LIST_SCHEMA), {
    page: 1,
    keyword: "",
    filters: {},
  });
  assert.deepEqual(
    urlListStateFromSearch(
      "?page=3&q=alice&status=active&owner=u1&tab=live",
      LIST_SCHEMA,
    ),
    {
      page: 3,
      keyword: "alice",
      filters: { status: "active", owner: "u1" },
    },
  );
  for (const bad of ["?page=0", "?page=-2", "?page=abc", "?page=2.5", "?page="]) {
    assert.equal(urlListStateFromSearch(bad, LIST_SCHEMA).page, 1, `${bad} 应回落默认页`);
  }
  assert.equal(urlListStateFromSearch("?q=%20x%20", LIST_SCHEMA).keyword, " x ");
  assert.equal(
    urlListStateFromSearch("?status=active", {
      filterKeys: ["status"],
      defaultPage: 2,
    }).page,
    2,
  );
});

test("useUrlListState：带默认值的筛选/关键词——缺省取默认，显式空值表示用户清空", () => {
  const schema = {
    filterKeys: ["status", "owner"],
    defaultKeyword: "all",
    defaultFilters: { status: "open" },
  } as const;
  assert.deepEqual(urlListStateFromSearch("", schema), {
    page: 1,
    keyword: "all",
    filters: { status: "open" },
  });
  assert.deepEqual(urlListStateFromSearch("?status=&owner=", schema), {
    page: 1,
    keyword: "all",
    filters: { status: "" },
  });
  assert.equal(
    urlListStateHasActiveFilters(urlListStateFromSearch("", schema), schema),
    false,
  );
  assert.equal(
    urlListStateHasActiveFilters(urlListStateFromSearch("?status=", schema), schema),
    true,
  );
  assert.equal(
    urlListStateHasActiveFilters(urlListStateFromSearch("?q=other", schema), schema),
    true,
  );
  assert.equal(
    urlListStateHasActiveFilters(urlListStateFromSearch("?status=closed", schema), schema),
    true,
  );
  assert.equal(
    urlListStateHasActiveFilters(
      { keyword: "all", filters: { status: "open", owner: "" } },
      schema,
    ),
    false,
  );

  assert.equal(
    buildUrlListSearch(
      "",
      { page: 1, keyword: "all", filters: { status: "open" } },
      schema,
    ).toString(),
    "",
  );
  assert.equal(
    buildUrlListSearch(
      "",
      { page: 1, keyword: "all", filters: { status: "" } },
      schema,
    ).toString(),
    "status=",
  );
  assert.equal(
    buildUrlListSearch(
      "tab=live",
      { page: 1, keyword: "custom", filters: { status: "open" } },
      schema,
    ).toString(),
    "tab=live&q=custom",
  );
  assert.equal(
    buildUrlListSearch(
      "tab=live",
      { page: 1, keyword: "", filters: { status: "open" } },
      schema,
    ).toString(),
    "tab=live&q=",
  );
});

test("useUrlListState：序列化稳定——保留无关参数、默认值不写 URL、受控顺序 page→q→filter 字典序", () => {
  const base = "tab=live&foo=bar&page=9&q=old&status=active";
  const defaults = buildUrlListSearch(
    base,
    { page: 1, keyword: "", filters: { status: "active", owner: "bob" } },
    LIST_SCHEMA,
  );
  assert.equal(defaults.toString(), "tab=live&foo=bar&owner=bob&status=active");

  const nonDefault = buildUrlListSearch(
    base,
    { page: 2, keyword: "kw", filters: { status: "active", owner: "bob" } },
    LIST_SCHEMA,
  );
  assert.equal(
    nonDefault.toString(),
    "tab=live&foo=bar&page=2&q=kw&owner=bob&status=active",
  );

  const omitted = buildUrlListSearch(
    "tab=live&status=active&owner=u1",
    { page: 1, keyword: "", filters: {} },
    LIST_SCHEMA,
  );
  assert.equal(omitted.toString(), "tab=live");
});

test("useUrlListState：改筛选/关键词重置 page，改 page 不动筛选，重置保留无关参数", () => {
  const keywordSearch = urlListKeywordSearch(
    "?page=3&q=old&status=active&tab=live",
    "new",
    LIST_SCHEMA,
  );
  assert.equal(keywordSearch.get("page"), null);
  assert.equal(keywordSearch.get("q"), "new");
  assert.equal(keywordSearch.get("status"), "active");
  assert.equal(keywordSearch.get("tab"), "live");

  const filterSearch = urlListFilterSearch(
    "?page=3&q=old&owner=u1",
    "status",
    "active",
    LIST_SCHEMA,
  );
  assert.equal(filterSearch.get("page"), null);
  assert.equal(filterSearch.get("q"), "old");
  assert.equal(filterSearch.get("owner"), "u1");
  assert.equal(filterSearch.get("status"), "active");

  const cleared = urlListFilterSearch(
    "?page=3&status=active",
    "status",
    undefined,
    LIST_SCHEMA,
  );
  assert.equal(cleared.get("page"), null);
  assert.equal(cleared.get("status"), null);

  const pageSearch = urlListPageSearch("?status=active&page=2", 3, LIST_SCHEMA);
  assert.equal(pageSearch.get("page"), "3");
  assert.equal(pageSearch.get("status"), "active");
  assert.equal(urlListPageSearch("?status=active&page=2", 1, LIST_SCHEMA).get("page"), null);

  const reset = resetUrlListSearch(
    "tab=live&page=3&q=x&status=active&owner=u1",
    LIST_SCHEMA,
  );
  assert.equal(reset.toString(), "tab=live");

  const resetWithDefaults = resetUrlListSearch(
    "tab=live&page=3&q=custom&status=closed",
    {
      filterKeys: ["status"],
      defaultKeyword: "all",
      defaultFilters: { status: "open" },
    },
  );
  assert.equal(resetWithDefaults.toString(), "tab=live");

  const customDefaultPage = urlListKeywordSearch("?page=5&q=a", "b", {
    defaultPage: 2,
  });
  assert.equal(customDefaultPage.get("page"), null);
  assert.equal(customDefaultPage.get("q"), "b");
});

test("urlListStateHasActiveFilters：只看关键词/筛选，不受 page 影响", () => {
  assert.equal(
    urlListStateHasActiveFilters(
      { keyword: "", filters: {} },
      LIST_SCHEMA,
    ),
    false,
  );
  assert.equal(
    urlListStateHasActiveFilters(
      { keyword: "x", filters: {} },
      LIST_SCHEMA,
    ),
    true,
  );
  assert.equal(
    urlListStateHasActiveFilters(
      { keyword: "", filters: { status: "active" } },
      LIST_SCHEMA,
    ),
    true,
  );
  const withPage = urlListStateFromSearch("?page=4", LIST_SCHEMA);
  assert.equal(withPage.page, 4);
  assert.equal(urlListStateHasActiveFilters(withPage, LIST_SCHEMA), false);
});

test("useUrlListState SSR：从 URL 读取 page/keyword/filters/hasActiveFilters", () => {
  function UrlProbe() {
    const state = useUrlListState({ filterKeys: ["status", "owner"] });
    return createElement(
      "span",
      { "data-testid": "url-state" },
      `${state.page}|${state.keyword}|${state.filters.status ?? "-"}|${String(state.hasActiveFilters)}`,
    );
  }
  const active = renderSsr(createElement(UrlProbe), {
    initialEntries: [
      "/admin-v2/accounts?tab=live&page=2&q=foo&status=active&owner=u1",
    ],
  });
  assert.match(active, />2\|foo\|active\|true</);

  const empty = renderSsr(createElement(UrlProbe), {
    initialEntries: ["/admin-v2/accounts?tab=live"],
  });
  assert.match(empty, />1\|\|-|false</);
});

// 让 clearSsrModuleStubs 有显式使用点：该文件其余测试不依赖模块桩状态，
// 测试结束清理便于后面若追加用例时不受 sonner 桩影响（同进程内）。
test.after(() => {
  clearSsrModuleStubs();
});
