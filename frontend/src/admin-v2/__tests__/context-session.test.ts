/**
 * 管理后台 T3.5：上下文会话页 + 记忆主题包装页（plan §1 T3.5 / §3 parity #9、#10）。
 *
 * 覆盖验收：
 * - `/admin-v2/agents/:agentId/context/:sessionKey`：权限点 `agent:prompt:read`，
 *   首载骨架 / 无权限 `ForbiddenInline` / 403 API 错误 / 404 保留「没有这个会话」+
 *   请求 ID + 重试 / 成功但无详情空态 / 正常渲染（会话头、轮次表、`?turn=` 轮次详情、
 *   刷新保留旧数据 + 更新提示）；返回链指向 v2 Agent 详情。
 * - 非法 agentId 不发请求，给「Agent 编号无效。」。
 * - 会话内 prompt diff 面板（从旧 AdminPromptTab 迁入的本页纯展示块）。
 * - `/admin-v2/agents/:agentId/memory/topic/:slug`：以 v2 壳包装共用
 *   `AgentMemoryTopicPage`（不改共用文件）：合法 agent 渲染返回 v2 Agent 详情 +
 *   共用页内容（且只有一个 h1）；主题不存在走共用页空态；非法 agentId 不进共用页。
 *
 * 静态 import helper 触发解析钩子；被测页面用动态 import。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { Route, Routes } from "react-router";

import {
  query,
  renderSsr,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import type {
  AdminContextPrompt,
  AdminContextRunContext,
  AdminContextSessionDetail,
  AdminContextTurn,
  AdminPromptDiff,
} from "@/lib/admin-api";
import type { AgentMemoryGraph, MemoryGraphFile } from "@/lib/memory-graph";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

interface T35Sink {
  queries: Array<Record<string, any>>;
}

function resetT35(): T35Sink {
  const sink: T35Sink = { queries: [] };
  (globalThis as any).__t35Test = sink;
  return sink;
}

stubSsrModule(
  "@tanstack/react-query",
  `
const sink = () => (globalThis.__t35Test ||= { queries: [] });
const canonicalize = (value) => {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = canonicalize(value[key]);
    return out;
  }
  return value === undefined ? null : value;
};
const keyId = (queryKey) => JSON.stringify(canonicalize(queryKey));
const lookup = (queryKey) => {
  const state = globalThis.__adminV2Ssr;
  const queries = state ? state.queries : {};
  const id = keyId(queryKey);
  if (!Object.prototype.hasOwnProperty.call(queries, id)) {
    throw new Error('SSR 渲染测试未配置查询 ' + id);
  }
  return queries[id];
};
export const useQuery = (options) => {
  sink().queries.push(options);
  if (options.enabled === false) {
    return {
      data: undefined,
      error: null,
      status: 'pending',
      isLoading: false,
      isPending: true,
      isFetching: false,
      isError: false,
      isSuccess: false,
      refetch() { return Promise.resolve(); },
    };
  }
  return lookup(options.queryKey);
};
export const useSuspenseQuery = useQuery;
export const useInfiniteQuery = useQuery;
export const useIsFetching = () => 0;
export const useIsMutating = () => 0;
export const useQueryClient = () => ({
  invalidateQueries() { return Promise.resolve(); },
});
export class QueryClient { constructor() { Object.assign(this, { invalidateQueries() { return Promise.resolve(); } }); } }
export const QueryClientProvider = ({ children }) => children;
export const keepPreviousData = (previousData) => previousData;
export const queryOptions = (options) => options;
`,
);

stubSsrModule(
  "@/lib/admin-api",
  `
const log = (name, args) => Promise.resolve({ __called: name, args });
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: async () => null,
  retry: false,
  staleTime: 30000,
};
export const getAdminContextSession = (...args) => log("getAdminContextSession", args);
export const getAdminContextSection = (...args) => log("getAdminContextSection", args);
export const getAdminPrompt = (...args) => log("getAdminPrompt", args);
export const getAdminRunContext = (...args) => log("getAdminRunContext", args);
export const listAdminRunEvents = (...args) => log("listAdminRunEvents", args);
export const getAdminPromptDiff = (...args) => log("getAdminPromptDiff", args);
export const getAdminAgentMemoryGraph = (...args) => log("getAdminAgentMemoryGraph", args);
export const getAdminAgentMemoryFile = (...args) => log("getAdminAgentMemoryFile", args);
`,
);

stubSsrModule(
  "@/components/ui/sheet",
  `import React from ${reactUrl};
const h = React.createElement;
export function Sheet({ open, children }) { return open ? h(React.Fragment, null, children) : null; }
export function SheetContent({ children, ...rest }) { return h("div", rest, children); }
export function SheetHeader({ children, ...rest }) { return h("div", rest, children); }
export function SheetTitle({ children, ...rest }) { return h("h2", rest, children); }
export function SheetDescription({ children, ...rest }) { return h("p", rest, children); }
export function SheetFooter({ children, ...rest }) { return h("div", rest, children); }
export function SheetTrigger({ children }) { return h(React.Fragment, null, children); }
export function SheetClose({ children }) { return h(React.Fragment, null, children); }
`,
);

const { qk } = await import("../api/query-keys.ts");
const ContextSessionPage = (
  await import("../pages/agents/ContextSessionPage.tsx")
).default;
const { PromptDiffPane } = await import(
  "../pages/agents/ContextSessionPage.tsx"
);
const MemoryTopicWrapper = (
  await import("../pages/agents/MemoryTopicWrapper.tsx")
).default;

// ---------------------------------------------------------------------------
// fixture
// ---------------------------------------------------------------------------

const A1 = "11111111-1111-4111-8111-111111111111";
const SESSION_KEY = "ctx-sess-12345678";

const ME_RW = {
  role: { name: "admin" },
  permissions: ["agent:prompt:read", "agent:agent:read"],
};
const ME_NO_PROMPT = {
  role: { name: "admin" },
  permissions: ["agent:agent:read"],
};

const SESSION_ITEM = {
  context_session_id: "ctx-sess-1234",
  session_key: SESSION_KEY,
  reported: true,
  cli: "claude",
  transport: "acp",
  listener_version: "1.2.3",
  turns: 2,
  prompt_rows: 2,
  full_used: 1,
  resume_used: 1,
  unused_full: 0,
  first_at: "2026-12-20T01:00:00Z",
  last_at: "2026-12-20T02:00:00Z",
  duration_seconds: 3600,
  tokens: { total: 1900, delta: 400, samples: 2 },
  usage: {
    input: 900,
    output: 300,
    cache_read: 100,
    cache_write: 0,
    measured: true,
    measured_runs: 1,
  },
  origins: { schedule: 2 },
  load_failed: 0,
  last_verdict: "续用命中",
  last_session_action: "resumed",
  resume_supported: true,
  resume_method: "resume",
};

const TURN_RECENT = {
  run_id: 102,
  session_id: "ctx-sess-1234",
  batch_id: "batch-2",
  at: "2026-12-20T02:00:00Z",
  origin: "schedule",
  access: "full",
  state: "completed",
  outcome: "ok",
  failure_reason: null,
  started_at: "2026-12-20T02:00:00Z",
  ended_at: "2026-12-20T02:00:03Z",
  used: {
    prompt_id: 22,
    variant: "resume",
    attempt: 1,
    used: true,
    content_chars: 1200,
    truncated: false,
    system_channel: "acp_session_new",
    system_chars: 400,
  },
  variants: [],
  unused_full: 0,
  verdict: "续用命中",
  total_tokens: 1200,
  usage: {
    input: 700,
    output: 200,
    cache_read: 100,
    cache_write: 0,
    measured: true,
    measured_runs: 1,
  },
  load_failed: false,
  config_version: "cfg-v3",
  session_decision: { reason: "reuse_hit", reuse_hit: true },
  session_action: "resumed",
  tool_calls: 2,
};

const TURN_OLDER = {
  run_id: 101,
  session_id: "ctx-sess-1234",
  batch_id: "batch-1",
  at: "2026-12-20T01:00:00Z",
  origin: "schedule",
  access: "full",
  state: "completed",
  outcome: "ok",
  failure_reason: null,
  started_at: "2026-12-20T01:00:00Z",
  ended_at: "2026-12-20T01:00:02Z",
  used: {
    prompt_id: 21,
    variant: "full",
    attempt: 1,
    used: true,
    content_chars: 2400,
    truncated: false,
    system_channel: "acp_session_new",
    system_chars: 400,
  },
  variants: [],
  unused_full: 0,
  verdict: "system 段变更（old→new）",
  total_tokens: 700,
  usage: {
    input: 500,
    output: 150,
    cache_read: 50,
    cache_write: 0,
    measured: true,
    measured_runs: 1,
  },
  load_failed: false,
  session_action: "new",
  tool_calls: null,
};

const DETAIL: AdminContextSessionDetail = {
  session: SESSION_ITEM as any,
  turns: [TURN_RECENT, TURN_OLDER] as unknown as AdminContextTurn[],
  turns_total: 2,
};

const SENT_PROMPT: AdminContextPrompt = {
  id: 22,
  agent_id: A1,
  run_id: 102,
  session_id: "ctx-sess-1234",
  batch_id: "batch-2",
  variant: "resume",
  attempt: 1,
  used: true,
  fallback: false,
  rotated: false,
  transport: "acp",
  cli: "claude",
  listener_version: "1.2.3",
  origin: "schedule",
  access: "full",
  trigger_event_id: null,
  content_chars: 1200,
  content_sha256: "sha",
  truncated: false,
  section_count: 1,
  has_sections: true,
  system_channel: "acp_session_new",
  system_chars: 400,
  session: {},
  reported_at: null,
  ingested_at: null,
  sent: true,
  sections: [
    {
      key: "who",
      title: "你是谁",
      source: "static",
      start: 0,
      end: 10,
      chars: 400,
      truncated: false,
      segment: "static",
      text: "你是交易员",
    },
  ],
  segment_totals: {
    static_chars: 400,
    dynamic_chars: 800,
    static_sections: 1,
    dynamic_sections: 1,
  },
  content: "完整正文",
};

const RUN_CONTEXT: AdminContextRunContext = {
  run: {
    id: 102,
    agent_id: A1,
    session_id: "ctx-sess-1234",
    state: "completed",
    outcome: "ok",
    failure_reason: null,
    origin: "schedule",
    access: "full",
    started_at: "2026-12-20T02:00:00Z",
    ended_at: "2026-12-20T02:00:03Z",
    tokens: {
      input: 900,
      output: 300,
      cache_read: 100,
      cache_write: 0,
      measured: true,
      measured_runs: 1,
    },
  },
  batch_ids: ["batch-2"],
  sent: [SENT_PROMPT],
  alternates: [],
  messages: {
    user: [
      {
        id: 1,
        role: "user",
        chars: 4,
        content: "看看盘面",
        truncated: false,
        created_at: "2026-12-20T02:00:00Z",
        recalled: false,
        recalled_reason: null,
      },
    ],
    assistant: [
      {
        id: 2,
        role: "assistant",
        chars: 8,
        content: "收到，开始检查",
        truncated: false,
        created_at: "2026-12-20T02:00:01Z",
        recalled: false,
        recalled_reason: null,
      },
    ],
  },
  tools: {
    items: [
      {
        call_id: "call-1",
        name: "get_quote",
        title: "行情",
        provider: "internal",
        status: "ok",
        input: {},
        input_truncated: false,
        started_at: null,
        ended_at: null,
        duration_ms: 1200,
        result: {
          status: "ok",
          chars: 42,
          content: '{"price":10}',
          truncated: false,
          bytes: 42,
          unreported: false,
        },
        events: 2,
      },
    ],
    pagination: {} as any,
    count: 1,
    truncated: false,
    complete: true,
    page_note: "",
  },
  events: { count: 2, by_kind: { tool_call: 1, tool_result: 1 } },
  include_content: false,
  gap: null,
};

const GRAPH_NODE = {
  slug: "trend",
  path: "memory/trend.md",
  title: "趋势跟踪",
  description: "均线多头排列",
  tags: ["趋势"],
  status: "active" as const,
  updated: "2026-12-20T00:00:00Z",
  related: [],
  links: ["risk"],
  backlinks: ["index"],
  degree: 2,
};

const GRAPH: AgentMemoryGraph = {
  status: null,
  scanned: 1,
  count: 1,
  statuses: ["active"],
  nodes: [GRAPH_NODE],
  edges: [],
  tags: [{ tag: "趋势", slugs: ["trend"] }],
  scope: "agent",
  index_path: "memory/index.md",
};

const FILE: MemoryGraphFile = {
  path: "memory/trend.md",
  content: "## 趋势跟踪\n\n均线多头排列。",
  updated_at: "2026-12-20T00:00:00Z",
};

const DIFF: AdminPromptDiff = {
  left: {
    id: 21,
    session_id: "ctx-sess-1234",
    variant: "full",
    content_chars: 2400,
  },
  right: {
    id: 22,
    session_id: "ctx-sess-1234",
    variant: "resume",
    content_chars: 1200,
  },
  sections: [
    { key: "who", status: "same", chars_delta: 0 },
    { key: "role", status: "changed", chars_delta: -120 },
  ],
  diff: "@@ -1,2 +1,2 @@\n-who: 旧\n+who: 新\n context",
  truncated: false,
};

// ---------------------------------------------------------------------------
// 渲染探针
// ---------------------------------------------------------------------------

function contextRoute() {
  return createElement(
    Routes,
    null,
    createElement(Route, {
      path: "/admin-v2/agents/:agentId/context/:sessionKey",
      element: createElement(ContextSessionPage),
    }),
  );
}

function memoryRoute() {
  return createElement(
    Routes,
    null,
    createElement(Route, {
      path: "/admin-v2/agents/:agentId/memory/topic/:slug",
      element: createElement(MemoryTopicWrapper),
    }),
  );
}

function renderContext(
  url: string,
  entries: ReadonlyArray<readonly [unknown, unknown]>,
) {
  resetT35();
  return renderSsr(contextRoute(), {
    initialEntries: [url],
    queries: entries,
  });
}

function meEntry(me: unknown): readonly [unknown, unknown] {
  return [["admin", "me"], query(me)] as const;
}

function detailEntry(detail: unknown, overrides = {}) {
  return [
    qk.contextSession.detail(A1, SESSION_KEY),
    query(detail, overrides),
  ] as const;
}

function pending(overrides: Record<string, unknown> = {}): QueryStubResult<undefined> {
  return query(undefined, {
    status: "pending",
    isLoading: true,
    isPending: true,
    isSuccess: false,
    isFetching: true,
    ...overrides,
  });
}

function failed(
  error: unknown,
  overrides: Record<string, unknown> = {},
): QueryStubResult<undefined> {
  return query(undefined, {
    status: "error",
    isLoading: false,
    isPending: false,
    isSuccess: false,
    isFetching: false,
    isError: true,
    error: error as Error,
    ...overrides,
  });
}

function httpError(status: number, requestId?: string): Error {
  return Object.assign(new Error(`HTTP ${status}`), {
    status,
    ...(requestId ? { requestId } : {}),
  });
}

// ---------------------------------------------------------------------------
// 上下文会话页
// ---------------------------------------------------------------------------

test("上下文会话：正常渲染会话头、轮次表与 v2 返回链", () => {
  const sink = resetT35();
  const html = renderSsr(contextRoute(), {
    initialEntries: [`/admin-v2/agents/${A1}/context/${SESSION_KEY}`],
    queries: [meEntry(ME_RW), detailEntry(DETAIL)],
  });

  assert.match(html, /<h1[^>]*>上下文会话<\/h1>/);
  assert.ok(html.includes(`/admin-v2/agents/${A1}?tab=context`), "返回链应指向 v2 Agent 详情");
  assert.ok(html.includes("ctx-sess-1234"), "会话头应显示可复制会话 id");
  assert.ok(html.includes("ACP · claude"), "环境串应展示传输与 provider");
  assert.ok(html.includes("续用命中"), "最近结论");
  assert.ok(html.includes("#102") && html.includes("#101"), "轮次表应含两轮");
  assert.ok(html.includes("system 段变更"), "应展示判定原文");
  assert.ok(html.includes("对比会话内相邻两轮"), "有相邻两轮时可对比");

  const detailCall = sink.queries.find(
    (call) =>
      JSON.stringify(call.queryKey) ===
      JSON.stringify(qk.contextSession.detail(A1, SESSION_KEY)),
  );
  assert.ok(detailCall, "应查询会话详情");
  assert.equal(detailCall?.enabled, true);
});

test("上下文会话：刷新保留旧数据并显示更新提示", () => {
  const html = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [meEntry(ME_RW), detailEntry(DETAIL, { isFetching: true })],
  );
  assert.ok(html.includes("正在更新…"), "有旧数据刷新中应提示");
  assert.ok(html.includes("ctx-sess-1234"), "旧数据仍保留");
});

test("上下文会话：无 agent:prompt:read 权限显示区块级 ForbiddenInline", () => {
  const sink = resetT35();
  const html = renderSsr(contextRoute(), {
    initialEntries: [`/admin-v2/agents/${A1}/context/${SESSION_KEY}`],
    queries: [meEntry(ME_NO_PROMPT)],
  });
  assert.ok(html.includes('data-slot="forbidden-inline"'));
  assert.ok(html.includes("没有 agent:prompt:read 权限"));
  assert.ok(!html.includes("ctx-sess-1234"));
  const detailCall = sink.queries.find((call) =>
    JSON.stringify(call.queryKey).includes("context-session"),
  );
  assert.ok(detailCall, "会话查询应以 enabled=false 挂起而不请求");
  assert.equal(detailCall?.enabled, false);
});

test("上下文会话：首载骨架（me / 会话各自骨架）", () => {
  const htmlMe = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [
      [["admin", "me"], pending()],
      detailEntry(DETAIL),
    ],
  );
  assert.ok(htmlMe.includes("h-40 w-full"), "me 首载用列表头骨架");
  assert.ok(!htmlMe.includes("ctx-sess-1234"));

  const htmlSession = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [meEntry(ME_RW), detailEntry(undefined, pending())],
  );
  assert.ok(htmlSession.includes("h-64 w-full"), "会话首载用详情骨架");
});

test("上下文会话：403 API 错误按无权限处理", () => {
  const html = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [meEntry(ME_RW), detailEntry(undefined, failed(httpError(403)))],
  );
  assert.ok(html.includes('data-slot="forbidden-inline"'));
  assert.ok(html.includes("没有这个区块的访问权限"));
  assert.ok(!html.includes("ctx-sess-1234"));
});

test("上下文会话：404 保留原文案 + 请求 ID + 重试", () => {
  const html = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [meEntry(ME_RW), detailEntry(undefined, failed(httpError(404, "req-abc")))],
  );
  assert.ok(html.includes("没有这个会话"));
  assert.ok(html.includes("请求 ID：req-abc"));
  assert.ok(html.includes("重试"));
  assert.ok(!html.includes("找不到对应的记录"), "404 应按会话业务文案显示");
});

test("上下文会话：接口成功但无详情显示「没有这个会话」空态", () => {
  const html = renderContext(
    `/admin-v2/agents/${A1}/context/${SESSION_KEY}`,
    [meEntry(ME_RW), detailEntry(null)],
  );
  assert.ok(html.includes('data-slot="empty-state"'));
  assert.ok(html.includes("没有这个会话"));
});

test("上下文会话：?turn=run_id 深链打开轮次详情抽屉并拉取单轮上下文", () => {
  const sink = resetT35();
  const html = renderSsr(contextRoute(), {
    initialEntries: [
      `/admin-v2/agents/${A1}/context/${SESSION_KEY}?turn=102`,
    ],
    queries: [
      meEntry(ME_RW),
      detailEntry(DETAIL),
      [qk.contextSession.runContext(102), query(RUN_CONTEXT)],
    ],
  });
  assert.ok(html.includes("轮次详情"));
  assert.ok(html.includes("#102"));
  assert.ok(html.includes("1 / 2"), "轮次指示器");
  assert.ok(html.includes("上一轮") && html.includes("下一轮"));
  assert.ok(html.includes("实际发送"));
  assert.ok(html.includes("get_quote"));
  assert.ok(html.includes("看看盘面"));
  assert.ok(html.includes("收到，开始检查"));
  assert.ok(html.includes("工具 2"), "工具计数应展示");

  const runCall = sink.queries.find(
    (call) =>
      JSON.stringify(call.queryKey) ===
      JSON.stringify(qk.contextSession.runContext(102)),
  );
  assert.ok(runCall, "应查询该轮上下文");
  assert.equal(runCall?.enabled === false, false);
});

test("上下文会话：非法 agentId 不请求并显示「Agent 编号无效。」", () => {
  const sink = resetT35();
  const html = renderSsr(contextRoute(), {
    initialEntries: [`/admin-v2/agents/not-a-uuid/context/${SESSION_KEY}`],
    queries: [],
  });
  assert.ok(html.includes("Agent 编号无效。"));
  assert.match(html, /<h1[^>]*>上下文会话<\/h1>/);
  assert.ok(html.includes('href="/admin-v2/agents"'));
  assert.equal(sink.queries.length, 0, "非法 agentId 不应发请求");
});

test("PromptDiffPane：展示摘要、段级表、行级 diff 与 400 行截断", () => {
  resetT35();
  const longDiff: AdminPromptDiff = {
    ...DIFF,
    diff: Array.from({ length: 405 }, (_, i) => `+ line ${i + 1}`).join("\n"),
  };
  const html = renderSsr(
    createElement(PromptDiffPane, { left: 21, right: 22 }),
    {
      initialEntries: ["/admin-v2"],
      queries: [
        [qk.contextSession.promptDiff(21, 22), query(longDiff)],
      ],
    },
  );
  assert.ok(html.includes("#21") && html.includes("#22"));
  assert.ok(html.includes("角色设定") || html.includes("role"));
  assert.ok(html.includes("+line") || html.includes("line 1"));
  assert.ok(html.includes("展开其余 5 行"), "超过 400 行时展示折叠提示");
  assert.ok(html.includes("bg-emerald-50") || html.includes("bg-emerald-950/40"));
});

// ---------------------------------------------------------------------------
// 记忆主题包装页
// ---------------------------------------------------------------------------

test("记忆主题：v2 壳包装共用页（v2 返回链 + 单一 h1 + 正文与互引）", () => {
  const sink = resetT35();
  const html = renderSsr(memoryRoute(), {
    initialEntries: [`/admin-v2/agents/${A1}/memory/topic/trend`],
    queries: [
      [["memory-graph", A1, null], query(GRAPH)],
      [["memory-file", A1, GRAPH_NODE.path], query(FILE)],
    ],
  });

  assert.ok(
    html.includes(`/admin-v2/agents/${A1}?tab=memory`),
    "返回链应指向 v2 Agent 详情（tab=memory）",
  );
  assert.ok(html.includes("返回 Agent 详情"));
  assert.equal((html.match(/<h1/g) ?? []).length, 1, "共用页与 v2 壳合计只应有一个 h1");
  assert.ok(html.includes("趋势跟踪"));
  assert.ok(html.includes("memory/trend.md"));
  assert.ok(html.includes("均线多头排列"));
  assert.ok(html.includes("引用了它") && html.includes("它引用了"));
  assert.equal(
    sink.queries.filter((call) => call.enabled === false).length,
    0,
    "主题存在时图谱与正文查询都应启用",
  );
});

test("记忆主题：主题不存在时走共用页空态，仍保留 v2 返回链", () => {
  const html = renderSsr(memoryRoute(), {
    initialEntries: [`/admin-v2/agents/${A1}/memory/topic/unknown`],
    queries: [[["memory-graph", A1, null], query({ ...GRAPH, nodes: [], count: 0 })]],
  });
  assert.ok(html.includes("没有这个主题（可能已被删除或改名）"));
  assert.ok(html.includes(`/admin-v2/agents/${A1}?tab=memory`));
  assert.equal((html.match(/<h1/g) ?? []).length, 1);
});

test("记忆主题：非法 agentId 不进共用页且不请求", () => {
  const sink = resetT35();
  const html = renderSsr(memoryRoute(), {
    initialEntries: ["/admin-v2/agents/not-a-uuid/memory/topic/trend"],
    queries: [],
  });
  assert.match(html, /<h1[^>]*>记忆主题<\/h1>/);
  assert.ok(html.includes("Agent 编号无效。"));
  assert.ok(html.includes('href="/admin-v2/agents"'));
  assert.equal(sink.queries.length, 0);
});
