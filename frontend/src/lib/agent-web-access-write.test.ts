/**
 * 联网开关的写入口径：PUT `/my/agents/{id}/web-access`，body `{allow_web}`。
 *
 * 钉住两件事：
 * 1. 打到 **agent 级**路由，不是配置中心的全局 key——手滑改成 `/admin/config/...`
 *    会让「只改这个 agent」变成「改所有 agent」；
 * 2. body 是真的布尔（后端 `SetMyAgentWebAccessBody.allow_web: bool`，字符串会被 422）。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

// `user-auth.ts` 走 `@/lib/*` 别名：node --test 不认 tsconfig paths，自己解一次。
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

const { setAgentWebAccess } = await import("./user-auth.ts");

const AGENT = "00000000-0000-0000-0000-000000000001";

test("PUT 打到 /my/agents/{id}/web-access，body 是真布尔", async () => {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), init });
    return new Response(
      JSON.stringify({
        code: 0,
        message: "ok",
        data: { agent_id: AGENT, allow_web: false },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  }) as typeof fetch;
  try {
    await setAgentWebAccess(AGENT, false);
  } finally {
    globalThis.fetch = original;
  }

  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, `/api/v1/my/agents/${AGENT}/web-access`);
  assert.equal(calls[0].init?.method, "PUT");
  assert.deepEqual(JSON.parse(String(calls[0].init?.body)), {
    allow_web: false,
  });
});
