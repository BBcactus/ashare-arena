/**
 * 「自主活动」时间线 + 禁用入口的渲染断言。
 *
 * 这条页面前端不算任何东西：分类口径、摘要文案、禁用开关的粒度都在后端
 * （`backend/app/agent/application/autonomy.py`），前端只负责把 `categories` /
 * `switches` / `gaps` 如实摆出来。所以这里钉的是三件事：
 *
 * 1. 每行显示「时间 + 类型 + 摘要 + 动作」，摘要直接取后端给的人话；
 * 2. 筛选器的计数是**全量**分类计数，不是本页条数（翻页不会让角标变）；
 * 3. 「关一个等于关三类」要能看出来，没有开关的分类要说清为什么关不掉。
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
import type { AdminAutonomyPage } from "./admin-api.ts";

// 查询层与写入层都换成同步假实现：`renderToStaticMarkup` 是同步的，
// 真实 useQuery 首帧只会渲染 Skeleton，什么都断不到。
const queryModule = "data:text/javascript," + encodeURIComponent(
  `export const useQuery = () => globalThis.__autonomyQuery;
   export const useMutation = () => globalThis.__autonomyMutation;
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);
const apiModule = "data:text/javascript," + encodeURIComponent(
  `export const getAdminAgentAutonomy = () => { throw new Error("渲染测试不该发请求"); };
   export const setAdminAgentAutonomySwitch = () => { throw new Error("渲染测试不该发请求"); };`,
);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@tanstack/react-query") return nextResolve(queryModule, context);
    if (specifier === "@/lib/admin-api") return nextResolve(apiModule, context);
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

const { AdminAgentAutonomyTab } = await import(
  "../pages/admin/AdminAgentAutonomyTab.tsx"
);

const AGENT_ID = "00000000-0000-0000-0000-00000000002a";

const DATA: AdminAutonomyPage = {
  agent_id: AGENT_ID,
  category: null,
  pagination: { page: 1, page_size: 20, total: 28, total_pages: 2 },
  counts: { memory: 9, plan: 12, rule: 2, review: 1, web: 3, task: 1, config: 0 },
  categories: [
    {
      value: "memory",
      label: "记忆",
      note: "关「自主写操作」后 agent 不能再写笔记 / 产出",
      switch_key: "strategy_write",
      count: 9,
    },
    {
      value: "plan",
      label: "计划",
      note: "关「自主写操作」后不能再写计划 / 交易台",
      switch_key: "strategy_write",
      count: 12,
    },
    {
      value: "rule",
      label: "规则",
      note: "关「自主写操作」后不能再新增 / 删除交易规则",
      switch_key: "strategy_write",
      count: 2,
    },
    {
      value: "review",
      label: "复盘",
      note: "复盘由节律事件唤醒，管理端没有改订阅的写入口",
      switch_key: null,
      count: 1,
    },
    {
      value: "web",
      label: "联网检索",
      note: "对应 agent.allow_web（默认开）",
      switch_key: "web_access",
      count: 3,
    },
    {
      value: "task",
      label: "协作",
      note: "关「自主写操作」后不能接 / 拒 / 完成派活",
      switch_key: "strategy_write",
      count: 1,
    },
    {
      value: "config",
      label: "配置申请",
      note: "换角色只是提案，批准权在 owner",
      switch_key: null,
      count: 0,
    },
  ],
  switches: [
    {
      key: "web_access",
      label: "联网检索",
      scope: "agent",
      description: "agent.allow_web（默认开）：关掉后 WebSearch / WebFetch 立即不可用",
      categories: ["web"],
      enabled: true,
    },
    {
      key: "strategy_write",
      label: "自主写操作",
      scope: "agent",
      description: "strategy.write：关掉后不能写记忆/计划/规则/协作",
      categories: ["memory", "plan", "rule", "task"],
      enabled: false,
    },
  ],
  gaps: ["skill 包由平台分发，agent 自己新建 skill 不落库"],
  items: [
    {
      id: "audit:41",
      source: "audit",
      at: "2026-12-05T15:12:00+08:00",
      category: "plan",
      action: "plan.update",
      action_label: "修改交易计划",
      summary: "修改交易计划（draft → active；thesis、watchlist）",
      result: "success",
      trace_id: "trace-41",
      detail: { fields: ["thesis"], to: "active" },
    },
    {
      id: "event:7",
      source: "event",
      at: "2026-12-05T15:45:00+08:00",
      category: "review",
      action: "schedule.trading_review",
      action_label: "交易复盘",
      summary: "交易复盘：当日有成交",
      result: "success",
      trace_id: "",
      detail: { reason: "当日有成交" },
    },
  ],
};

function render(overrides: Partial<AdminAutonomyPage> = {}) {
  const data = { ...DATA, ...overrides };
  Object.assign(globalThis, {
    __autonomyQuery: {
      data: overrides.items === undefined ? data : { ...data, items: overrides.items },
      isLoading: false,
      isError: false,
      refetch() {},
    },
    __autonomyMutation: { mutate() {}, isPending: false, isError: false },
  });
  return renderToStaticMarkup(
    createElement(AdminAgentAutonomyTab, { agentId: AGENT_ID })
  );
}

test("每行显示时间、类型、摘要与动作", () => {
  const html = render();
  assert.match(html, /修改交易计划（draft → active；thesis、watchlist）/);
  assert.match(html, /plan\.update/);
  assert.match(html, /交易复盘：当日有成交/);
  assert.match(html, /2026-12-05 15:12/);
});

test("筛选器角标用全量分类计数，不是本页条数", () => {
  const html = render();
  assert.match(html, /全部 28/);
  assert.match(html, /记忆 9/);
  assert.match(html, /计划 12/);
  assert.match(html, /规则 2/);
  assert.doesNotMatch(html, /记忆 1</);
});

test("禁用入口：联网开着、自主写操作关着", () => {
  const html = render();
  assert.match(html, /联网检索/);
  assert.match(html, /自主写操作/);
  assert.match(html, /已禁用/);
  assert.match(html, /1 项已禁用/);
});

test("一个开关管四类时要列出来，否则 owner 会以为能只关计划", () => {
  const html = render();
  assert.match(html, /管住\s*(<!-- -->)?\s*记忆/);
  assert.match(html, /计划/);
  assert.match(html, /规则/);
  assert.match(html, /协作/);
});

test("没有开关的分类说清为什么关不掉", () => {
  const html = render();
  assert.match(html, /没有可禁用项/);
  assert.match(html, /复盘（复盘由节律事件唤醒/);
  assert.match(html, /配置申请（换角色只是提案/);
});

test("覆盖不到的自主活动列出来，「没有」和「没记」要能分清", () => {
  const html = render();
  assert.match(html, /这条时间线覆盖不到/);
  assert.match(html, /skill/);
});

test("没有记录时不留空白", () => {
  const html = render({ items: [], pagination: { page: 1, page_size: 20, total: 0, total_pages: 0 } });
  assert.match(html, /还没有自主活动记录/);
});
