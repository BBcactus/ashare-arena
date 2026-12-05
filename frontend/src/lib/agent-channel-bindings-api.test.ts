/**
 * owner 端渠道绑定的写入口径：`/me/agents/{id}/channels/*`（S4）。
 *
 * 钉住三件事：
 * 1. 前缀是 **`me`** 不是其余 owner 接口的 `my`——后端 `channel_agent_routes.py`
 *    的 `owner_router` 只挂 `/api/v1/me/agents/...`，改成 `my` 会 404（typecheck 抓不到）；
 * 2. PATCH 只发改动的字段（`reply_mode` / `notify` / `enabled` 三选一也能工作）；
 * 3. DELETE 是软解绑：没有 body，后端把 `enabled` 置 false。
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

const {
  fetchMyAgentChannels,
  updateMyAgentChannelBinding,
  deleteMyAgentChannelBinding,
} = await import("./user-auth.ts");

const AGENT = "00000000-0000-0000-0000-000000000001";
const BINDING = 7;

function mockFetch(payload: unknown = {}) {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), init });
    return new Response(
      JSON.stringify({ code: 0, message: "ok", data: payload }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  }) as typeof fetch;
  return {
    calls,
    restore: () => {
      globalThis.fetch = original;
    },
  };
}

test("GET 打到 /me/agents/{id}/channels", async () => {
  const mock = mockFetch({ agent_id: AGENT, bindings: [] });
  try {
    await fetchMyAgentChannels(AGENT);
  } finally {
    mock.restore();
  }
  assert.equal(mock.calls.length, 1);
  assert.equal(mock.calls[0].url, `/api/v1/me/agents/${AGENT}/channels`);
  assert.equal(mock.calls[0].init?.method, "GET");
});

test("PATCH /me/agents/{id}/channels/bindings/{binding_id} 只发改动字段", async () => {
  const mock = mockFetch({ binding: { id: BINDING } });
  try {
    await updateMyAgentChannelBinding(AGENT, BINDING, {
      reply_mode: "mention_only",
      notify: false,
    });
  } finally {
    mock.restore();
  }
  assert.equal(mock.calls.length, 1);
  assert.equal(
    mock.calls[0].url,
    `/api/v1/me/agents/${AGENT}/channels/bindings/${BINDING}`
  );
  assert.equal(mock.calls[0].init?.method, "PATCH");
  assert.deepEqual(JSON.parse(String(mock.calls[0].init?.body)), {
    reply_mode: "mention_only",
    notify: false,
  });
});

test("DELETE 走软解绑路由，不带 body", async () => {
  const mock = mockFetch({ binding: { id: BINDING, enabled: false } });
  try {
    await deleteMyAgentChannelBinding(AGENT, BINDING);
  } finally {
    mock.restore();
  }
  assert.equal(mock.calls.length, 1);
  assert.equal(
    mock.calls[0].url,
    `/api/v1/me/agents/${AGENT}/channels/bindings/${BINDING}`
  );
  assert.equal(mock.calls[0].init?.method, "DELETE");
  assert.equal(mock.calls[0].init?.body, undefined);
});
