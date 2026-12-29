/**
 * I19 回归：高频视图状态只把「刷新/返回/分享后仍成立」的部分写进 URL。
 *
 * 修复前这些状态是组件内 useState：刷新回到默认 tab、浏览器返回丢筛选、链接发出去
 * 收件人看到的是另一份视图。这里钉住解析与写回两层，默认值一律不落 URL。
 */
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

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
  parseAccountsView,
  parseNotificationsView,
  parseRejectionsView,
  parseWatchlistView,
  nextViewParams,
  patchViewParams,
  readPageParam,
} = await import("./view-params.ts");
const { fixtureId } = await import("./test-identity.ts");

const params = (query: string) => new URLSearchParams(query);

test("自选页：默认视图不写 URL，四个 tab 与归属/过期开关可往返", () => {
  assert.deepEqual(parseWatchlistView(params("")), {
    tab: "watch",
    owner: "all",
    showExpired: false,
  });
  assert.deepEqual(parseWatchlistView(params("tab=live&owner=user&expired=1")), {
    tab: "live",
    owner: "user",
    showExpired: true,
  });
  const agent = fixtureId(7);
  assert.equal(parseWatchlistView(params(`owner=${agent}`)).owner, agent);
});

test("自选页：手改 URL 的非法 tab/归属回落到默认，而不是把 400 甩给用户", () => {
  assert.equal(parseWatchlistView(params("tab=nope")).tab, "watch");
  assert.equal(parseWatchlistView(params("owner=nope")).owner, "all");
});

test("账户页：tab 与含归档开关进 URL，默认仍是不带参数", () => {
  assert.deepEqual(parseAccountsView(params("")), {
    tab: "mine",
    includeArchived: false,
  });
  assert.deepEqual(parseAccountsView(params("tab=cross&archived=1")), {
    tab: "cross",
    includeArchived: true,
  });
  assert.equal(parseAccountsView(params("tab=bad")).tab, "mine");
});

test("通知页：未读/类型/页码进 URL，非白名单类型回到全部", () => {
  assert.deepEqual(parseNotificationsView(params("")), {
    page: 1,
    unreadOnly: false,
    kind: null,
  });
  assert.deepEqual(parseNotificationsView(params("unread=1&kind=risk_alert&page=3")), {
    page: 3,
    unreadOnly: true,
    kind: "risk_alert",
  });
  assert.equal(parseNotificationsView(params("kind=made-up")).kind, null);
});

test("拒单页：agent 与范围进 URL，非法 agent/范围回落", () => {
  const agent = fixtureId(4);
  assert.deepEqual(parseRejectionsView(params(`agent=${agent}&scope=broker`)), {
    agentId: agent,
    scope: "broker",
  });
  assert.deepEqual(parseRejectionsView(params("agent=oops&scope=nope")), {
    agentId: null,
    scope: "all",
  });
});

test("页码：0、负数、小数、乱写都当第一页", () => {
  assert.equal(readPageParam(params("page=2")), 2);
  for (const raw of ["0", "-1", "1.5", "x", ""]) {
    assert.equal(readPageParam(params(`page=${raw}`)), 1);
  }
});

test("写回：传 null / 空串删键，因此回到默认视图时 URL 是干净的", () => {
  const next = patchViewParams(params("tab=live&owner=user&keep=1"), {
    tab: null,
    owner: "",
    unread: "1",
  });
  assert.equal(next.get("tab"), null);
  assert.equal(next.get("owner"), null);
  assert.equal(next.get("unread"), "1");
  assert.equal(next.get("keep"), "1");
});

test("写回：地址已是目标视图时不导航，避免 Tabs 双触发多压一条历史", () => {
  const globals = globalThis as unknown as {
    window?: { location: { search: string } };
  };
  const hadWindow = "window" in globals;
  const previous = globals.window;
  globals.window = { location: { search: "?tab=ask" } };
  try {
    assert.equal(nextViewParams({ tab: "ask" }), null);
    assert.equal(nextViewParams({ tab: "live" })?.toString(), "tab=live");
  } finally {
    if (hadWindow) globals.window = previous;
    else delete globals.window;
  }
});
