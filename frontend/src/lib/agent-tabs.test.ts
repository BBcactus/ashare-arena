/**
 * 旧 tab 链接的落点断言（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/agent-tabs.test.ts`
 * 详情页靠这些映射把书签 replace 到新结构；坏了不会 404，而是静默回概览，
 * 所以用断言钉住，不靠手点。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  AGENT_TABS,
  MEMORY_VIEWS,
  legacyAgentSearchParams,
  legacyAgentTabRedirect,
  resolveAgentTab,
  resolveDynamicFilter,
  resolveDynamicView,
  resolveMemoryView,
} from "./agent-tabs.ts";

test("内容 tab 包含订阅并位于动态之后", () => {
  assert.deepEqual(
    AGENT_TABS.map((tab) => tab.value),
    ["overview", "dynamic", "position", "subscription", "tools", "channels", "memory", "tasks", "outputs"]
  );
});

test("渠道 tab 直达，和工具同层", () => {
  assert.equal(resolveAgentTab("channels"), "channels");
  assert.equal(legacyAgentTabRedirect("channels"), null);
});

test("新 tab 原样返回，缺省/未知回概览", () => {
  assert.equal(resolveAgentTab("dynamic"), "dynamic");
  assert.equal(resolveAgentTab("position"), "position");
  assert.equal(resolveAgentTab("subscription"), "subscription");
  assert.equal(resolveAgentTab("tools"), "tools");
  assert.equal(resolveAgentTab("memory"), "memory");
  assert.equal(resolveAgentTab("tasks"), "tasks");
  assert.equal(resolveAgentTab("outputs"), "outputs");
  assert.equal(resolveAgentTab(null), "overview");
  assert.equal(resolveAgentTab("nope"), "overview");
});

test("事件 / 行动 合流到 dynamic", () => {
  assert.equal(resolveAgentTab("events"), "dynamic");
  assert.equal(resolveAgentTab("actions"), "dynamic");
  assert.deepEqual(legacyAgentTabRedirect("events"), { tab: "dynamic" });
  assert.deepEqual(legacyAgentTabRedirect("actions"), { tab: "dynamic" });
});

test("日记带 filter=notes 混进 dynamic", () => {
  assert.deepEqual(legacyAgentTabRedirect("notes"), {
    tab: "dynamic",
    filter: "all",
  });
});

test("旧日历落到 dynamic 的月历视图", () => {
  assert.deepEqual(legacyAgentTabRedirect("calendar"), {
    tab: "dynamic",
    view: "calendar",
  });
  assert.equal(resolveDynamicView("calendar"), "calendar");
  assert.equal(resolveDynamicView(null), "list");
  assert.equal(resolveDynamicView("nope"), "list");
});

test("订阅直达新 tab，管理仍落到概览设置", () => {
  assert.equal(legacyAgentTabRedirect("subscription"), null);
  assert.deepEqual(legacyAgentTabRedirect("manage"), {
    tab: "overview",
    openSettings: true,
  });
});

test("旧链接改写后的 URL：替换不追加、顺手清掉作废参数", () => {
  const events = legacyAgentSearchParams(
    new URLSearchParams("tab=events&view=calendar&filter=notes&keep=1"),
    { tab: "dynamic" }
  );
  assert.equal(events.toString(), "tab=dynamic&keep=1");

  const notes = legacyAgentSearchParams(new URLSearchParams("tab=notes"), {
    tab: "dynamic",
    filter: "all",
  });
  assert.equal(notes.toString(), "tab=dynamic&filter=all");

  const calendar = legacyAgentSearchParams(
    new URLSearchParams("tab=calendar"),
    { tab: "dynamic", view: "calendar" }
  );
  assert.equal(calendar.toString(), "tab=dynamic&view=calendar");

  const manage = legacyAgentSearchParams(
    new URLSearchParams("tab=manage&view=calendar&filter=error"),
    { tab: "overview", openSettings: true }
  );
  assert.equal(manage.toString(), "");
});

test("filter 只认白名单", () => {
  assert.equal(resolveDynamicFilter("notes"), "all");
  assert.equal(resolveDynamicFilter("scheduled"), "all");
  assert.equal(resolveDynamicFilter(null), "all");
  assert.equal(resolveDynamicFilter("nope"), "all");
});


test("event type filters and old bookmarks resolve safely", () => {
  for (const value of ["market.*", "human.directive", "schedule.*", "agent.*", "risk.*", "contest.*", "system.*", "trading.*"]) {
    assert.equal(resolveDynamicFilter(value), value);
  }
  for (const value of ["notes", "actions", "scheduled", "error"]) {
    assert.equal(resolveAgentTab("dynamic"), "dynamic");
    assert.equal(resolveDynamicFilter(value), "all");
  }
});

test("工具链接保留 tab，切换时清除动态视图参数", () => {
  assert.equal(legacyAgentTabRedirect("tools"), null);
  assert.equal(legacyAgentSearchParams(
    new URLSearchParams("tab=events&view=calendar&filter=notes&keep=1"),
    { tab: "tools" },
  ).toString(), "tab=tools&keep=1");
});

test("记忆内层同时保留纪律与习惯和会话回忆两个入口", () => {
  assert.deepEqual(
    [...MEMORY_VIEWS],
    ["files", "graph", "discipline", "recall"]
  );
  for (const view of MEMORY_VIEWS) {
    assert.equal(resolveMemoryView(view), view);
  }
  assert.equal(resolveMemoryView(null), "files");
  assert.equal(resolveMemoryView(undefined), "files");
  assert.equal(resolveMemoryView("bogus"), "files");
});
