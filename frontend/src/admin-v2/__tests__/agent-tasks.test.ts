/**
 * T2.11 Agent 任务页（`/admin-v2/agent-tasks`，parity #20）测试。
 *
 * 覆盖验收点：
 * - 更名「Agent 任务」：h1 唯一、标题/口径文案写清「agent 之间的派活与回执」，不再出现旧名「任务板」；
 * - URL 状态：状态分段 `?status=`、搜索 `?q=`、分页 `?page=` 全由 `useUrlListState` 读写（默认值不进 URL，
 *   变更关键词/筛选重置 page=1；关键词进请求前 trim；非法 status 回落全部）；
 * - 纯函数：状态筛选解析、状态徽标 tone、派活名回落 `#id`、子任务层级注记、回执（拒绝理由/结果/`—`）、
 *   空态文案、刷新失败等价文案；
 * - SSR：五列内容（任务/派活/回执/状态/更新）、六态（骨架 / 首载错误 + request_id + 重试 /
 *   刷新失败保留旧行 + 非最新 + UpdatingNotice / 筛选空态带清除 / 无筛选空态）、移动端卡片降级、
 *   无行操作无详情（后端无详情接口）、a11y（输入/按钮可访问名称、错误 role=alert）；
 * - 路由：`agent-tasks` 已注册（implemented、权限 `agent:agent:read`、面包屑/侧栏可由 runtime 加载）。
 *
 * SSR 桩：只替换 Popover（FilterBar 引入，SSR 不需要真实浮层）；其余 UI 用真实实现。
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
import type { AdminAgentTaskBoard } from "@/lib/admin-api";
import type { AgentTaskItem } from "@/lib/user-queries";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

stubSsrModule(
  "@/components/ui/popover",
  `import React from ${reactUrl};
const h = React.createElement;
export function Popover({ children }) { return h(React.Fragment, null, children); }
export function PopoverTrigger({ children, asChild }) {
  return asChild && React.isValidElement(children) ? children : h("span", null, children);
}
export function PopoverContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

test.after(clearSsrModuleStubs);

const { qk } = await import("../api/query-keys.ts");
const urlState = await import("../api/use-url-list-state.ts");
const model = await import("../pages/agent-tasks/agent-tasks-model.ts");
const { AgentTasksPage } = await import("../pages/agent-tasks/AgentTasksPage.tsx");
const { findAdminRouteByName } = await import("../routes.tsx");
const { loadAdminPage } = await import("../page-registry.ts");

const NOW = 1_800_000_000_000;

const TASKS: AgentTaskItem[] = [
  {
    id: 101,
    from_agent_id: "agent-11",
    from_agent_name: "研究 Agent",
    to_agent_id: "agent-22",
    to_agent_name: "交易 Agent",
    title: "复盘昨日涨停",
    brief: "整理连板梯队与封单",
    status: "done",
    depth: 0,
    parent_task_id: null,
    deadline: null,
    decline_reason: null,
    result: "已提交复盘",
    created_at: "2026-12-21T02:00:00Z",
    updated_at: "2026-12-21T02:30:00Z",
  },
  {
    id: 102,
    from_agent_id: "agent-11",
    from_agent_name: null,
    to_agent_id: "agent-33",
    to_agent_name: "",
    title: "重仓买入",
    brief: "",
    status: "declined",
    depth: 2,
    parent_task_id: 101,
    deadline: null,
    decline_reason: "超出日亏损限额",
    result: null,
    created_at: "2026-12-21T02:10:00Z",
    updated_at: "2026-12-21T02:11:00Z",
  },
  {
    id: 103,
    from_agent_id: "agent-22",
    from_agent_name: "交易 Agent",
    to_agent_id: "agent-11",
    to_agent_name: "研究 Agent",
    title: "补一份龙虎榜说明",
    brief: "只看前五席位",
    status: "pending",
    depth: 0,
    parent_task_id: null,
    deadline: null,
    decline_reason: null,
    result: null,
    created_at: "2026-12-21T02:20:00Z",
    updated_at: null,
  },
];

function boardOf(
  items: AgentTaskItem[],
  total = items.length,
): { fact: AdminAgentTaskBoard; gap: null } {
  return {
    fact: { items, count: items.length, total, status: null },
    gap: null,
  };
}

function defaultKey(): unknown {
  return qk.agentTasks.list({ page: 1, pageSize: model.AGENT_TASK_PAGE_SIZE });
}

function renderPage(
  options: {
    entries?: string[];
    queryKey?: unknown;
    result?: unknown;
  } = {},
): string {
  return renderSsr(createElement(AgentTasksPage), {
    initialEntries: options.entries ?? ["/admin-v2/agent-tasks"],
    queries: [
      [
        options.queryKey ?? defaultKey(),
        options.result ?? query(boardOf(TASKS), { dataUpdatedAt: NOW }),
      ],
    ],
  });
}

function serverError(message = "boom", requestId = "req-608"): Error {
  return Object.assign(new Error(message), { status: 500, request_id: requestId });
}

function assertInputsAccessible(html: string): void {
  const inputs = html.match(/<(?:input|textarea)\b[^>]*>/g) ?? [];
  for (const tag of inputs) {
    if (/type="hidden"/.test(tag)) continue;
    if (/aria-label="[^"]+"/.test(tag)) continue;
    if (/\bid="[^"]+"/.test(tag)) continue;
    assert.fail(`输入控件缺少可访问名称（aria-label 或 label htmlFor）：${tag}`);
  }
}

function assertButtonsAccessible(html: string): void {
  const buttons = html.match(/<button\b[^>]*>[\s\S]*?<\/button>/g) ?? [];
  for (const button of buttons) {
    const open = button.slice(0, button.indexOf(">") + 1);
    if (/aria-label="[^"]+"/.test(open)) continue;
    const inner = button
      .replace(/^<button\b[^>]*>/, "")
      .replace(/<\/button>$/, "")
      .replace(/<[^>]*>/g, "")
      .replace(/&[^;]+;/g, "")
      .trim();
    if (inner.length > 0) continue;
    assert.fail(`按钮缺少文本或 aria-label：${button.slice(0, 180)}`);
  }
}

// ---------------------------------------------------------------------------
// 纯函数
// ---------------------------------------------------------------------------

test("parseAgentTaskStatusFilter：只认 5 个后端状态，其余（缺省/空/非法）回落 all", () => {
  for (const status of model.AGENT_TASK_STATUSES) {
    assert.equal(model.parseAgentTaskStatusFilter(status), status);
  }
  assert.equal(model.parseAgentTaskStatusFilter(undefined), "all");
  assert.equal(model.parseAgentTaskStatusFilter(null), "all");
  assert.equal(model.parseAgentTaskStatusFilter(""), "all");
  assert.equal(model.parseAgentTaskStatusFilter("  "), "all");
  assert.equal(model.parseAgentTaskStatusFilter("bogus"), "all");
  assert.equal(model.parseAgentTaskStatusFilter("pending,accepted"), "all");
});

test("状态分段选项：全部 + 5 个状态，文案取 AGENT_TASK_STATUS_LABEL", () => {
  assert.deepEqual(
    model.AGENT_TASK_STATUS_OPTIONS.map((option) => option.value),
    ["all", "pending", "accepted", "declined", "done", "failed"],
  );
  assert.deepEqual(
    model.AGENT_TASK_STATUS_OPTIONS.map((option) => option.label),
    ["全部", "待回应", "已接受", "已拒绝", "已完成", "失败"],
  );
});

test("状态徽标 tone：完成绿、待回应/已接受蓝、拒绝/失败红、未知灰", () => {
  assert.equal(model.agentTaskStatusTone("pending"), "info");
  assert.equal(model.agentTaskStatusTone("accepted"), "info");
  assert.equal(model.agentTaskStatusTone("declined"), "danger");
  assert.equal(model.agentTaskStatusTone("done"), "success");
  assert.equal(model.agentTaskStatusTone("failed"), "danger");
  assert.equal(model.agentTaskStatusTone("weird"), "neutral");
});

test("agentDisplayName：有名字用名字（trim），缺名回落 #id", () => {
  assert.equal(model.agentDisplayName(7, "研究 Agent"), "研究 Agent");
  assert.equal(model.agentDisplayName(7, "  研究 Agent  "), "研究 Agent");
  assert.equal(model.agentDisplayName(7, null), "#7");
  assert.equal(model.agentDisplayName(7, ""), "#7");
  assert.equal(model.agentDisplayName(7, "   "), "#7");
});

test("agentTaskSubtaskNote：根任务不显示，子任务显示层级", () => {
  assert.equal(model.agentTaskSubtaskNote(0), "");
  assert.equal(model.agentTaskSubtaskNote(1), " · 第 1 层子任务");
  assert.equal(model.agentTaskSubtaskNote(3), " · 第 3 层子任务");
});

test("agentTaskReceipt：拒绝看理由、其余看结果、都没有给 —（不冒充 0 也不编理由）", () => {
  assert.deepEqual(
    model.agentTaskReceipt({
      status: "declined",
      decline_reason: "超出日亏损限额",
      result: "不该展示的结果",
    }),
    { kind: "declined", text: "超出日亏损限额" },
  );
  // 拒绝但没写理由、却有结果时按结果展示。
  assert.deepEqual(
    model.agentTaskReceipt({ status: "declined", decline_reason: null, result: "部分完成" }),
    { kind: "result", text: "部分完成" },
  );
  assert.deepEqual(
    model.agentTaskReceipt({ status: "done", decline_reason: null, result: "已提交复盘" }),
    { kind: "result", text: "已提交复盘" },
  );
  assert.deepEqual(
    model.agentTaskReceipt({ status: "pending", decline_reason: null, result: null }),
    { kind: "none", text: "—" },
  );
  assert.deepEqual(
    model.agentTaskReceipt({ status: "done", decline_reason: null, result: "   " }),
    { kind: "none", text: "—" },
  );
});

test("agentTaskEmptyMessage：有筛选说没有符合条件，无筛选说还没有派活", () => {
  assert.equal(model.agentTaskEmptyMessage("all", ""), "还没有 agent 派活");
  assert.equal(model.agentTaskEmptyMessage("all", "   "), "还没有 agent 派活");
  assert.equal(model.agentTaskEmptyMessage("pending", ""), "没有符合条件的任务");
  assert.equal(model.agentTaskEmptyMessage("all", "涨停"), "没有符合条件的任务");
});

test("agentTaskRefreshFailureMessage：保留等价文案并带后端可操作信息", () => {
  assert.equal(
    model.agentTaskRefreshFailureMessage(serverError("boom", "req-1")),
    "刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    model.agentTaskRefreshFailureMessage(Object.assign(new Error("任务不存在"), { status: 400 })),
    "刷新失败，下面仍是上次的结果：任务不存在",
  );
});

// ---------------------------------------------------------------------------
// URL 状态读写（与页面同一套 schema：filterKeys=["status"]）
// ---------------------------------------------------------------------------

test("URL 状态：搜索/分段/分页互相保留，改关键词/筛选重置 page=1，默认值不进 URL", () => {
  const schema = { filterKeys: ["status"] } as const;
  const search = "?tab=keep&status=declined&q=旧词&page=3";

  const keyword = urlState.urlListKeywordSearch(search, "新词", schema);
  assert.equal(keyword.get("q"), "新词");
  assert.equal(keyword.get("status"), "declined");
  assert.equal(keyword.get("page"), null, "改关键词必须重置 page");
  assert.equal(keyword.get("tab"), "keep", "无关参数原样保留");

  const filter = urlState.urlListFilterSearch(search, "status", "pending", schema);
  assert.equal(filter.get("status"), "pending");
  assert.equal(filter.get("q"), "旧词");
  assert.equal(filter.get("page"), null, "改分段必须重置 page");

  const clearFilter = urlState.urlListFilterSearch(search, "status", undefined, schema);
  assert.equal(clearFilter.get("status"), null);
  assert.equal(clearFilter.get("page"), null);

  const page = urlState.urlListPageSearch(search, 4, schema);
  assert.equal(page.get("page"), "4");
  assert.equal(page.get("status"), "declined");
  assert.equal(page.get("q"), "旧词");

  const reset = urlState.resetUrlListSearch(search, schema);
  assert.equal(reset.get("status"), null);
  assert.equal(reset.get("q"), null);
  assert.equal(reset.get("page"), null);
  assert.equal(reset.get("tab"), "keep");
  assert.equal(reset.toString(), "tab=keep");

  // 默认值（第 1 页、空关键词）不写进 URL。
  assert.equal(urlState.urlListKeywordSearch("?page=3", "", schema).get("page"), null);
  assert.equal(
    urlState.urlListPageSearch("?status=pending", 1, schema).toString(),
    "status=pending",
  );
});

// ---------------------------------------------------------------------------
// 路由注册
// ---------------------------------------------------------------------------

test("路由：agent-tasks 已 implemented、更名 Agent 任务、权限 agent:agent:read、可加载页面", async () => {
  const route = findAdminRouteByName("agent-tasks");
  assert.ok(route, "agent-tasks 路由必须存在");
  assert.equal(route.implemented, true);
  assert.equal(route.label, "Agent 任务");
  assert.equal(route.path, "agent-tasks");
  assert.equal(route.group, "agents");
  assert.equal(route.permission, "agent:agent:read");
  assert.equal(route.hidden, undefined);
  const mod = await loadAdminPage("agent-tasks");
  assert.equal(mod.default, AgentTasksPage);
});

// ---------------------------------------------------------------------------
// SSR 渲染
// ---------------------------------------------------------------------------

test("Agent 任务页：标题更名「Agent 任务」，五列内容与状态徽标齐全，a11y 可访问", () => {
  const html = renderPage();

  // 标题：h1 唯一，旧名「任务板」不再出现。
  assert.equal((html.match(/<h1\b/g) ?? []).length, 1);
  assert.ok(html.includes(">Agent 任务</h1>"));
  assert.ok(!html.includes("任务板"));
  assert.ok(html.includes("agent 之间的派活与回执，按创建时间倒序。"));
  assert.ok(html.includes('data-slot="last-updated"'));
  assert.ok(html.includes('data-slot="filter-bar"'));
  assert.ok(html.includes('aria-label="搜索任务"'));
  assert.ok(html.includes('placeholder="搜索标题或简报"'));

  // 状态分段：全部默认选中。
  for (const label of ["全部", "待回应", "已接受", "已拒绝", "已完成", "失败"]) {
    assert.ok(html.includes(`>${label}</button>`), `分段缺少「${label}」`);
  }
  assert.ok(/aria-pressed="true"[^>]*>全部<\/button>/.test(html));

  // 五列与行内容。
  for (const header of ["任务", "派活", "回执", "状态", "更新"]) {
    assert.ok(html.includes(`>${header}</th>`), `表头缺少「${header}」`);
  }
  // 长文本列必须限宽（否则任务/回执长文会把五列撑成横向滚动，1024 下更新列滚出视口）。
  assert.ok(html.includes("max-w-[12rem] xl:max-w-[20rem]"));
  assert.ok(html.includes("max-w-[16rem]"));
  assert.ok(html.includes("复盘昨日涨停"));
  assert.ok(html.includes("整理连板梯队与封单"));
  assert.ok(html.includes("#101"));
  assert.ok(html.includes(" · 第 2 层子任务"));
  assert.ok(html.includes("研究 Agent"));
  assert.ok(html.includes("交易 Agent"));
  assert.ok(html.includes("#agent-33"), "归一化后空名回落 #id");
  assert.ok(html.includes("已提交复盘"));
  assert.ok(html.includes("超出日亏损限额"));
  assert.ok(/class="[^"]*text-destructive[^"]*"[^>]*>超出日亏损限额/.test(html));
  assert.ok(html.includes("待回应"));
  assert.ok(html.includes('data-tone="success"'));
  assert.ok(html.includes('data-tone="danger"'));
  assert.ok(html.includes('data-tone="info"'));
  // 更新时间按北京时间展示（2026-12-21T02:30:00Z → 2026-12-21 10:30）。
  assert.ok(html.includes("2026-12-21 10:30"));
  // 没有 updated_at 的给 —，不显示 1970/无效时间。
  assert.ok(html.includes(">—<"));
  assert.ok(html.includes('data-slot="page-header"'));

  // 只读：无行操作列、无详情入口（后端无详情接口）、行不可点。
  assert.ok(html.includes('data-slot="data-table-cards"'));
  assert.ok(!html.includes('aria-label="查看详情'));
  assert.ok(!html.includes('tabindex="0"'), "无详情页 → 行不可点击也不该键盘聚焦");
  assert.ok(!html.includes("操作</th>"), "只读页不应出现操作列");

  // 移动端卡片降级：桌面表 + 卡片两套布局都在，卡片里保留关键字段。
  assert.ok(html.includes('data-mobile-layout="cards"'));
  assert.ok(html.includes('data-slot="data-table-table"'));
  const cards = html.slice(html.indexOf('data-slot="data-table-cards"'));
  assert.ok(cards.includes("复盘昨日涨停"));
  assert.ok(cards.includes("研究 Agent"));
  assert.ok(cards.includes("超出日亏损限额"));

  assertInputsAccessible(html);
  assertButtonsAccessible(html);
});

test("Agent 任务页：?status/?q/?page 由 URL 驱动，进查询 key 与 UI（关键词 trim）", () => {
  const html = renderPage({
    entries: [
      `/admin-v2/agent-tasks?status=pending&q=${encodeURIComponent("  简报  ")}&page=2`,
    ],
    queryKey: qk.agentTasks.list({
      status: "pending",
      keyword: "简报",
      page: 2,
      pageSize: model.AGENT_TASK_PAGE_SIZE,
    }),
    result: query(boardOf(TASKS, 45), { dataUpdatedAt: NOW }),
  });

  // 状态分段选中 pending，其他未选中。
  assert.ok(/aria-pressed="true"[^>]*>待回应<\/button>/.test(html));
  assert.ok(!/aria-pressed="true"[^>]*>全部<\/button>/.test(html));
  // 搜索框回填 URL 关键词。
  assert.ok(html.includes('value="  简报  "'));
  // 分页：第 2/3 页、共 45 条。
  assert.ok(html.includes("第 2/3 页"));
  assert.ok(/共 <b[^>]*>45<\/b> 条/.test(html));
  // 标题计数用后端 total（不把当前页条数冒充总数）。
  assert.ok(/>45<\/span>/.test(html));
  // 有筛选时显示「重置」。
  assert.ok(html.includes(">重置</button>"));
});

test("Agent 任务页：非法/缺省 status 视为全部，默认查询 key 不含空字段", () => {
  const bogus = renderPage({
    entries: ["/admin-v2/agent-tasks?status=bogus"],
  });
  assert.ok(/aria-pressed="true"[^>]*>全部<\/button>/.test(bogus));
  assert.ok(bogus.includes("复盘昨日涨停"), "非法 status 不应清空列表或报错");
  // URL 里仍带着未知参数，给「重置」让用户清掉。
  assert.ok(bogus.includes(">重置</button>"));

  const all = renderPage({
    entries: ["/admin-v2/agent-tasks?status=all"],
  });
  assert.ok(/aria-pressed="true"[^>]*>全部<\/button>/.test(all));

  // 关键词只有空白：不发请求关键词（查询 key 与默认一致）。
  const blank = renderPage({
    entries: ["/admin-v2/agent-tasks?q=%20%20"],
  });
  assert.ok(/aria-pressed="true"[^>]*>全部<\/button>/.test(blank));
  assert.ok(blank.includes("复盘昨日涨停"));
  assert.equal(
    urlState
      .urlListStateFromSearch("?q=%20%20", { filterKeys: ["status"] })
      .keyword.trim(),
    "",
  );
});

test("Agent 任务页：无筛选空态说「还没有 agent 派活」，有筛选空态带「清除筛选」", () => {
  const noData = renderPage({
    result: query(boardOf([]), { dataUpdatedAt: NOW }),
  });
  assert.ok(noData.includes('data-state="empty"'));
  assert.ok(noData.includes("还没有 agent 派活"));
  assert.ok(!noData.includes(">清除筛选</button>"));

  const byStatus = renderPage({
    entries: ["/admin-v2/agent-tasks?status=pending"],
    queryKey: qk.agentTasks.list({
      status: "pending",
      page: 1,
      pageSize: model.AGENT_TASK_PAGE_SIZE,
    }),
    result: query(boardOf([]), { dataUpdatedAt: NOW }),
  });
  assert.ok(byStatus.includes("没有符合条件的任务"));
  assert.ok(byStatus.includes(">清除筛选</button>"));

  const byKeyword = renderPage({
    entries: [`/admin-v2/agent-tasks?q=${encodeURIComponent("不存在")}`],
    queryKey: qk.agentTasks.list({
      keyword: "不存在",
      page: 1,
      pageSize: model.AGENT_TASK_PAGE_SIZE,
    }),
    result: query(boardOf([]), { dataUpdatedAt: NOW }),
  });
  assert.ok(byKeyword.includes("没有符合条件的任务"));
  assert.ok(byKeyword.includes(">清除筛选</button>"));
});

test("Agent 任务页：首载骨架，首载错误 ErrorState + request_id + 重试（不裸渲染 error.message）", () => {
  const loading = renderPage({
    result: query(undefined, {
      data: undefined,
      status: "pending",
      isLoading: true,
      isPending: true,
      isSuccess: false,
      isFetching: true,
    }),
  });
  assert.ok(loading.includes('data-state="loading"'));
  assert.ok(loading.includes('data-slot="table-skeleton"'));
  assert.ok(!loading.includes('data-slot="error-state"'));

  const failed = renderPage({
    result: query(undefined, {
      data: undefined,
      status: "error",
      error: serverError("boom", "req-608"),
      isError: true,
      isSuccess: false,
      isLoading: false,
      isFetching: false,
    }),
  });
  assert.ok(failed.includes('data-slot="error-state"'));
  assert.ok(failed.includes('role="alert"'));
  assert.ok(failed.includes("服务暂时不可用，请稍后重试"));
  assert.ok(failed.includes("请求 ID：req-608"));
  assert.ok(failed.includes(">重试</button>"));
  assert.ok(!failed.includes("boom"), "原始 error.message 不得直接上屏");
  assert.ok(!failed.includes("复盘昨日涨停"));
});

test("Agent 任务页：刷新失败但已有旧数据时保留旧行 + 等价文案 + 非最新 + UpdatingNotice", () => {
  const html = renderPage({
    result: query(boardOf(TASKS), {
      dataUpdatedAt: NOW,
      error: serverError("boom", "req-stale"),
      isError: true,
      isFetching: true,
    }),
  });

  assert.ok(html.includes("复盘昨日涨停"), "旧数据必须保留");
  assert.ok(html.includes("重仓买入"));
  assert.ok(html.includes('data-state="ready"'));
  assert.ok(html.includes("刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试"));
  assert.ok(html.includes("请求 ID：req-stale"));
  assert.ok(html.includes(">非最新</span>"));
  assert.ok(html.includes('data-slot="updating-notice"'));
  assert.ok(html.includes("正在更新…"));
  assert.ok(!html.includes("boom"));
  assertButtonsAccessible(html);
});
