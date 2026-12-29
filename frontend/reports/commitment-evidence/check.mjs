// 承诺履约界面验收：mock 后端同形数据，渲染用户详情页与 Admin 承诺 tab。
// 截图只含合成标题/消息，不含真实账户、消息或 token。
import { createRequire } from "node:module";
import { mkdirSync } from "node:fs";

const require = createRequire(
  "C:/Users/Administrator/AppData/Local/npm-cache/_npx/0b9ff77863cb6e9f/node_modules/index.js"
);
const { chromium } = require("playwright");

const BASE = process.env.BASE ?? "http://127.0.0.1:5175";
const OUT = new URL(".", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const AGENT_ID = "11111111-1111-4111-8111-111111111111";

const ok = (data) => ({
  status: 200,
  contentType: "application/json",
  body: JSON.stringify({ code: 0, message: "ok", data }),
});
const tool = (fact) =>
  ok({ fact, gap: null, evidence: "e2e synthetic fixture", as_of: "2026-12-17T08:00:00+08:00" });

const source = {
  id: 501,
  role: "user",
  content: "明天盘前先看一下市场情绪，再写一条盘前笔记；别只说你记下了。",
  created_at: "2026-12-17T21:10:00+08:00",
  recalled: false,
};
const reply = {
  id: 502,
  role: "agent",
  content: "已安排到下一个交易日 07:30，会调用已授权的合成情绪工具并交付盘前笔记。",
  created_at: "2026-12-17T21:11:00+08:00",
  recalled: false,
};

const oc = (overrides) => ({
  agenda_id: 701,
  occurrence_at: "2026-12-18T07:30:00+08:00",
  deadline: "2026-12-18T08:30:00+08:00",
  trigger_event_id: 901,
  delivered_at: "2026-12-18T07:30:03+08:00",
  agenda_status: "due",
  status: "fulfilled",
  status_text: "已核验执行",
  verified: true,
  actionable: false,
  replay_allowed: false,
  reasons: [],
  reason_text: [],
  run_ids: [901],
  tool_call_ids: ["call-1"],
  artifact_ids: ["out-1"],
  claims: ["agenda_done"],
  next_occurrence_at: "2026-12-21T07:30:00+08:00",
  ...overrides,
});

const items = [
  {
    commitment: {
      commitment_id: "cm_fulfilled",
      title: "盘前看市场情绪并写笔记",
      cadence: "every_trading_day",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: ["emotion_synthetic"],
      required_artifacts: ["note"],
      data_window: { start: "2026-12-18T07:00:00+08:00", end: "2026-12-18T08:30:00+08:00" },
      source_message_id: 501,
      reply_message_id: 502,
      created_by: "agent",
      created_at: "2026-12-17T21:11:00+08:00",
      canceled_at: null,
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: true,
    scheduling_status: "scheduled",
    scheduling_reasons: [],
    scheduling_reason_text: [],
    next_trigger_at: "2026-12-21T07:30:00+08:00",
    occurrences: [oc({})],
    source_message: source,
    reply_message: reply,
  },
  {
    commitment: {
      commitment_id: "cm_unproven",
      title: "盘前自述完成但没有工具结果",
      cadence: "every_trading_day",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: ["emotion_synthetic"],
      required_artifacts: [],
      data_window: null,
      source_message_id: 501,
      reply_message_id: 502,
      created_by: "agent",
      created_at: "2026-12-17T21:12:00+08:00",
      canceled_at: null,
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: true,
    scheduling_status: "scheduled",
    scheduling_reasons: [],
    scheduling_reason_text: [],
    next_trigger_at: "2026-12-21T07:30:00+08:00",
    occurrences: [
      oc({
        agenda_id: 702,
        status: "unproven",
        status_text: "未证实",
        verified: false,
        actionable: false,
        reasons: ["commitment.tool_trace_unavailable"],
        reason_text: ["本轮工具轨迹不可用，无法确认是否执行；不能算完成，也不能断言没跑。"],
        run_ids: [],
        tool_call_ids: [],
        artifact_ids: [],
        claims: ["wake_done: acted", "agenda_done"],
        trigger_event_id: 902,
      }),
    ],
    source_message: source,
    reply_message: reply,
  },
  {
    commitment: {
      commitment_id: "cm_failed",
      title: "盘前情绪工具失败可恢复",
      cadence: "every_trading_day",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: ["emotion_synthetic"],
      required_artifacts: ["note"],
      data_window: null,
      source_message_id: 501,
      reply_message_id: 502,
      created_by: "agent",
      created_at: "2026-12-17T21:13:00+08:00",
      canceled_at: null,
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: true,
    scheduling_status: "scheduled",
    scheduling_reasons: [],
    scheduling_reason_text: [],
    next_trigger_at: "2026-12-21T07:30:00+08:00",
    occurrences: [
      oc({
        agenda_id: 703,
        status: "failed",
        status_text: "执行失败",
        verified: false,
        actionable: false,
        reasons: ["commitment.tool_failed"],
        reason_text: ["工具调用失败：上游超时；窗口内没有产生有效结果。"],
        run_ids: [903],
        tool_call_ids: ["call-3"],
        artifact_ids: [],
        claims: ["agenda_done"],
        next_occurrence_at: "2026-12-21T07:30:00+08:00",
      }),
    ],
    source_message: source,
    reply_message: reply,
  },
  {
    commitment: {
      commitment_id: "cm_canceled",
      title: "已取消的盘前检查",
      cadence: "once",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: [],
      required_artifacts: [],
      data_window: null,
      source_message_id: 501,
      reply_message_id: 502,
      created_by: "agent",
      created_at: "2026-12-17T21:14:00+08:00",
      canceled_at: "2026-12-17T22:00:00+08:00",
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: false,
    scheduling_status: "not_scheduled",
    scheduling_reasons: ["scheduling.agenda_not_pending"],
    scheduling_reason_text: ["承诺已取消，不再排下一次。"],
    next_trigger_at: null,
    occurrences: [],
    source_message: source,
    reply_message: reply,
  },
  {
    commitment: {
      commitment_id: "cm_old",
      title: "已改期的盘前检查",
      cadence: "once",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: ["emotion_synthetic"],
      required_artifacts: ["note"],
      data_window: null,
      source_message_id: 501,
      reply_message_id: 502,
      created_by: "agent",
      created_at: "2026-12-17T21:15:00+08:00",
      canceled_at: null,
      superseded_by: "cm_new",
      superseded_at: "2026-12-17T22:05:00+08:00",
    },
    scheduled: false,
    scheduling_status: "stale",
    scheduling_reasons: ["scheduling.superseded"],
    scheduling_reason_text: ["这条承诺已被改期替代。"],
    next_trigger_at: null,
    occurrences: [],
    source_message: source,
    reply_message: reply,
  },
  {
    commitment: {
      commitment_id: "cm_unscheduled",
      title: "口头答应但未持久化排程",
      cadence: "every_trading_day",
      due_at: "2026-12-18T07:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: [],
      required_artifacts: [],
      data_window: null,
      source_message_id: 501,
      reply_message_id: null,
      created_by: "agent",
      created_at: "2026-12-17T21:16:00+08:00",
      canceled_at: null,
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: false,
    scheduling_status: "not_scheduled",
    scheduling_reasons: ["scheduling.agenda_missing"],
    scheduling_reason_text: ["没有持久化议程回执，不能称为已安排。"],
    next_trigger_at: null,
    occurrences: [],
    source_message: source,
    reply_message: null,
  },
];

const me = {
  id: "22222222-2222-4222-8222-222222222222",
  principal_id: "33333333-3333-4333-8333-333333333333",
  username: "demo",
  display_name: "演示用户",
  status: "active",
  last_login_at: null,
  created_at: null,
  agent_count: 1,
};
const agent = {
  agent_id: AGENT_ID,
  principal_id: "44444444-4444-4444-8444-444444444444",
  name: "盘前观察员",
  role: "研究员",
  status: "active",
  auto_level: "full",
  autoexec_enabled: true,
  owner_user_id: me.id,
  mandate: {
    max_position_pct: 20,
    max_gross_pct: 60,
    max_daily_loss_pct: 3,
    max_trades_per_day: 5,
  },
  online: true,
  listener_state: "online",
  last_seen_at: "2026-12-17T22:00:00+08:00",
  engine: "claude",
  engine_bound_at: "2026-12-01T09:00:00+08:00",
  allow_web: false,
  history_summary: { total: 42, latest_at: "2026-12-17T21:16:00+08:00" },
};

const pagination = { page: 1, page_size: 20, total: 0, total_pages: 1 };
const calendar = {
  range: { from: "2026-12-17", to: "2026-12-17" },
  days: [],
  gaps: [],
};
const adminMe = {
  admin: {
    id: "1",
    username: "demo-admin",
    display_name: "演示管理员",
    role: "super_admin",
    status: "active",
    must_change_password: false,
    last_login_at: null,
    created_at: null,
  },
  role: { name: "super_admin", description: null },
  permissions: ["*"],
  session_id: "synthetic",
};
const adminAgent = {
  ...agent,
  id: AGENT_ID,
  deleted_at: null,
  liveness: "online",
  listener_last_seen_at: "2026-12-17T22:00:00+08:00",
  playbook_id: null,
  owner_username: "demo",
  account: null,
  contest: null,
  last_wake_at: "2026-12-18T07:30:03+08:00",
  pending_events: 0,
  dead_events: 0,
  created_at: "2026-12-01T09:00:00+08:00",
  memory_namespace: "agent/demo",
  mandate: {
    max_position_pct: 20,
    max_gross_pct: 60,
    max_daily_loss_pct: 3,
    max_trades_per_day: 5,
    max_order_value: 50000,
    allowed_boards: ["main"],
    forbidden_symbols: [],
  },
  wake_policy: { on: [], where: {}, priority: null, budget: {} },
  memory: { notes: 4, open_agenda: 0, open_plans: 1, thesis: "", last_review: null },
};

function userRoutes(route) {
  const url = new URL(route.request().url());
  const path = url.pathname.replace("/api/v1", "");
  if (path === "/auth/me") return route.fulfill(ok(me));
  if (path === `/my/agents/${AGENT_ID}`) return route.fulfill(ok(agent));
  if (path === `/my/agents/${AGENT_ID}/accounts`)
    return route.fulfill(ok({ items: [], count: 0 }));
  if (path === `/my/agents/${AGENT_ID}/actions`)
    return route.fulfill(ok({ items: [], count: 0, pagination, skips: [] }));
  if (path === `/my/agents/${AGENT_ID}/notes`)
    return route.fulfill(ok({ items: [], count: 0, pagination }));
  if (path === `/my/agents/${AGENT_ID}/rules`)
    return route.fulfill(ok({ rules: [], enabled_count: 0 }));
  if (path.startsWith(`/my/agents/${AGENT_ID}/events`))
    return route.fulfill(ok({ items: [], count: 0, pagination, category: null }));
  if (path === "/calendar") return route.fulfill(ok(calendar));
  if (path === "/strategy/playbooks") return route.fulfill(ok({ items: [], count: 0 }));
  if (path === "/my/notifications/unread-count")
    return route.fulfill(ok({ total: 0, by_severity: {} }));
  if (path === "/my/notifications")
    return route.fulfill(ok({ items: [], count: 0, pagination }));
  if (path === `/agents/${AGENT_ID}/commitments`)
    return route.fulfill(tool({ items, count: items.length }));
  return route.fulfill(ok({ items: [], count: 0, pagination }));
}

async function settle(page) {
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(300);
}

async function openDialog(page, title) {
  await page.getByRole("button", { name: new RegExp(title) }).first().click();
  await page.getByRole("dialog").waitFor();
  await page.waitForTimeout(200);
}

mkdirSync(OUT, { recursive: true });
const browser = await chromium.launch({ channel: "msedge" });
const context = await browser.newContext();
await context.addInitScript(() => {
  localStorage.setItem("ashare.user.auth", JSON.stringify({ token: "synthetic-jwt" }));
});
const page = await context.newPage();
page.on("pageerror", (error) => console.error("pageerror:", error.stack || error.message));
page.on("console", (message) => { if (message.type() === "error") console.error("console:", message.text()); });
await page.route("**/api/v1/**", userRoutes);

const url = `${BASE}/me/agents/${AGENT_ID}`;
for (const [name, width, height] of [
  ["user-1440", 1440, 1000],
  ["user-375", 375, 812],
]) {
  await page.setViewportSize({ width, height });
  await page.goto(url, { waitUntil: "networkidle" });
  await settle(page);
  await page.screenshot({ path: `${OUT}/${name}-overview.png`, fullPage: true });
}

await page.setViewportSize({ width: 1440, height: 1000 });
await page.goto(url, { waitUntil: "networkidle" });
await settle(page);
for (const [slug, title] of [
  ["success", "盘前看市场情绪并写笔记"],
  ["unproven", "盘前自述完成但没有工具结果"],
  ["failed", "盘前情绪工具失败可恢复"],
  ["canceled", "已取消的盘前检查"],
  ["superseded", "已改期的盘前检查"],
  ["unscheduled", "口头答应但未持久化排程"],
]) {
  await openDialog(page, title);
  await page.screenshot({ path: `${OUT}/user-1440-dialog-${slug}.png` });
  await page.keyboard.press("Escape");
  await page.waitForTimeout(150);
}

await page.setViewportSize({ width: 375, height: 812 });
await page.goto(url, { waitUntil: "networkidle" });
await settle(page);
await openDialog(page, "盘前看市场情绪并写笔记");
await page.screenshot({ path: `${OUT}/user-375-dialog-success.png` });

const admin = await context.newPage();
await admin.route("**/api/v1/**", (route) => {
  const requestPath = new URL(route.request().url()).pathname.replace("/api/v1", "");
  if (requestPath === "/admin/me") return route.fulfill(ok(adminMe));
  if (requestPath === `/admin/agents/${AGENT_ID}`) return route.fulfill(ok(adminAgent));
  if (requestPath === `/admin/agents/${AGENT_ID}/commitments`)
    return route.fulfill(ok({ items, count: items.length }));
  return route.fulfill(ok({ items: [], count: 0, pagination }));
});
const adminUrl = `${BASE}/admin/agents/${AGENT_ID}?tab=commitments`;
for (const [name, width, height] of [
  ["admin-1440", 1440, 1000],
  ["admin-375", 375, 812],
]) {
  await admin.setViewportSize({ width, height });
  await admin.goto(adminUrl, { waitUntil: "networkidle" });
  await settle(admin);
  await admin.screenshot({ path: `${OUT}/${name}-commitments.png`, fullPage: true });
}

await browser.close();
console.log(`screenshots written to ${OUT}`);
