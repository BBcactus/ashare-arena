/**
 * 通知中心：旧结果 + 刷新失败要同时出现，空数据 + 失败不能伪装成「没有通知」；
 * 行可以用键盘打开，发送成功只给一个明确后果（toast），失败留在弹窗里。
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
import { MemoryRouter } from "react-router-dom";

const queryModule = "data:text/javascript," + encodeURIComponent(
  `export const useQuery = (options) => {
     const key = options.queryKey.join(":");
     const hit = Object.entries(globalThis.__notificationQueries)
       .find(([prefix]) => key.startsWith(prefix));
     if (!hit) throw new Error("未注入查询：" + key);
     return hit[1];
   };
   export const useMutation = (options) => {
     globalThis.__notificationMutations.push(options);
     return { isPending: false, isError: false, error: null, mutate() {}, reset() {} };
   };
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);

const apiModule = "data:text/javascript," + encodeURIComponent(
  `const fail = () => { throw new Error("渲染测试不该发请求"); };
   export const fetchAdminMe = fail;
   export const adminMeQueryOptions = { queryKey: ["admin", "me"], queryFn: fail };
   export const listAdminNotifications = fail;
   export const fetchAdminNotificationStats = fail;
   export const fetchAdminNotificationChannels = fail;
   export const sendAdminTestNotification = fail;`,
);

const sonnerModule = "data:text/javascript," + encodeURIComponent(
  `export const toast = {
     success: (message) => globalThis.__notificationToasts.push(message),
     error: (message) => globalThis.__notificationToasts.push("error:" + message),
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

const { AdminNotificationsPage } = await import(
  "../pages/admin/AdminNotificationsPage.tsx"
);

const ROW = {
  id: 42,
  recipient_user_id: "11111111-1111-1111-1111-111111111111",
  recipient_username: "alice",
  kind: "test",
  kind_label: "测试",
  severity: 2,
  severity_label: "提示",
  channel: "inbox",
  title: "测试通知",
  body: "hello",
  payload: {},
  event_id: null,
  read_at: null,
  created_at: "2026-12-15T10:00:00+08:00",
};

function query<T>(data: T, overrides: Record<string, unknown> = {}) {
  return {
    data,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch() {},
    ...overrides,
  };
}

function render(list: ReturnType<typeof query>, stats?: ReturnType<typeof query>) {
  const queries = {
    "admin:me": query({ permissions: ["*"] }),
    "admin:notifications:stats": stats ?? query({
      total: 1,
      unread: 1,
      by_kind: { test: 1 },
      by_severity: { "2": 1 },
      by_channel: { inbox: 1 },
      kind_labels: { test: "测试" },
    }),
    "admin:notifications:channels": query({ channels: [] }),
    "admin:notifications:[object Object]": list,
  };
  Object.assign(globalThis, {
    __notificationQueries: queries,
    __notificationMutations: [],
    __notificationToasts: [],
  });
  return renderToStaticMarkup(
    createElement(MemoryRouter, null, createElement(AdminNotificationsPage))
  );
}

test("刷新失败但有旧结果：保留旧行并说明「仍是上次的结果」", () => {
  const html = render(
    query({ items: [ROW], total: 1, page: 1, page_size: 50, total_pages: 1 }, {
      isError: true,
      error: new Error("请求失败：HTTP 502"),
    })
  );
  assert.match(html, /刷新失败，下面仍是上次的结果/);
  assert.match(html, /测试通知/);
  assert.doesNotMatch(html, /暂无通知/);
});

test("空数据 + 失败：给可重试错误，不冒充「没有通知」", () => {
  const html = render(
    query(undefined, {
      data: undefined,
      isError: true,
      error: new Error("请求失败：HTTP 500"),
    })
  );
  assert.match(html, /服务暂时不可用/);
  assert.match(html, /重试/);
  assert.doesNotMatch(html, /暂无通知/);
});

test("旧结果加载中只显示弱提示，不闪空态", () => {
  const html = render(query(
    { items: [ROW], total: 1, page: 1, page_size: 50, total_pages: 1 },
    { isFetching: true }
  ));
  assert.match(html, /正在更新/);
  assert.match(html, /测试通知/);
});

test("行可键盘聚焦，并用 aria-expanded 报出详情面板开合", () => {
  const html = render(query({
    items: [ROW],
    total: 1,
    page: 1,
    page_size: 50,
    total_pages: 1,
  }));
  assert.match(html, /tabindex="0"/);
  assert.match(html, /aria-haspopup="dialog"/);
  assert.match(html, /aria-expanded="false"/);
});

test("发送成功给一条带对象与结果的 toast，不只是关窗", () => {
  render(query({ items: [], total: 0, page: 1, page_size: 50, total_pages: 0 }));
  const options = (globalThis as any).__notificationMutations[0];
  assert.ok(options, "应已注册发送 mutation");
  options.onSuccess({ id: 9, recipient_user_id: "self" });
  assert.deepEqual((globalThis as any).__notificationToasts, [
    "已发送测试通知 #9 给 self",
  ]);
});
