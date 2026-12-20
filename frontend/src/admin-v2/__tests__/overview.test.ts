/**
 * T1.1 运行总览（item 592）SSR + 模型测试。
 *
 * 覆盖验收点：
 * - 聚合 6 个既有接口 + 风险/数据健康/比赛待审批：9 个 KPI、需要关注列表、三张明细卡；
 * - 任一来源失败只该来源绑定的卡片进 ErrorState，其余卡片照常渲染；
 * - 有旧数据时卡片显示「非最新」并保留旧值；`LastUpdated` 10s 轮询、过期提示；
 * - viewer 能看到总览但没有任何无权限跳转；operator 只看到有权限来源与对应链接；
 * - 侧栏徽标（纯函数计数 + AdminSidebar 渲染 + AdminShell 注入接线）；
 * - 路由/注册表已落地 + query key 追加 + 轮询间隔常量。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement } from "react";
import { query, renderSsr } from "./helpers/index.ts";

import type { AdminPermissionPrincipal } from "../api/permissions";
import type {
  AdminAgentRow,
  AdminCostOverview,
  AdminCostOverviewRow,
  AdminDataHealthReport,
  AdminDeadLetterPage,
  AdminEventPage,
  AdminRiskStatus,
  AdminTask,
  AdminTaskList,
  HealthInfo,
} from "@/lib/admin-api";
import type {
  AgentsOverviewData,
  ContestsOverviewData,
  OverviewSourceData,
} from "../pages/overview/overview-model";

const { qk } = await import("../api/query-keys.ts");
const model = await import("../pages/overview/overview-model.ts");
const { OverviewPage } = await import("../pages/overview/OverviewPage.tsx");
const { ADMIN_ROUTES, adminNavGroupsFor } = await import("../routes.tsx");
const { ADMIN_PAGE_REGISTRY } = await import("../page-registry.ts");
const { AdminSidebar } = await import("../shell/AdminSidebar.tsx");

const DAY = "2026-12-21";
const NOW_ISO = "2026-12-21T02:00:00Z";

const superAdmin: AdminPermissionPrincipal = {
  role: { name: "super_admin" },
  permissions: ["*"],
};
const viewer: AdminPermissionPrincipal = { role: { name: "viewer" }, permissions: [] };
const agentReader: AdminPermissionPrincipal = {
  role: { name: "operator" },
  permissions: ["agent:agent:read"],
};

const healthData: HealthInfo = {
  ok: true,
  app: "ashare-arena",
  env: "test",
  time: NOW_ISO,
};

const agentsData = {
  items: [
    {
      id: "a1",
      agent_id: "agent-1",
      name: "Alpha",
      status: "active",
      liveness: "online",
      pending_events: 0,
      dead_events: 0,
    },
    {
      id: "a2",
      agent_id: "agent-2",
      name: "Beta",
      status: "paused",
      liveness: "idle",
      pending_events: 2,
      dead_events: 1,
    },
  ],
} as unknown as AgentsOverviewData;

const costsData = {
  day: DAY,
  items: [
    {
      agent_id: "a1",
      agent_name: "Alpha",
      status: "active",
      limit: 1000,
      remaining: 500,
      runs: 2,
      measured_runs: 1,
      measured_tokens: 1200,
      unmeasured_runs: 1,
      unmeasured_tokens: 300,
      total_tokens: 1500,
      measured: true,
      skipped_wakes: 0,
    },
    {
      agent_id: "a2",
      agent_name: "Beta",
      status: "paused",
      limit: 1000,
      remaining: 900,
      runs: 1,
      measured_runs: 1,
      measured_tokens: 0,
      unmeasured_runs: 0,
      unmeasured_tokens: 0,
      total_tokens: 0,
      measured: true,
      skipped_wakes: 0,
    },
  ],
  count: 2,
  pagination: {},
} as unknown as AdminCostOverview;

const contestsData = {
  contests: [
    { id: 1, name: "十二月杯", status: "applying" },
    { id: 2, name: "跨年杯", status: "running" },
  ],
  entriesByContest: {
    1: [
      { id: 11, agent_id: "a1", account_id: "acct-1", status: "pending" },
      { id: 12, agent_id: "a2", account_id: "acct-2", status: "approved" },
    ],
  },
} as unknown as ContestsOverviewData;

const riskData = {
  as_of: NOW_ISO,
  today: DAY,
  kill_switch: { enabled: false, by: null, reason: null, since: null },
  breakers: [
    { id: 1, kind: "daily_loss", status: "active", active: true, day: DAY },
    { id: 2, kind: "anomaly_pause", status: "cleared", active: false, day: DAY },
  ],
  anomaly_thresholds: {},
} as unknown as AdminRiskStatus;

const dataHealthData = {
  as_of: NOW_ISO,
  latest_trade_date: DAY,
  summary: { ok: 20, warn: 1, fail: 1 },
  tables: [],
  orphans: {},
  anomalies: [],
} as unknown as AdminDataHealthReport;

const eventsData = {
  total: 3,
  page: 1,
  page_size: 8,
  total_pages: 1,
  items: [
    {
      id: "e1",
      type: "order.filled",
      type_label: "订单成交",
      severity: 1,
      created_at: NOW_ISO,
      delivery: { pending: 1, delivered: 1, skipped: 0, failed: 1, discarded: 0, unknown: 0, total: 3 },
    },
  ],
} as unknown as AdminEventPage;

const deadLettersData = {
  total: 2,
  items: [],
  page: 1,
  page_size: 10,
  total_pages: 1,
} as unknown as AdminDeadLetterPage;

const tasksData = {
  server_time: NOW_ISO,
  items: [
    {
      name: "sync-marketdata",
      kind: "sync",
      schedule: "0 * * * *",
      enabled: true,
      running: false,
      next_run: null,
      last: { state: "error", error: "连接超时" },
    },
    {
      name: "ok-task",
      kind: "sync",
      schedule: "0 * * * *",
      enabled: true,
      running: false,
      next_run: null,
      last: { state: "ok" },
    },
  ],
} as unknown as AdminTaskList;

const allData: OverviewSourceData = {
  health: healthData,
  agents: agentsData,
  costs: costsData,
  contests: contestsData,
  risk: riskData,
  dataHealth: dataHealthData,
  events: eventsData,
  deadLetters: deadLettersData,
  tasks: tasksData,
};

function kpiLabelPresent(html: string, label: string): boolean {
  return html.includes(`>${label}</p>`);
}

function sourceQueryEntry(
  source: (typeof model.OVERVIEW_SOURCES)[number],
  result: ReturnType<typeof query>,
): readonly [unknown, unknown] {
  return [qk.overviewSources.source(source), result];
}

function renderOverview(options: {
  readonly principal: AdminPermissionPrincipal;
  readonly data?: Partial<OverviewSourceData>;
  readonly updatedAt?: number;
  readonly overrides?: Partial<
    Record<(typeof model.OVERVIEW_SOURCES)[number], ReturnType<typeof query>>
  >;
}): string {
  const data = { ...allData, ...options.data };
  const updatedAt = options.updatedAt ?? Date.now();
  const sources = model.visibleOverviewSources(options.principal);
  const entries: Array<readonly [unknown, unknown]> = [
    [["admin", "me"], query(options.principal)],
  ];
  for (const source of sources) {
    const result =
      options.overrides?.[source] ?? query(data[source], { dataUpdatedAt: updatedAt });
    entries.push(sourceQueryEntry(source, result));
  }
  return renderSsr(createElement(OverviewPage), {
    initialEntries: ["/admin-v2"],
    queries: entries,
  });
}

// ---------------------------------------------------------------------------
// 1. 正常渲染（parity #1：9 KPI / 需要关注 / 三张明细卡 / 可点跳转 / 更新于）
// ---------------------------------------------------------------------------

test("总览 SSR：全量来源渲染 9 个 KPI、需要关注与三张明细卡，链接按权限给出", () => {
  const html = renderOverview({ principal: superAdmin });

  // 9 个 KPI 标题
  for (const label of [
    "服务健康",
    "事件量",
    "活跃 Agent",
    "进行中比赛",
    "待审批报名",
    "未解除熔断",
    "死信",
    "失败任务",
    "今日消耗",
  ]) {
    assert.ok(html.includes(label), `缺少 KPI：${label}`);
  }
  // 数值/口径来自既有接口口径
  assert.ok(html.includes("在线 1 · 待处理唤醒 2"));
  assert.ok(html.includes("最近 1 条 · 投递失败 1"));
  assert.ok(html.includes("未计量估算 1 次"));
  assert.ok(html.includes("运行中 0 个 · 共 2 个任务"));

  // 需要关注：熔断、任务失败、死信、数据异常、待审批报名、Agent 积压
  assert.ok(html.includes("需要关注"));
  assert.ok(html.includes("未解除熔断"));
  assert.ok(html.includes("任务失败：sync-marketdata"));
  assert.ok(html.includes("死信待处理"));
  assert.ok(html.includes("数据异常"));
  assert.ok(html.includes("warn 1 · fail 1"));
  assert.ok(html.includes("待审批报名：十二月杯"));
  assert.ok(html.includes("Beta 队列积压"));
  assert.ok(html.includes("8 项"), "待关注总数应为 8");

  // 三张明细卡
  assert.ok(html.includes("Agent 队列积压"));
  assert.ok(html.includes("Beta"));
  assert.ok(html.includes("待处理 2"));
  assert.ok(html.includes("最近事件"));
  assert.ok(html.includes("订单成交"));
  assert.ok(html.includes("失败 1"));
  assert.ok(html.includes("今日消耗较高"));
  assert.ok(html.includes("实测 1,200"));
  assert.ok(html.includes("估算 1 次"));

  // 可点跳转（KPI、需要关注行、快捷入口）
  assert.ok(html.includes('href="/admin-v2/agents"'));
  assert.ok(html.includes('href="/admin-v2/contests?contest=1"'));
  assert.ok(html.includes('href="/admin-v2/risk#circuit-breakers"'));
  assert.ok(html.includes('href="/admin-v2/events?tab=dlq"'));
  assert.ok(html.includes('href="/admin-v2/events"'));
  assert.ok(html.includes('href="/admin-v2/tasks?tab=runs&amp;task=sync-marketdata"'));
  assert.ok(html.includes('href="/admin-v2/data-health?section=anomalies"'));
  assert.ok(html.includes('href="/admin-v2/config"'));
  assert.ok(html.includes('href="/admin-v2/datasources"'));
  assert.ok(html.includes('href="/admin-v2/datasources?focus=auction_process"'));
  // 每个 KPI 都有对应跳转
  assert.ok(html.includes('href="/admin-v2/data-health"'), "服务健康 KPI 应跳数据健康");
  assert.ok(html.includes('href="/admin-v2/events"'), "事件量 KPI 应跳事件管理");
  assert.ok(html.includes('href="/admin-v2/agents"'), "活跃 Agent / 今日消耗 KPI 应跳 Agent 管理");
  assert.ok(html.includes('href="/admin-v2/contests"'), "比赛 KPI 应跳比赛管理");
  assert.ok(html.includes('href="/admin-v2/risk#circuit-breakers"'), "熔断 KPI 应跳风控熔断区");
  assert.ok(html.includes('href="/admin-v2/events?tab=dlq"'), "死信 KPI 应跳事件管理死信页");
  assert.ok(html.includes('href="/admin-v2/tasks?tab=runs"'), "失败任务 KPI 应跳任务管理运行记录");

  // LastUpdated：时间、刷新按钮、无过期提示
  assert.ok(/更新于 \d{2}:\d{2}:\d{2}/.test(html));
  assert.ok(html.includes('aria-label="刷新"'));
  assert.equal(html.includes("数据可能已过期"), false);
  assert.equal(html.includes("非最新"), false);
});

// ---------------------------------------------------------------------------
// 2. 来源失败：只该来源绑定的卡片 ErrorState，其余正常
// ---------------------------------------------------------------------------

test("任一来源失败只影响自己绑定的卡片，其余来源照常渲染", () => {
  const expectedAlerts: Record<(typeof model.OVERVIEW_SOURCES)[number], number> = {
    health: 1,
    agents: 2, // 活跃 Agent KPI + Agent 队列积压卡
    costs: 2, // 今日消耗 KPI + 今日消耗较高卡
    contests: 2, // 进行中比赛 KPI + 待审批报名 KPI
    risk: 1,
    dataHealth: 0, // 只进「需要关注」的缺失提示，没有独立卡片
    events: 2, // 事件量 KPI + 最近事件卡
    deadLetters: 1,
    tasks: 1,
  };

  for (const failing of model.OVERVIEW_SOURCES) {
    const html = renderOverview({
      principal: superAdmin,
      overrides: {
        [failing]: query(undefined, {
          error: new Error(`boom-${failing}`),
          status: "error",
          isError: true,
          isSuccess: false,
          isLoading: false,
          isPending: false,
          isFetching: false,
        }),
      },
    });

    const alertCount = (html.match(/role="alert"/g) ?? []).length;
    assert.equal(alertCount, expectedAlerts[failing], `${failing} 失败时 ErrorState 数量`);
    if (failing === "dataHealth") {
      // dataHealth 不是既有 6 接口，只喂「需要关注」；失败时没有独立卡片，只提示来源不可用
      assert.equal(html.includes("boom-dataHealth"), false, "只在需要关注使用，不渲染独立错误卡");
    } else {
      assert.ok(html.includes(`boom-${failing}`), `${failing} 失败文案应显示`);
    }
    if (failing === "costs" || failing === "events") {
      // costs / events 不进「需要关注」口径，不误报待关注不完整
      assert.equal(html.includes("部分来源不可用"), false, `${failing} 不参与需要关注口径`);
    } else {
      assert.ok(
        html.includes("部分来源不可用"),
        `${failing} 失败时需要关注提示部分来源不可用`,
      );
    }

    // 其余 KPI 标题仍在（失败来源绑定的 KPI 才消失）
    const hiddenLabels: Record<(typeof model.OVERVIEW_SOURCES)[number], string[]> = {
      health: ["服务健康"],
      agents: ["活跃 Agent"],
      costs: ["今日消耗"],
      contests: ["进行中比赛", "待审批报名"],
      risk: ["未解除熔断"],
      dataHealth: [],
      events: ["事件量"],
      deadLetters: ["死信"],
      tasks: ["失败任务"],
    };
    for (const label of [
      "服务健康",
      "事件量",
      "活跃 Agent",
      "进行中比赛",
      "待审批报名",
      "未解除熔断",
      "死信",
      "失败任务",
      "今日消耗",
    ]) {
      if (hiddenLabels[failing].includes(label)) {
        assert.equal(
          kpiLabelPresent(html, label),
          false,
          `${failing} 失败时自己的 KPI 不应正常展示：${label}`,
        );
      } else {
        assert.ok(kpiLabelPresent(html, label), `${failing} 失败不应影响 KPI：${label}`);
      }
    }
    if (failing !== "health") assert.ok(html.includes("正常"), "服务健康卡应照常正常");
  }
});

// ---------------------------------------------------------------------------
// 3. 旧数据「非最新」+ LastUpdated 过期 + 轮询间隔
// ---------------------------------------------------------------------------

test("有旧数据时卡片保留旧值并标注「非最新」，LastUpdated 过期提示", () => {
  const oldUpdatedAt = Date.now() - 5 * 60_000;
  const html = renderOverview({
    principal: superAdmin,
    updatedAt: oldUpdatedAt,
    overrides: {
      tasks: query(tasksData, {
        dataUpdatedAt: oldUpdatedAt,
        error: new Error("刷新失败"),
        status: "error",
        isError: true,
        isSuccess: false,
      }),
    },
  });

  assert.ok(html.includes("刷新失败，下面仍是上次的结果"));
  assert.ok(html.includes("非最新"));
  assert.ok(html.includes("数据可能已过期"));
  // 旧数据仍展示（任务失败明细 + 失败任务 KPI）
  assert.ok(html.includes("任务失败：sync-marketdata"));
  assert.ok(html.includes("连接超时"));
  assert.ok(html.includes("失败任务"));
  // 其它来源没有报错
  assert.equal(html.includes("服务健康") && html.includes("正常"), true);
});

test("慢来源加载期间标「加载中」而不是误报「部分来源不可用」", () => {
  const loadingDataHealth = query(undefined, {
    data: undefined,
    error: null,
    status: "pending",
    isLoading: true,
    isPending: true,
    isFetching: true,
    isError: false,
    isSuccess: false,
  });
  const html = renderOverview({
    principal: superAdmin,
    overrides: { dataHealth: loadingDataHealth },
  });
  assert.ok(html.includes("部分来源加载中"));
  assert.equal(html.includes("部分来源不可用"), false);
  // 已取到的其它来源仍正常展示（待关注总数不含尚未加载的 dataHealth）
  assert.ok(html.includes("6 项"), "应显示已取到来源的待关注总数（8 - dataHealth 2）");
  assert.ok(html.includes("正常"));

  // 空态时仍在加载，不冒充「当前没有需要关注的异常」
  const noIssuesData: Partial<OverviewSourceData> = {
    health: healthData,
    agents: { items: [] } as unknown as AgentsOverviewData,
    contests: { contests: [], entriesByContest: {} },
    risk: {
      as_of: NOW_ISO,
      today: DAY,
      kill_switch: { enabled: false, by: null, reason: null, since: null },
      breakers: [],
      anomaly_thresholds: {},
    } as unknown as AdminRiskStatus,
    deadLetters: {
      total: 0,
      items: [],
      page: 1,
      page_size: 10,
      total_pages: 0,
    } as unknown as AdminDeadLetterPage,
    tasks: { server_time: NOW_ISO, items: [] } as unknown as AdminTaskList,
    dataHealth: undefined,
  };
  const pendingHtml = renderOverview({
    principal: superAdmin,
    data: noIssuesData,
    overrides: { dataHealth: loadingDataHealth },
  });
  assert.ok(pendingHtml.includes("部分来源加载中，完成后会自动更新"));
  assert.equal(pendingHtml.includes("当前没有需要关注的异常"), false);
});

test("轮询间隔 10s（慢 dataHealth 单列 60s）且页面 LastUpdated / useQueries 接线一致", () => {
  assert.equal(model.OVERVIEW_POLL_INTERVAL_MS, 10_000);
  assert.equal(model.OVERVIEW_DATA_HEALTH_POLL_INTERVAL_MS, 60_000);

  const dir = resolve(import.meta.dirname, "../pages/overview");
  const hookSource = readFileSync(resolve(dir, "use-overview-data.ts"), "utf8");
  assert.ok(hookSource.includes("refetchInterval:"));
  assert.ok(hookSource.includes("source === \"dataHealth\""));
  assert.ok(hookSource.includes("? OVERVIEW_DATA_HEALTH_POLL_INTERVAL_MS"));
  assert.ok(hookSource.includes(": OVERVIEW_POLL_INTERVAL_MS"));
  assert.ok(hookSource.includes("refetchOnWindowFocus: true"));
  assert.ok(hookSource.includes("useQueries("));
  const pageSource = readFileSync(resolve(dir, "OverviewPage.tsx"), "utf8");
  assert.ok(pageSource.includes("intervalMs={OVERVIEW_POLL_INTERVAL_MS}"));
  assert.ok(pageSource.includes("<AsyncContent"));
  assert.ok(pageSource.includes("LastUpdated"));

  // fresh 数据渲染「更新于」+ 刷新按钮（SSR 已覆盖；此处再校验时间未过期不出警告）
  const html = renderOverview({ principal: superAdmin, updatedAt: Date.now() });
  assert.ok(/更新于 \d{2}:\d{2}:\d{2}/.test(html));
  assert.equal(html.includes("数据可能已过期"), false);
});

// ---------------------------------------------------------------------------
// 4. viewer / 部分权限：不渲染无权限跳转
// ---------------------------------------------------------------------------

test("viewer 能看到总览，但不渲染任何无权限跳转与未授权来源", () => {
  const html = renderOverview({ principal: viewer });

  assert.ok(html.includes("运行总览"));
  assert.ok(html.includes("服务健康"));
  assert.ok(html.includes("正常"));
  assert.ok(html.includes("当前没有需要关注的异常"));
  assert.ok(html.includes("无异常"));

  // 没有任何跳转链接（health 的 data-health 链接需 config:param:read；快捷入口需各自权限）
  assert.equal(html.includes("kpi-card-link"), false);
  assert.equal(html.includes('href="/admin-v2'), false);
  // 无权限来源的 KPI/卡都不出现（也没有因缺数据报错）
  for (const label of ["事件量", "活跃 Agent", "进行中比赛", "待审批报名", "未解除熔断", "死信", "失败任务", "今日消耗"]) {
    assert.equal(kpiLabelPresent(html, label), false, `viewer 不应看到未授权 KPI：${label}`);
  }
  assert.equal(html.includes("部分来源不可用"), false);
  assert.equal((html.match(/role="alert"/g) ?? []).length, 0);
});

test("仅有 agent:agent:read 的管理员只看到 health/agents/costs，链接也只指向有权限页面", () => {
  const html = renderOverview({ principal: agentReader });

  for (const label of ["服务健康", "活跃 Agent", "今日消耗"]) {
    assert.ok(html.includes(label), `应有 KPI：${label}`);
  }
  for (const label of ["事件量", "进行中比赛", "待审批报名", "未解除熔断", "死信", "失败任务"]) {
    assert.equal(kpiLabelPresent(html, label), false, `无权限不应渲染 KPI：${label}`);
  }
  assert.ok(html.includes('href="/admin-v2/agents"'));
  for (const href of [
    "/admin-v2/contests",
    "/admin-v2/risk",
    "/admin-v2/events",
    "/admin-v2/tasks",
    "/admin-v2/data-health",
    "/admin-v2/config",
    "/admin-v2/datasources",
  ]) {
    assert.equal(html.includes(`href="${href}`), false, `无权限不应出现链接：${href}`);
  }
  assert.equal(html.includes("部分来源不可用"), false);
});

// ---------------------------------------------------------------------------
// 5. 模型纯函数：权限门控 / 派生 / 需要关注截断 / 徽标计数
// ---------------------------------------------------------------------------

test("模型：来源可见性与 overviewHref 权限门控", () => {
  assert.deepEqual(model.visibleOverviewSources(viewer), ["health"]);
  assert.deepEqual(model.visibleOverviewSources(agentReader), ["health", "agents", "costs"]);
  assert.deepEqual(model.visibleOverviewSources(superAdmin), [...model.OVERVIEW_SOURCES]);
  assert.deepEqual(model.visibleOverviewSources(null), []);

  assert.equal(model.overviewHref(viewer, "contests"), undefined);
  assert.equal(model.overviewHref(viewer, "data-health"), undefined);
  assert.equal(model.overviewHref(null, "agents"), undefined);
  assert.equal(
    model.overviewHref(superAdmin, "risk", {}, undefined, "circuit-breakers"),
    "/admin-v2/risk#circuit-breakers",
  );
  const tasksHref = model.overviewHref(superAdmin, "tasks", {}, { tab: "runs", task: "sync-marketdata" });
  assert.ok(tasksHref?.includes("/admin-v2/tasks"));
  assert.ok(tasksHref?.includes("tab=runs"));
  assert.ok(tasksHref?.includes("task=sync-marketdata"));
  assert.equal(model.overviewHref(agentReader, "agents"), "/admin-v2/agents");
});

test("模型：各来源派生口径与旧页一致", () => {
  const agents = model.deriveAgentsOverview(agentsData);
  assert.equal(agents.online, 1);
  assert.equal(agents.active, 1);
  assert.equal(agents.total, 2);
  assert.equal(agents.pendingWakes, 2);
  assert.equal(agents.deadEvents, 1);
  assert.deepEqual(agents.backlog.map((agent: AdminAgentRow) => agent.name), ["Beta"]);

  const costs = model.deriveCostsOverview(costsData);
  assert.equal(costs.billedTokens, 1500);
  assert.equal(costs.measuredTokens, 1200);
  assert.equal(costs.unmeasuredRuns, 1);
  assert.deepEqual(costs.spenders.map((row: AdminCostOverviewRow) => row.agent_name), ["Alpha"]);

  const contests = model.deriveContestsOverview(contestsData);
  assert.equal(contests.running, 1);
  assert.equal(contests.applying, 1);
  assert.equal(contests.pendingTotal, 1);
  assert.deepEqual(contests.pendingByContest.map((entry) => [entry.contest.id, entry.pending]), [[1, 1]]);

  const risk = model.deriveRiskOverview(riskData);
  assert.equal(risk.killSwitchEnabled, false);
  assert.equal(risk.activeBreakersCount, 1);
  assert.equal(risk.attentionCount, 1);
  assert.equal(model.riskBreakerKindLabel("daily_loss"), "单日亏损熔断");

  const events = model.deriveEventsOverview(eventsData);
  assert.equal(events.total, 3);
  assert.equal(events.failedDeliveries, 1);
  assert.equal(events.pendingDeliveries, 1);

  const dataHealth = model.deriveDataHealthOverview(dataHealthData);
  assert.equal(dataHealth.warn, 1);
  assert.equal(dataHealth.fail, 1);
  assert.equal(dataHealth.issues, 2);

  const tasks = model.deriveTasksOverview(tasksData);
  assert.equal(tasks.total, 2);
  assert.equal(tasks.running, 0);
  assert.deepEqual(tasks.failed.map((task: AdminTask) => task.name), ["sync-marketdata"]);
});

test("模型：需要关注每组最多 6 行 + 其余汇总行，总数仍按全部计数", () => {
  const manyTasks = {
    server_time: NOW_ISO,
    items: Array.from({ length: 8 }, (_, index) => ({
      name: `task-${index}`,
      kind: "sync",
      schedule: "* * * * *",
      enabled: true,
      running: false,
      next_run: null,
      last: { state: "error", error: `err-${index}` },
    })),
  } as unknown as AdminTaskList;
  const attention = model.buildAttentionOverview(superAdmin, {
    ...allData,
    tasks: manyTasks,
  });
  const taskItems = attention.items.filter((item) => item.key.startsWith("task:"));
  assert.equal(taskItems.length, 6);
  const more = attention.items.find((item) => item.key === "tasks:more");
  assert.ok(more);
  assert.equal(more.count, 2);
  assert.ok(taskItems.every((item) => item.href?.includes("/admin-v2/tasks?tab=runs")));

  // total 含其它来源：8 tasks + breaker 1 + dlq 2 + dataHealth 2 + contests 1 + agents backlog 1
  assert.equal(attention.total, 15);
});

test("模型：侧栏徽标按来源数据计算，不造假 0，不完整时不报总待关注数", () => {
  assert.deepEqual(model.buildOverviewBadgeCounts(superAdmin, allData), {
    pendingEntries: 1,
    breakers: 1,
    dataHealth: 2,
    failedTasks: 1,
    dlq: 2,
    attention: 8,
  });
  // viewer 仅 health 数据可用且无异常 -> 没有任何徽标键（不显示 0）
  assert.deepEqual(model.buildOverviewBadgeCounts(viewer, { health: healthData }), {});
  // 任一可见来源未取到数据 -> 不给总待关注数，但其它来源徽标照常
  const partial = model.buildOverviewBadgeCounts(superAdmin, { ...allData, tasks: undefined });
  assert.equal("attention" in partial, false);
  assert.equal(partial.failedTasks, undefined);
  assert.equal(partial.pendingEntries, 1);
  assert.equal(partial.dlq, 2);
  // 全健康（无待审批/熔断/异常/失败任务/死信/积压）-> 空对象而不是各 0 键
  const healthyData: OverviewSourceData = {
    health: healthData,
    agents: { items: [] } as unknown as AgentsOverviewData,
    costs: { day: DAY, items: [], count: 0, pagination: {} } as unknown as AdminCostOverview,
    contests: { contests: [], entriesByContest: {} },
    risk: {
      as_of: NOW_ISO,
      today: DAY,
      kill_switch: { enabled: false, by: null, reason: null, since: null },
      breakers: [],
      anomaly_thresholds: {},
    } as unknown as AdminRiskStatus,
    dataHealth: {
      as_of: NOW_ISO,
      latest_trade_date: DAY,
      summary: { ok: 22, warn: 0, fail: 0 },
      tables: [],
      orphans: {},
      anomalies: [],
    } as unknown as AdminDataHealthReport,
    events: { total: 0, items: [], page: 1, page_size: 8, total_pages: 0 } as unknown as AdminEventPage,
    deadLetters: { total: 0, items: [], page: 1, page_size: 10, total_pages: 0 } as unknown as AdminDeadLetterPage,
    tasks: { server_time: NOW_ISO, items: [] } as unknown as AdminTaskList,
  };
  assert.deepEqual(model.buildOverviewBadgeCounts(superAdmin, healthyData), {});
  assert.ok(model.missingOverviewSources(superAdmin, { ...allData, risk: undefined }).includes("risk"));
});

// ---------------------------------------------------------------------------
// 6. 侧栏徽标渲染与 AdminShell 注入、路由/注册表/query key
// ---------------------------------------------------------------------------

test("AdminSidebar 能用 badgeCounts 渲染总览徽标，AdminShell 注入徽标数据源", () => {
  const html = renderSsr(
    createElement(AdminSidebar, {
      principal: superAdmin,
      routes: ADMIN_ROUTES,
      collapsed: true,
      badgeCounts: { attention: 3, pendingEntries: 2 },
    }),
    { initialEntries: ["/admin-v2"] },
  );
  // 折叠态可访问名携带徽标数量（运行总览 = attention 3）
  assert.ok(html.includes('aria-label="运行总览，3 项待处理"'), "总览徽标应走 attention 计数");

  const expanded = renderSsr(
    createElement(AdminSidebar, {
      principal: superAdmin,
      routes: ADMIN_ROUTES,
      badgeCounts: { attention: 3 },
    }),
    { initialEntries: ["/admin-v2"] },
  );
  assert.ok(expanded.includes("运行总览"));
  assert.ok(expanded.includes(">3<"));

  const shellSource = readFileSync(
    resolve(import.meta.dirname, "../shell/AdminShell.tsx"),
    "utf8",
  );
  assert.ok(shellSource.includes("useAdminOverviewBadgeCounts(principal)"));
  assert.equal((shellSource.match(/badgeCounts=\{badgeCounts\}/g) ?? []).length, 2);

  // 无徽标时侧栏不显示数字
  const noBadge = renderSsr(
    createElement(AdminSidebar, {
      principal: superAdmin,
      routes: ADMIN_ROUTES,
      collapsed: true,
      badgeCounts: {},
    }),
    { initialEntries: ["/admin-v2"] },
  );
  assert.ok(noBadge.includes('aria-label="运行总览"'));
});

test("路由与页面注册表：overview 已实现、command 导航可见、query key 追加", () => {
  const overviewRoute = ADMIN_ROUTES.find((route) => route.name === "overview");
  assert.ok(overviewRoute);
  assert.equal(overviewRoute.implemented, true);
  assert.equal(overviewRoute.badge, "attention");
  assert.equal(overviewRoute.permission, undefined);
  assert.equal(typeof ADMIN_PAGE_REGISTRY.overview, "function");

  const viewerNav = adminNavGroupsFor(viewer, ADMIN_ROUTES);
  assert.ok(viewerNav.some((group) => group.routes.some((route) => route.name === "overview")));
  const viewerRoutes = viewerNav.flatMap((group) => group.routes);
  for (const route of viewerRoutes) {
    assert.equal(
      route.permission,
      undefined,
      `viewer 只能看到登录即可的页面：${route.name}`,
    );
    assert.equal(
      route.implemented,
      true,
      `viewer 导航只能含已实现页面：${route.name}`,
    );
  }
  const leaderboardRoute = viewerRoutes.find((route) => route.name === "leaderboard");
  assert.ok(leaderboardRoute, "viewer 能看到只读排行榜（登录即可）");
  assert.equal(leaderboardRoute.implemented, true);
  assert.equal(leaderboardRoute.permission, undefined);
  assert.equal(typeof ADMIN_PAGE_REGISTRY.leaderboard, "function");

  // query key 挂在 overview 命名空间下，保持已有 qk.overview() 不变
  assert.deepEqual(qk.overview(), ["admin-v2", "overview"]);
  assert.deepEqual(qk.overviewSources.source("tasks"), [
    "admin-v2",
    "overview",
    "source",
    "tasks",
  ]);
  assert.deepEqual(qk.overviewSources.source("tasks").slice(0, 2), qk.overview());
  // 每个来源 key 互不相同
  const ids = new Set(
    model.OVERVIEW_SOURCES.map((source) => JSON.stringify(qk.overviewSources.source(source))),
  );
  assert.equal(ids.size, model.OVERVIEW_SOURCES.length);
});
