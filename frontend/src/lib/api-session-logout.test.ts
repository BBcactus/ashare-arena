/**
 * 登录态清理口径（PR #344 复评 P2）：**只有 401 + 会话失效码才登出**。
 *
 * 背景：停用/软删 agent 的请求以前在用户 JWT 通道报 401，`api.ts` 见到 401 就
 * `logout()`，把正在看的页面踢回登录页（`/strategy/playbooks` 从 200 变 401 那次）。
 * 现在后端把这类阻断改成 403 + `data.code`，前端再按 code 收口：
 *
 * - 403 一律不清（`agent.disabled` / `auth.forbidden` 不是登录过期）；
 * - 401 也看 `data.code`：只有 `auth.token_invalid` / `auth.missing_token`
 *   （这份 JWT 本身不可用）才清；`agent.disabled`、`auth.invalid_apikey`
 *   是 agent 通道的事，浏览器用户不该被踢出去。
 *
 * 跑法：`npm test`（node --test，无前端测试框架）。
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { registerHooks } from "node:module";
import { existsSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

// api.ts / auth-storage.ts 走 `@/lib/*` 别名：node --test 不认 tsconfig paths，自己解一次。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// auth-storage 在模块初始化时读 localStorage：给个内存实现，避免 `window is not defined`。
const stored = new Map<string, string>();
Object.defineProperty(globalThis, "window", {
  configurable: true,
  value: {
    localStorage: {
      getItem: (key: string) => stored.get(key) ?? null,
      setItem: (key: string, value: string) => void stored.set(key, value),
      removeItem: (key: string) => void stored.delete(key),
    },
  },
});

const { apiGet, apiGetBlob } = await import("./api.ts");
const { useAuthStore } = await import("@/lib/auth-storage");
const { ApiError } = await import("@/lib/api-error");

function stubFetch(status: number, body: unknown): { calls: RequestInit[] } {
  const calls: RequestInit[] = [];
  globalThis.fetch = (async (_input: unknown, init?: RequestInit) => {
    calls.push(init ?? {});
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  }) as typeof fetch;
  return { calls };
}

function envelope(httpStatus: number, domainCode: string) {
  return {
    code: httpStatus,
    message: "请求失败",
    data: { code: domainCode, message: "领域错误" },
  };
}

test("403 agent.disabled：保留登录态（停用不是登录过期）", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(403, envelope(403, "agent.disabled"));

  await assert.rejects(
    apiGet("/strategy/playbooks"),
    (err: unknown) =>
      err instanceof ApiError && err.status === 403 && err.code === "agent.disabled"
  );
  assert.equal(useAuthStore.getState().token, "jwt-token");
});

test("403 auth.forbidden：保留登录态", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(403, envelope(403, "auth.forbidden"));

  await assert.rejects(apiGet("/my/agents"), (err: unknown) => err instanceof ApiError && err.status === 403);
  assert.equal(useAuthStore.getState().token, "jwt-token");
});

test("401 agent.disabled：保留登录态（agent 通道错误不踢浏览器用户）", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(401, envelope(401, "agent.disabled"));

  await assert.rejects(apiGet("/agents/outputs"));
  assert.equal(useAuthStore.getState().token, "jwt-token");
});

test("401 auth.invalid_apikey：保留登录态（不是这份 JWT 的问题）", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(401, envelope(401, "auth.invalid_apikey"));

  await assert.rejects(apiGet("/agents/outputs"));
  assert.equal(useAuthStore.getState().token, "jwt-token");
});

test("401 auth.token_invalid：清登录态", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(401, envelope(401, "auth.token_invalid"));

  await assert.rejects(
    apiGet("/strategy/playbooks"),
    (err: unknown) => err instanceof ApiError && err.status === 401 && err.code === "auth.token_invalid"
  );
  assert.equal(useAuthStore.getState().token, null);
});

test("401 auth.missing_token：清登录态（本地以为有 token，后端说没有）", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(401, envelope(401, "auth.missing_token"));

  await assert.rejects(apiGet("/strategy/playbooks"));
  assert.equal(useAuthStore.getState().token, null);
});

test("带 token 的请求会附 Authorization 头", async () => {
  useAuthStore.getState().setToken("jwt-token");
  const { calls } = stubFetch(200, { code: 0, message: "ok", data: { ok: true } });

  assert.deepEqual(await apiGet<{ ok: boolean }>("/strategy/playbooks"), { ok: true });
  assert.equal(
    (calls[0]?.headers as Record<string, string> | undefined)?.Authorization,
    "Bearer jwt-token"
  );
});

test("apiGetBlob 同样按 code 决定是否登出：401 token_invalid 清，403 不清", async () => {
  useAuthStore.getState().setToken("jwt-token");
  stubFetch(403, envelope(403, "agent.disabled"));
  await assert.rejects(apiGetBlob("/chat/attachments/1"));
  assert.equal(useAuthStore.getState().token, "jwt-token");

  stubFetch(401, envelope(401, "auth.token_invalid"));
  await assert.rejects(apiGetBlob("/chat/attachments/1"));
  assert.equal(useAuthStore.getState().token, null);
});
