/**
 * T0.6 SSR 渲染测试脚手架自测：证明 helper 本身能跑（不是只被未来页面测试间接覆盖）。
 *
 * 覆盖：`@/` + 相对扩展名解析、`.tsx` 转译、假 query 按 queryKey 读预置结果、
 * 稳定 key 序列化、默认清空 / `keepQueries`、`MemoryRouter` 与 `router: false`、
 * `stubSsrModule()` 模块桩。被测组件必须动态 import（静态 import 在钩子注册前解析）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  clearSsrQueries,
  query,
  queryKeyId,
  renderSsr,
  setSsrQuery,
  stubSsrModule,
} from "./index.ts";

const { QueryProbe } = await import("./fixtures/query-probe.tsx");

test("renderSsr：MemoryRouter 路径 + `@/` 解析 + 预置查询结果进渲染输出", () => {
  const html = renderSsr(createElement(QueryProbe, { queryKey: ["admin", "me"] }), {
    initialEntries: ["/admin-v2/contests?tab=live"],
    queries: [[["admin", "me"], query({ username: "alpha" })]],
  });
  assert.match(html, /data-testid="query-probe"/);
  assert.match(html, /\/admin-v2\/contests\|\/admin-v2\|\[object Object\]/);
});

test("renderSsr：默认 initialEntries 为 /admin-v2；queryKey 对象键序不影响命中", () => {
  const html = renderSsr(
    createElement(QueryProbe, { queryKey: ["admin", { id: 7, scope: "all" }] }),
    { queries: [[["admin", { scope: "all", id: 7 }], query("ok")]] },
  );
  assert.match(html, /\/admin-v2\|\/admin-v2\|ok/);
});

test("假 query：未预置的 queryKey 直接抛错，不静默返回 undefined", () => {
  assert.throws(
    () => renderSsr(createElement(QueryProbe, { queryKey: ["not", "configured"] })),
    /SSR 渲染测试未配置查询 \["not","configured"\]/,
  );
});

test("renderSsr 默认清空上次预置；keepQueries 时才保留 setSsrQuery 的结果", () => {
  setSsrQuery(["persisted"], query("kept"));
  assert.throws(
    () => renderSsr(createElement(QueryProbe, { queryKey: ["persisted"] })),
    /未配置查询/,
  );

  setSsrQuery(["persisted"], query("kept"));
  const stale = renderSsr(createElement(QueryProbe, { queryKey: ["persisted"] }), {
    keepQueries: true,
  });
  assert.match(stale, /\/admin-v2\|\/admin-v2\|kept/);

  const replaced = renderSsr(createElement(QueryProbe, { queryKey: ["persisted"] }), {
    keepQueries: true,
    queries: [[["persisted"], query("fresh")]],
  });
  assert.match(replaced, /\/admin-v2\|\/admin-v2\|fresh/);
  clearSsrQueries();
});

test("renderSsr：router: false 不包 MemoryRouter，普通节点直接输出", () => {
  const html = renderSsr(createElement("span", null, "plain"), { router: false });
  assert.equal(html, "<span>plain</span>");
});

test("query() 默认成功态；覆盖项（error/isError/status）原样透传", async () => {
  const ok = query({ count: 3 });
  assert.deepEqual(ok.data, { count: 3 });
  assert.equal(ok.error, null);
  assert.equal(ok.status, "success");
  assert.equal(ok.isSuccess, true);
  assert.equal(ok.isError, false);
  assert.equal(ok.isLoading, false);
  assert.equal(ok.isPending, false);
  assert.equal(ok.isFetching, false);
  assert.equal(ok.isPlaceholderData, false);
  assert.equal(await ok.refetch(), undefined);

  const failure = new Error("boom");
  const failed = query<string | undefined>(undefined, {
    status: "error",
    isSuccess: false,
    isError: true,
    error: failure,
  });
  assert.equal(failed.data, undefined);
  assert.equal(failed.status, "error");
  assert.equal(failed.isError, true);
  assert.equal(failed.error, failure);
});

test("queryKeyId 稳定序列化：对象键排序、数组保序、undefined 等价 null", () => {
  assert.equal(
    queryKeyId(["admin", { id: 1, scope: "a", nested: { b: 2, a: 1 } }]),
    queryKeyId(["admin", { nested: { a: 1, b: 2 }, scope: "a", id: 1 }]),
  );
  assert.notEqual(queryKeyId(["a", "b"]), queryKeyId(["b", "a"]));
  assert.equal(queryKeyId(["a", undefined]), queryKeyId(["a", null]));
  assert.equal(queryKeyId(["a"]), '["a"]');
});

test("stubSsrModule 替换 `@/lib/admin-api`，clearSsrModuleStubs 清空注册", async () => {
  stubSsrModule(
    "@/lib/admin-api",
    'export const adminMeQueryOptions = { queryKey: ["stub", "admin"] };',
  );
  try {
    const { ModuleProbe } = await import("./fixtures/module-probe.tsx");
    const html = renderSsr(createElement(ModuleProbe));
    assert.match(html, /data-testid="module-probe">stub:admin</);
  } finally {
    clearSsrModuleStubs();
  }
});
