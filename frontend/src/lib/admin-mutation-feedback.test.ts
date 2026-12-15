/**
 * Admin 桌面工作台：风险/任务/管理员/用户四类 mutation 的成功后果只说一次，
 * 失败反馈带动作和对象；权限错误统一转成可操作文案。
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
     const hit = Object.entries(globalThis.__adminQueries || {})
       .find(([prefix]) => key.startsWith(prefix));
     if (hit) return hit[1];
     return {
       data: undefined, isLoading: false, isPending: false, isFetching: false,
       isError: false, error: null, refetch() {},
     };
   };
   export const useMutation = (options) => {
     globalThis.__adminMutations.push(options);
     return {
       isPending: false,
       isError: Boolean(globalThis.__adminMutationError),
       error: globalThis.__adminMutationError ?? null,
       variables: globalThis.__adminMutationVariables,
       mutate() {}, reset() {},
     };
   };
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);

const apiModule = "data:text/javascript," + encodeURIComponent(
  `const fail = () => { throw new Error("渲染测试不该发请求"); };
   export const fetchAdminMe = fail;
   export const adminMeQueryOptions = { queryKey: ["admin", "me"], queryFn: fail };
   export const listManagedAdmins = fail;
   export const createManagedAdmin = fail;
   export const updateManagedAdmin = fail;
   export const resetManagedAdminPassword = fail;
   export const forceLogoutManagedAdmin = fail;
   export const deleteManagedAdmin = fail;
   export const listPlatformUsers = fail;
   export const createPlatformUser = fail;
   export const updatePlatformUser = fail;
   export const resetPlatformUserPassword = fail;
   export const deletePlatformUser = fail;
   export const listAdminTasks = fail;
   export const listAdminTaskHistory = fail;
   export const runAdminTask = fail;
   export const pauseAdminTask = fail;
   export const resumeAdminTask = fail;
   export const getAdminRiskStatus = fail;
   export const setAdminKillSwitch = fail;
   export const clearAdminRiskBreaker = fail;
   export const runAdminRiskChecks = fail;
   export const listAdminConfig = fail;
   export const listAdminConfigHistory = fail;
   export const updateAdminConfig = fail;
   export const rollbackAdminConfig = fail;`,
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

const { AdminAdminsPage } = await import("../pages/admin/AdminAdminsPage.tsx");
const { AdminUsersPage } = await import("../pages/admin/AdminUsersPage.tsx");
const { AdminTasksPage } = await import("../pages/admin/AdminTasksPage.tsx");
const { AdminRiskPage } = await import("../pages/admin/AdminRiskPage.tsx");

function render(
  Component: () => JSX.Element,
  mutationError?: Error,
  mutationVariables?: unknown
) {
  Object.assign(globalThis, {
    __adminMutations: [],
    __adminToasts: [],
    __adminMutationError: mutationError ?? null,
    __adminMutationVariables: mutationVariables,
    __adminQueries: {},
  });
  const html = renderToStaticMarkup(
    createElement(MemoryRouter, null, createElement(Component))
  );
  return {
    html,
    mutations: (globalThis as any).__adminMutations as Array<Record<string, any>>,
    toasts: (globalThis as any).__adminToasts as string[],
  };
}

function httpError(message: string, status: number) {
  return Object.assign(new Error(message), { status });
}

const ADMIN = { id: "a1", username: "alice", display_name: "Alice", role: "operator", status: "active" };
const USER = { id: "u1", username: "u1", display_name: "U1", status: "active" };
const TASK = { name: "sync_marketdata" };

test("管理员 mutation 成功各自给一次性后果 toast", () => {
  const { mutations, toasts } = render(AdminAdminsPage);
  mutations[0].onSuccess({ admin: { username: "newadmin" } });
  mutations[1].onSuccess({}, ADMIN);
  mutations[3].onSuccess({ revoked_sessions: 2 }, ADMIN);
  mutations[4].onSuccess({}, { ...ADMIN, username: "bob" });
  assert.deepEqual(toasts, [
    "已创建管理员 newadmin",
    "已更新管理员 alice",
    "已强制下线管理员 alice：2 个会话已下线",
    "已删除管理员 bob",
  ]);
});

test("管理员 mutation 失败带动作与用户名，并把 403 转成可操作提示", () => {
  const { html } = render(
    AdminAdminsPage,
    httpError("无权限执行该操作", 403),
    ADMIN,
  );
  assert.match(html, /重置密码失败（alice）：当前管理员没有这个操作的权限/);
  assert.match(html, /强制下线失败（alice）：当前管理员没有这个操作的权限/);
  assert.match(html, /删除失败（alice）：当前管理员没有这个操作的权限/);
});

test("用户 mutation 成功后果说明账号能否继续登录", () => {
  const { mutations, toasts } = render(AdminUsersPage);
  mutations[0].onSuccess({ user: { username: "u2" } });
  mutations[2].onSuccess({}, USER);
  mutations[3].onSuccess({}, { ...USER, username: "u3" });
  assert.deepEqual(toasts, [
    "已创建用户 u2",
    "已停用用户 u1，该用户不能再登录",
    "已删除用户 u3",
  ]);
});

test("任务 mutation 成功说明本轮与计划的差别", () => {
  const { mutations, toasts } = render(AdminTasksPage);
  mutations[0].onSuccess({}, TASK);
  mutations[1].onSuccess({}, { action: "pause", task: TASK });
  mutations[1].onSuccess({}, { action: "resume", task: TASK });
  assert.deepEqual(toasts, [
    "已触发 sync_marketdata：已经开始跑一轮，原定计划不变",
    "已暂停 sync_marketdata：正在跑的一轮会跑完，之后不再触发",
    "已恢复 sync_marketdata：按原计划继续触发",
  ]);
});

test("风控 mutation 成功说明影响范围", () => {
  const { mutations, toasts } = render(AdminRiskPage);
  mutations[0].onSuccess({}, true);
  mutations[1].onSuccess({}, { id: 7, note: "手动解除" });
  mutations[2].onSuccess({ status: "ok", checks: [] });
  mutations[3].onSuccess(3);
  assert.deepEqual(toasts, [
    "已置位全局熔断：所有新委托会被拒绝，撤单照常",
    "已解除熔断 #7：该角色当日可以再买入",
    "自检完成：全部正常",
    "已保存 3 项默认限额，新建角色时按新值生效",
  ]);
});
