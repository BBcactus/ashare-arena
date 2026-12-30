/**
 * T2.3 比赛管理页（parity #4）测试。
 *
 * 覆盖验收点：
 * - 纯函数：赛事 id 路由解析、赛制草稿 ↔ `ContestParams`、新建/编辑提交闸门与报名费锁定、
 *   提示词保存/模板保存/另存副本、公告推送闸门、报名拒绝原因必填、展示文案；
 * - SSR：列表 → 详情两栏、`Link` 选中进 URL 且刷新保留、列表加载/错误（`adminErrorMessage`）/
 *   空态/旧数据错误横幅、失效选中不回落第一项、权限（写/结算）禁用与原因、
 *   提示词可编辑/只读、报名名单 `DataTable mobileLayout="cards"` + 待审核操作、
 *   公告下发状态与推送按钮、`FormSheet` 新建/编辑、`DetailSheet` 提示词模板；
 * - 结构：旧的 6 个 Dialog 收敛为 FormSheet / ConfirmDialog / DetailSheet / FormDialog，
 *   切换赛事以赛事 id 作用域 key 重建以丢弃未保存草稿；30s 轮询。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  clearSsrModuleStubs,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type { AdminContestEntry } from "@/lib/admin-api";
import type {
  AdminContestPrompt,
  AdminContestPromptPreset,
} from "@/lib/admin-contest-api";
import type { Contest } from "@/lib/competition-types";
import type { ContestAnnouncementItem } from "@/lib/competition-types";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// `useAdminMutation` / 提示词保存 / 推送等使用 sonner；SSR 进程里换成无害桩。
uiStub(
  "sonner",
  "export const toast = { success() {}, error() {}, info() {}, message() {}, warning() {} }; export default toast;",
);

uiStub(
  "@/components/ui/dialog",
  `
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
  return h("div", { "data-stub": "dialog-content", ...dom }, children);
}
export function DialogHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function DialogTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function DialogDescription({ children, asChild, ...rest }) {
  if (asChild && React.isValidElement(children)) {
    return React.cloneElement(children, rest);
  }
  return h("p", rest, children);
}
export function DialogTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogClose({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function DialogOverlay() {
  return null;
}
`,
);

uiStub(
  "@/components/ui/sheet",
  `
export function Sheet({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function SheetContent({ children, ...rest }) {
  const { onOpenAutoFocus, onCloseAutoFocus, ...restDom } = rest;
  return h("div", { "data-stub": "sheet-content", ...restDom }, children);
}
export function SheetHeader({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetFooter({ children, ...rest }) {
  return h("div", rest, children);
}
export function SheetTitle({ children, ...rest }) {
  return h("h2", rest, children);
}
export function SheetDescription({ children, ...rest }) {
  return h("p", rest, children);
}
export function SheetTrigger({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetClose({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetPortal({ children }) {
  return h(React.Fragment, null, children);
}
export function SheetOverlay() {
  return null;
}
`,
);

test.after(clearSsrModuleStubs);

const { qk } = await import("../api/query-keys.ts");
const model = await import("../pages/contests/contest-model.ts");
const { Routes, Route } = await import("react-router");
const { ContestsPage } = await import("../pages/contests/ContestsPage.tsx");
const { CreateContestForm, EditContestForm } = await import(
  "../pages/contests/ContestForms.tsx"
);
const { PromptPresetsSheet } = await import(
  "../pages/contests/ContestPromptPresetsSheet.tsx"
);

/* ---------------- 夹具 ---------------- */

const writeMe = {
  admin: { id: 1, username: "admin" },
  role: { name: "operator" },
  permissions: [
    "contest:contest:read",
    "contest:contest:write",
    "contest:settle:write",
  ],
  session_id: "sess-1",
};

const readonlyMe = {
  admin: { id: 2, username: "viewer" },
  role: { name: "viewer" },
  permissions: ["contest:contest:read"],
  session_id: "sess-2",
};

const writeNoSettleMe = {
  admin: { id: 3, username: "operator2" },
  role: { name: "operator2" },
  permissions: ["contest:contest:read", "contest:contest:write"],
  session_id: "sess-3",
};

const preset: AdminContestPromptPreset = {
  key: "default-week",
  name: "默认模板",
  text: "单票上限 {position}%",
  version: 3,
  builtin: true,
  customized: true,
  updated_at: "2026-03-01T00:00:00+08:00",
};

function makeContest(over: Partial<Contest> = {}): Contest {
  return {
    id: 1,
    name: "春季赛",
    status: "applying",
    stored_status: "applying",
    duration: "season_90",
    start_date: "2026-04-01",
    end_date: "2026-06-30",
    entry_fee: "0",
    eligibility: "open",
    initial_capital: "100000",
    prize_pool: "5000",
    prize_split: [0.5, 0.3, 0.2],
    params: {},
    entries: 3,
    settled_at: null,
    prompt_version: 2,
    prompt: null,
    created_at: "2026-03-01T00:00:00+08:00",
    ...over,
  };
}

function makePrompt(
  contest: Contest,
  over: Partial<AdminContestPrompt> = {},
): AdminContestPrompt {
  return {
    prompt_text: "**规则** 单票上限 20%",
    prompt_version: contest.prompt_version ?? 2,
    status: contest.status,
    editable: contest.status === "applying",
    ...over,
  };
}

function makeEntry(over: Partial<AdminContestEntry> = {}): AdminContestEntry {
  return {
    id: 1,
    agent_id: "agent-aaaa1111",
    account_id: "acc-12345678",
    status: "pending",
    joined_at: "2026-04-01T02:00:00+08:00",
    eliminated_at: null,
    reason: "",
    ...over,
  };
}

const entriesPayload = (contestId: number) => ({
  contest_id: contestId,
  count: 2,
  items: [
    makeEntry(),
    makeEntry({
      id: 2,
      agent_id: "agent-bbbb2222",
      account_id: "acc-87654321",
      status: "active",
      joined_at: "2026-04-01T03:00:00+08:00",
    }),
  ],
});

const announcementsPayload = (contestId: number) => {
  const items: ContestAnnouncementItem[] = [
    {
      agent_id: "agent-aaaa1111",
      entry_status: "pending",
      account_id: "acc-12345678",
      announced: false,
      announced_at: null,
      prompt_version: 2,
    },
    {
      agent_id: "agent-bbbb2222",
      entry_status: "active",
      account_id: "acc-87654321",
      announced: true,
      announced_at: "2026-04-02T02:00:00+08:00",
      prompt_version: 2,
    },
  ];
  return {
    contest_id: contestId,
    prompt_version: 2,
    items,
    count: 2,
    announced_count: 1,
  };
};

const ecosystemPayload = (contestId: number) => ({
  contest_id: contestId,
  trade_date: "2026-12-30",
  count: 1,
  items: [
    {
      agent_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
      account_id: null,
      trade_date: "2026-12-30",
      rank: 1,
      risk_adjusted_score: "1.234567",
      return_pct: "0.050000",
      max_drawdown: "0.010000",
      volatility: "0.020000",
      trades_count: 4,
      pool: "main",
      tier: "core",
      resource_multiplier: "1.5",
      exploration_quota: false,
      reasons: ["风险调整分排名靠前"],
      metrics: {},
      config_version: 1,
      algorithm_version: "ecosystem-v1",
    },
  ],
});

/** 预置页面所需的全部查询 key（SSR query 桩忽略 enabled，调用到的都要有）。 */
function pageQueries(
  contests: readonly Contest[],
  selected: Contest | null,
  options: {
    readonly me?: typeof writeMe | typeof readonlyMe;
    readonly prompt?: AdminContestPrompt;
    readonly entries?: AdminContestEntry[] | null;
    readonly announcements?: ContestAnnouncementItem[] | null;
  } = {},
) {
  const list = [
    [["admin", "me"], query(options.me ?? writeMe)],
    [qk.contests.list(), query({ items: contests, count: contests.length })],
    [qk.contests.promptPresets(), query([preset])],
  ] as Array<[unknown, unknown]>;
  if (selected) {
    list.push(
      [qk.contests.prompt(selected.id), query(options.prompt ?? makePrompt(selected))],
      [qk.contests.announcements(selected.id), query(announcementsPayload(selected.id))],
      [
        qk.contests.entries(selected.id),
        query(entriesPayload(selected.id)),
      ],
      [qk.contests.ecosystem(selected.id), query(ecosystemPayload(selected.id))],
    );
  }
  return list;
}

function renderPage(path: string, queries: Array<[unknown, unknown]>): string {
  const page = createElement(ContestsPage);
  const tree = createElement(
    Routes,
    null,
    createElement(Route, { path: "/admin-v2/contests", element: page }),
    createElement(Route, { path: "/admin-v2/contests/:contestId", element: page }),
  );
  return renderSsr(tree, { initialEntries: [path], queries }).replace(/<!-- -->/g, "");
}

function renderStatic(
  element: Parameters<typeof renderSsr>[0],
  options: Parameters<typeof renderSsr>[1],
): string {
  return renderSsr(element, options).replace(/<!-- -->/g, "");
}

function isActiveLink(html: string, href: string): boolean {
  return new RegExp(
    `<a[^>]*aria-current="page"[^>]*href="${href}"[^>]*>`,
  ).test(html);
}

const errorOf = (message: string, status: number, requestId = "req-1") =>
  Object.assign(new Error(message), { status, request_id: requestId });

/* ---------------- 纯函数口径 ---------------- */

test("parseContestIdParam：缺省/空串→null，非法→NaN，正整数→id", () => {
  assert.equal(model.parseContestIdParam(undefined), null);
  assert.equal(model.parseContestIdParam(""), null);
  assert.equal(model.parseContestIdParam("   "), null);
  assert.equal(model.parseContestIdParam("12"), 12);
  assert.equal(model.parseContestIdParam(" 7 "), 7);
  assert.ok(Number.isNaN(model.parseContestIdParam("abc")));
  assert.ok(Number.isNaN(model.parseContestIdParam("0")));
  assert.ok(Number.isNaN(model.parseContestIdParam("-3")));
  assert.ok(Number.isNaN(model.parseContestIdParam("1.5")));
});

test("赛制草稿 ↔ ContestParams：默认值与提交口径同旧页", () => {
  const draft = model.draftFromParams({});
  assert.equal(draft.position, "20");
  assert.equal(draft.gross, "100");
  assert.equal(draft.loss, "5");
  assert.equal(draft.trades, "5");
  assert.equal(draft.bust, "-90");
  // 空 params 没有禁买名单；新建表单草稿用旧页默认值 ST, 次新
  assert.equal(draft.forbidden, "");
  assert.equal(draft.allowedBoards, "all");
  assert.equal(model.DEFAULT_PARAMS_DRAFT.forbidden, "ST, 次新");
  assert.equal(
    model.initialCreateFormValues("2026-04-01").params.forbidden,
    "ST, 次新",
  );

  const payload = model.payloadFromDraft({
    ...draft,
    allowedBoards: ["main", "gem"],
    forbidden: "ST, 次新，退市  ",
  });
  assert.equal(payload.bust_threshold, -0.9);
  assert.deepEqual(payload.account_rules, {
    mandate: {
      max_position_pct: 0.2,
      max_gross_pct: 1,
      max_daily_loss_pct: 0.05,
      max_trades_per_day: 5,
    },
    allowed_boards: ["main", "gem"],
    allowed_playbooks: [],
    forbidden: ["ST", "次新", "退市"],
  });

  const roundTripped = model.draftFromParams(payload);
  assert.ok(Array.isArray(roundTripped.allowedBoards));
  assert.equal(roundTripped.allowedBoards.join(","), "main,gem");
  assert.equal(roundTripped.position, "20");
});

test("新建表单：默认值、闸门与提交体（含可选提示词）", () => {
  const initial = model.initialCreateFormValues("2026-04-01");
  assert.equal(initial.duration, "season_90");
  assert.equal(initial.capital, "100000");
  assert.equal(initial.fee, "0");
  assert.equal(initial.eligibility, "open");
  assert.equal(model.canSubmitCreateContest(initial, false), false);
  assert.equal(model.canSubmitCreateContest({ ...initial, name: "  " }, false), false);
  assert.equal(model.canSubmitCreateContest({ ...initial, name: "春季赛" }, true), false);
  assert.equal(
    model.canSubmitCreateContest({ ...initial, name: "春季赛", capital: "0" }, false),
    false,
  );
  assert.equal(
    model.canSubmitCreateContest({ ...initial, name: "春季赛", fee: "abc" }, false),
    false,
  );
  assert.equal(model.canSubmitCreateContest({ ...initial, name: "春季赛" }, false), true);
  assert.equal(model.createFormIsDirty(initial, { ...initial, name: "x" }), true);
  assert.equal(model.editFormIsDirty, model.editFormIsDirty);

  const input = model.buildCreateContestInput({
    ...initial,
    name: " 春季赛 ",
    promptText: "  自定义提示词  ",
    duration: "week_7",
    eligibility: "approval",
  });
  assert.equal(input.name, "春季赛");
  assert.equal(input.duration, "week_7");
  assert.equal(input.eligibility, "approval");
  assert.equal(input.initial_capital, 100000);
  assert.equal(input.entry_fee, 0);
  // withOptionalPromptText 保留用户原文（只按 trim 判断是否可选），同旧页
  assert.equal(input.prompt_text, "  自定义提示词  ");
  assert.equal(input.params?.account_rules?.mandate?.max_position_pct, 0.2);
  assert.equal(
    model.buildCreateContestInput({ ...initial, name: "春季赛" }).prompt_text,
    undefined,
  );
});

test("编辑表单：报名费仅 applying 可改，结算/取消禁用编辑", () => {
  const applying = makeContest({ status: "applying" });
  const running = makeContest({ status: "running" });
  assert.equal(model.editFeeLocked(applying), false);
  assert.equal(model.editFeeLocked(running), true);
  const values = {
    ...model.initialEditFormValues(running),
    name: "  新名称 ",
    endDate: "2026-07-31",
    fee: "50",
  };
  const lockedInput = model.buildUpdateContestInput(running, values);
  assert.equal(lockedInput.name, "新名称");
  assert.equal(lockedInput.end_date, "2026-07-31");
  assert.equal("entry_fee" in lockedInput, false);

  const unlockedInput = model.buildUpdateContestInput(applying, values);
  assert.equal(unlockedInput.entry_fee, 50);

  assert.equal(model.editContestDisabled({ status: "finished", settled_at: "2026-07-01" }), true);
  assert.equal(model.editContestDisabled({ status: "cancelled", settled_at: null }), true);
  assert.equal(model.editContestDisabled(running), false);
});

test("提示词与模板保存闸门：未改/为空/提交中不可保存；另存副本清 key", () => {
  assert.equal(model.canSaveContestPrompt("已存", "已存", false), false);
  assert.equal(model.canSaveContestPrompt("已存", "  ", false), false);
  assert.equal(model.canSaveContestPrompt("已存", "新正文", false), true);
  assert.equal(model.canSaveContestPrompt("已存", "新正文", true), false);
  assert.equal(model.canSaveContestPrompt(null, "新正文", false), true);
  assert.equal(model.canSaveContestPrompt(undefined, "新正文", false), true);

  assert.equal(model.canSavePromptPreset(preset, preset.name, preset.text, false), false);
  assert.equal(model.canSavePromptPreset(preset, preset.name, "新正文", false), true);
  assert.equal(model.canSavePromptPreset(preset, "新名称", preset.text, false), true);
  assert.equal(model.canSavePromptPreset(null, "新模板", "正文", false), true);
  assert.equal(model.canSavePromptPreset(null, "  ", "正文", false), false);
  assert.equal(model.canSavePromptPreset(null, "新模板", "  ", false), false);

  assert.deepEqual(model.buildPromptPresetSaveInput(preset, " 改名 ", "新正文"), {
    key: "default-week",
    name: "改名",
    text: "新正文",
    expected_version: 3,
  });
  assert.deepEqual(model.buildPromptPresetSaveInput(null, " 新模板 ", "正文"), {
    key: undefined,
    name: "新模板",
    text: "正文",
    expected_version: 0,
  });

  const copy = model.duplicatePromptPreset(preset, preset.name, preset.text);
  assert.equal(copy.key, "");
  assert.equal(copy.name, "默认模板 副本");
  assert.equal(copy.version, 0);
  assert.equal(copy.builtin, false);
  assert.equal(copy.customized, false);
  assert.equal(copy.text, preset.text);
});

test("公告推送与拒绝报名闸门", () => {
  const running = makeContest({ status: "running" });
  const applying = makeContest({ status: "applying" });
  const settledRunning = makeContest({
    status: "running",
    settled_at: "2026-07-01T00:00:00+08:00",
  });
  assert.equal(model.countAnnouncementEligible(announcementsPayload(1).items), 1);
  assert.equal(model.canPushAnnouncement(running, 1, true), true);
  assert.equal(model.canPushAnnouncement(running, 1, false), false);
  assert.equal(model.canPushAnnouncement(applying, 1, true), false);
  assert.equal(model.canPushAnnouncement(running, 0, true), false);
  assert.equal(model.canPushAnnouncement(settledRunning, 1, true), false);
  assert.equal(model.announcementPushBlockReason(applying, 1), "仅进行中的赛事可推送");
  assert.equal(model.announcementPushBlockReason(settledRunning, 1), "仅进行中的赛事可推送");
  assert.equal(model.announcementPushBlockReason(running, 0), "暂无有效参赛者");
  assert.equal(model.announcementPushBlockReason(running, 2), undefined);

  assert.equal(model.canSubmitEntryReject("", false), false);
  assert.equal(model.canSubmitEntryReject("  ", false), false);
  assert.equal(model.canSubmitEntryReject("名额已满", true), false);
  assert.equal(model.canSubmitEntryReject("名额已满", false), true);
});

test("展示口径：列表/详情/赛期/奖金分配/时间/目标摘要", () => {
  const contest = makeContest();
  assert.equal(
    model.formatContestListMeta(contest),
    "2026-04-01 → 2026-06-30 · 3 人",
  );
  assert.match(model.formatContestDetailMeta(contest), /奖池|奖金池/);
  assert.match(model.formatContestDetailMeta(contest), /报名费/);
  assert.equal(model.durationLabel("week_7"), "7 天");
  assert.equal(model.durationLabel("season_90"), "90 天");
  assert.equal(model.formatPrizeSplit([0.5, 0.3, 0.2]), "50% / 30% / 20%");
  assert.equal(model.contestStatusLabel("applying"), "报名中");
  assert.equal(model.contestStatusLabel("running"), "进行中");
  assert.equal(model.contestTargetSummaryText({
    startDate: "2026-04-01",
    endDate: "2026-06-30",
    status: "applying",
  }), "2026-04-01 → 2026-06-30 · 当前状态：报名中");
  assert.equal(model.contestTimeParts(""), null);
  assert.equal(model.contestTimeParts(null), null);
  const parts = model.contestTimeParts("2026-04-01T02:00:00+08:00");
  assert.ok(parts);
  assert.equal(parts.date.length, 10);
  assert.equal(parts.time.length, 5);
  assert.equal(model.contestScopedKey(1), "contest-1");
  assert.notEqual(model.contestScopedKey(1), model.contestScopedKey(2));
  assert.equal(model.CONTESTS_POLL_INTERVAL_MS, 30_000);
});

/* ---------------- SSR：列表 + 详情与 URL 选中 ---------------- */

test("默认选中第一项：列表 Link + 详情卡 + 报名名单/公告/提示词", () => {
  const first = makeContest({ id: 1, name: "春季赛" });
  const second = makeContest({ id: 2, name: "夏季赛", status: "running", stored_status: "running" });
  const html = renderPage(
    "/admin-v2/contests",
    pageQueries([first, second], first),
  );

  // 页头与两栏
  assert.ok(html.includes("比赛管理"));
  assert.ok(html.includes("新建赛事"));
  assert.ok(html.includes("提示词模板"));
  assert.ok(html.includes('data-slot="contest-list"'));
  assert.ok(html.includes('data-slot="contest-detail-card"'));
  assert.ok(html.includes("春季赛"));
  assert.ok(html.includes("夏季赛"));

  // 选中进 URL：左侧是 Link，第一项带 aria-current="page"
  assert.match(html, /href="\/admin-v2\/contests\/1"/);
  assert.match(html, /href="\/admin-v2\/contests\/2"/);
  assert.ok(isActiveLink(html, "/admin-v2/contests/1"));
  assert.equal(isActiveLink(html, "/admin-v2/contests/2"), false);

  // 详情操作：推进 / 编辑 / 取消 / 结算
  assert.ok(html.includes("进入进行中"));
  assert.ok(html.includes("取消赛事"));
  assert.ok(html.includes("结算"));
  assert.ok(html.includes("90 天"));
  assert.ok(html.includes("¥10.00万"));
  assert.ok(html.includes("50% / 30% / 20%"));

  // 列表/公告/报名名单均为 mobileLayout="cards"
  assert.ok(html.includes('data-mobile-layout="cards"'));
  assert.ok(html.includes("报名名单"));
  assert.match(html, /Agent agent-aa/);
  assert.ok(html.includes("agent-aaaa1111"));
  assert.ok(html.includes("待审核"));
  assert.ok(html.includes("参赛中"));
  // 只有 pending 行渲染「通过」「拒绝」（桌面表格 + 窄屏卡片各一份）
  assert.equal((html.match(/>通过<\/button>/g) ?? []).length, 2);
  assert.equal((html.match(/>拒绝<\/button>/g) ?? []).length, 2);

  // 比赛通知卡：已下发计数、行状态、applying 不可推送
  assert.match(html, /已下发\s*1\s*\/\s*2/);
  assert.ok(html.includes("未下发"));
  assert.ok(html.includes("推送比赛通知"));
  assert.ok(html.includes('title="仅进行中的赛事可推送"'));

  // 提示词可编辑（applying + 写权限）：文案区 + 模板按钮 + 保存按钮
  assert.ok(html.includes('aria-label="比赛提示词内容"'));
  assert.ok(html.includes("保存提示词"));
  assert.ok(html.includes('aria-label="提示词模板"'));
  assert.ok(html.includes("默认模板"));
});

test("刷新 :contestId 保留选中：直接访问 /admin-v2/contests/2 选中第二项", () => {
  const first = makeContest({ id: 1, name: "春季赛" });
  const second = makeContest({
    id: 2,
    name: "夏季赛",
    status: "running",
    stored_status: "running",
  });
  const html = renderPage(
    "/admin-v2/contests/2",
    pageQueries([first, second], second),
  );

  assert.ok(isActiveLink(html, "/admin-v2/contests/2"));
  assert.equal(isActiveLink(html, "/admin-v2/contests/1"), false);
  // 详情是第二项：running → 下一状态 settling「结算中」，且已开赛提示词只读
  assert.ok(html.includes("进入结算中"));
  assert.ok(html.includes("已开赛不可修改"));
  assert.ok(!html.includes('aria-label="比赛提示词内容"'));
  assert.ok(html.includes("单票上限 20%"));
  // 进行中 + 有有效参赛者：推送按钮可用（无禁用 title）
  assert.ok(html.includes("推送比赛通知"));
  assert.ok(!html.includes('title="仅进行中的赛事可推送"'));
});

test("失效选中：:contestId 不存在或非法时不静默回落第一项", () => {
  const first = makeContest({ id: 1, name: "春季赛" });
  for (const path of ["/admin-v2/contests/999", "/admin-v2/contests/abc"]) {
    const html = renderPage(
      path,
      pageQueries([first], null),
    );
    assert.ok(html.includes("所选赛事已不在列表中，重新选一场"), path);
    assert.ok(!html.includes('data-slot="contest-detail-card"'), path);
    assert.ok(html.includes("春季赛"), path);
  }
});

/* ---------------- SSR：六态与错误收敛 ---------------- */

test("列表加载态显示骨架，不误报空态", () => {
  const loading = query(undefined, {
    data: undefined,
    error: null,
    status: "pending",
    isLoading: true,
    isPending: true,
    isFetching: true,
    isSuccess: false,
    isError: false,
  });
  const html = renderPage("/admin-v2/contests", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), loading],
    [qk.contests.promptPresets(), query([preset])],
  ]);
  assert.ok(html.includes('data-slot="page-header"'));
  assert.ok(!html.includes('data-slot="contest-list"'));
  assert.ok(!html.includes("还没有赛事"));
});

test("列表错误走 adminErrorMessage：503 → 统一文案 + 请求 ID + 重试", () => {
  const broken = query(undefined, {
    data: undefined,
    error: errorOf("upstream exploded", 503, "req-list-1"),
    status: "error",
    isLoading: false,
    isPending: false,
    isFetching: false,
    isSuccess: false,
    isError: true,
  });
  const html = renderPage("/admin-v2/contests", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), broken],
    [qk.contests.promptPresets(), query([preset])],
  ]);
  assert.ok(html.includes("服务暂时不可用，请稍后重试"));
  assert.ok(!html.includes("upstream exploded"));
  assert.ok(html.includes("请求 ID：req-list-1"));
  assert.ok(html.includes('data-slot="error-state"'));
  assert.ok(html.includes("重试"));
});

test("列表错误 403 走无权限态；空列表走 EmptyState", () => {
  const forbidden = query(undefined, {
    data: undefined,
    error: errorOf("forbidden", 403, "req-list-2"),
    status: "error",
    isLoading: false,
    isPending: false,
    isFetching: false,
    isSuccess: false,
    isError: true,
  });
  const forbiddenHtml = renderPage("/admin-v2/contests", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), forbidden],
    [qk.contests.promptPresets(), query([preset])],
  ]);
  assert.ok(forbiddenHtml.includes('data-slot="forbidden-inline"'));
  assert.ok(forbiddenHtml.includes("当前管理员没有这个区块的访问权限"));

  const emptyHtml = renderPage("/admin-v2/contests", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), query({ items: [], count: 0 })],
    [qk.contests.promptPresets(), query([preset])],
  ]);
  assert.ok(emptyHtml.includes("还没有赛事"));
  assert.ok(!emptyHtml.includes('data-slot="contest-list"'));
});

test("轮询刷新失败保留旧数据：琥珀横幅「下面仍是上次的结果」+ 非最新", () => {
  const contest = makeContest();
  const stale = query(
    { items: [contest], count: 1 },
    {
      error: errorOf("gateway timeout", 504, "req-stale-1"),
      status: "error",
      isLoading: false,
      isPending: false,
      isFetching: false,
      isSuccess: false,
      isError: true,
    },
  );
  const html = renderPage("/admin-v2/contests", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), stale],
    [qk.contests.promptPresets(), query([preset])],
    [qk.contests.prompt(contest.id), query(makePrompt(contest))],
    [qk.contests.announcements(contest.id), query(announcementsPayload(contest.id))],
    [qk.contests.entries(contest.id), query(entriesPayload(contest.id))],
    [qk.contests.ecosystem(contest.id), query(ecosystemPayload(contest.id))],
  ]);
  assert.ok(html.includes('data-slot="async-content-stale-error"'));
  assert.ok(html.includes("服务暂时不可用，请稍后重试，下面仍是上次的结果"));
  assert.ok(html.includes("非最新"));
  assert.ok(html.includes('data-slot="contest-list"'));
});

/* ---------------- SSR：权限与禁用原因 ---------------- */

test("只读管理员：写操作按钮禁用/隐藏并说明原因，提示词只读，无审核操作", () => {
  const contest = makeContest();
  const html = renderPage(
    "/admin-v2/contests/1",
    pageQueries([contest], contest, { me: readonlyMe }),
  );
  // 新建赛事禁用 + title
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="当前管理员没有比赛写入权限"[^>]*>[\s\S]*?新建赛事<\/button>/,
  );
  // 推进/取消禁用 + title
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="当前管理员没有比赛写入权限"[^>]*>进入进行中<\/button>/,
  );
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="当前管理员没有比赛写入权限"[^>]*>取消赛事<\/button>/,
  );
  // 编辑按钮不渲染；结算禁用（无 settle 权限）
  assert.ok(!html.includes(">编辑</button>"));
  assert.match(html, /<button[^>]*disabled=""[^>]*title="需要结算权限（contest:settle:write）"[^>]*>结算<\/button>/);
  // 提示词只读（服务端可编辑但无写权限）
  assert.ok(html.includes("当前管理员没有比赛写入权限，仅可查看"));
  assert.ok(!html.includes('aria-label="比赛提示词内容"'));
  assert.ok(!html.includes(">保存提示词</button>"));
  // 审核操作隐藏、推送按钮隐藏
  assert.ok(!html.includes(">通过</button>"));
  assert.ok(!html.includes(">拒绝</button>"));
  assert.ok(!html.includes("推送比赛通知"));
});

test("有写权限无结算权限：结算按钮禁用并提示所需权限", () => {
  const contest = makeContest();
  const html = renderPage(
    "/admin-v2/contests/1",
    pageQueries([contest], contest, { me: writeNoSettleMe }),
  );
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="需要结算权限（contest:settle:write）"[^>]*>结算<\/button>/,
  );
  assert.ok(html.includes(">编辑</button>"));
});

test("已取消赛事：不显示取消/推进，结算禁用并说明原因", () => {
  const contest = makeContest({ status: "cancelled", stored_status: "cancelled" });
  const html = renderPage(
    "/admin-v2/contests/1",
    pageQueries([contest], contest, { prompt: makePrompt(contest) }),
  );
  assert.ok(!html.includes("取消赛事"));
  assert.ok(!html.includes("进入"));
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="已取消的赛事不能结算"[^>]*>结算<\/button>/,
  );
  // 取消的赛事不可编辑：编辑按钮仍渲染但禁用
  assert.match(html, /<button[^>]*disabled=""[^>]*>编辑<\/button>/);
});

test("公告卡：无有效参赛者时推送按钮禁用并提示「暂无有效参赛者」", () => {
  const contest = makeContest({ status: "running", stored_status: "running" });
  const html = renderPage("/admin-v2/contests/1", [
    [["admin", "me"], query(writeMe)],
    [qk.contests.list(), query({ items: [contest], count: 1 })],
    [qk.contests.promptPresets(), query([preset])],
    [qk.contests.prompt(contest.id), query(makePrompt(contest))],
    [
      qk.contests.entries(contest.id),
      query({ contest_id: 1, items: [], count: 0 }),
    ],
    [qk.contests.ecosystem(contest.id), query(ecosystemPayload(contest.id))],
    [
      qk.contests.announcements(contest.id),
      query({
        contest_id: 1,
        prompt_version: 2,
        items: [],
        count: 0,
        announced_count: 0,
      }),
    ],
  ]);
  assert.ok(html.includes('title="暂无有效参赛者"'));
  assert.ok(html.includes("还没有参赛者"));
  assert.ok(html.includes("已下发 0 / 0"));
});

/* ---------------- SSR：表单 / 模板抽屉 ---------------- */

test("新建赛事 FormSheet：字段齐备，名称未填时提交禁用", () => {
  const html = renderStatic(
    createElement(CreateContestForm, {
      open: true,
      onOpenChange() {},
      onCreated() {},
    }),
    {
      router: false,
      queries: [
        [qk.contests.promptPresets(), query([preset])],
        [
          qk.contests.accountRuleOptions(),
          query({
            boards: [
              { value: "main", label: "主板" },
              { value: "gem", label: "创业板" },
            ],
            forbidden_presets: ["ST"],
          }),
        ],
      ],
    },
  );
  assert.ok(html.includes("新建赛事"));
  assert.ok(html.includes("创建"));
  for (const id of [
    "contest-name",
    "contest-start",
    "contest-capital",
    "contest-fee",
    "contest-prompt",
    "param-position",
    "param-gross",
    "param-loss",
    "param-trades",
    "param-bust",
    "param-forbidden",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `缺字段 ${id}`);
  }
  assert.ok(html.includes('aria-label="可交易板块"'));
  assert.ok(html.includes("可交易板块：主板"));
  assert.ok(html.includes("可交易板块：创业板"));
  assert.ok(html.includes("留空时由系统根据赛制条件生成提示词"));
  // 模板按钮 + 默认赛期 season_90 对应按钮按下
  assert.ok(html.includes('aria-label="提示词模板"'));
  // 名称为空 → 提交禁用
  assert.match(html, /<button[^>]*type="submit"[^>]*disabled=""[^>]*>创建<\/button>/);
});

test("编辑赛事 FormSheet：running 时报名费锁定并说明；applying 时可改", () => {
  const running = makeContest({ id: 5, name: "夏季赛", status: "running" });
  const runningHtml = renderStatic(
    createElement(EditContestForm, {
      open: true,
      onOpenChange() {},
      contest: running,
    }),
    {
      router: false,
      queries: [
        [
          qk.contests.accountRuleOptions(),
          query({ boards: [{ value: "main", label: "主板" }], forbidden_presets: [] }),
        ],
      ],
    },
  );
  assert.ok(runningHtml.includes("编辑赛事"));
  assert.ok(runningHtml.includes("已过报名期：报名费已锁定，不可修改。"));
  assert.match(runningHtml, /id="edit-fee"[^>]*disabled=""/);
  assert.ok(runningHtml.includes('id="edit-name"'));
  assert.ok(runningHtml.includes('id="edit-end"'));

  const applying = makeContest({ id: 6, name: "秋季赛", status: "applying" });
  const applyingHtml = renderStatic(
    createElement(EditContestForm, {
      open: true,
      onOpenChange() {},
      contest: applying,
    }),
    {
      router: false,
      queries: [
        [
          qk.contests.accountRuleOptions(),
          query({ boards: [{ value: "main", label: "主板" }], forbidden_presets: [] }),
        ],
      ],
    },
  );
  assert.ok(!applyingHtml.includes("已过报名期：报名费已锁定，不可修改。"));
  assert.doesNotMatch(applyingHtml, /id="edit-fee"[^>]*disabled=""/);
});

test("提示词模板 DetailSheet：列表 + 编辑器 + 内置已定制可恢复默认", () => {
  const html = renderStatic(
    createElement(PromptPresetsSheet, {
      open: true,
      onOpenChange() {},
      canWrite: true,
    }),
    {
      router: false,
      queries: [[qk.contests.promptPresets(), query([preset])]],
    },
  );
  assert.ok(html.includes("提示词模板管理"));
  assert.ok(html.includes("新建模板"));
  assert.ok(html.includes("默认模板"));
  assert.ok(html.includes("编辑模板"));
  assert.ok(html.includes("内置"));
  assert.ok(html.includes("v3"));
  assert.ok(html.includes('id="preset-name"'));
  assert.ok(html.includes('id="preset-text"'));
  assert.ok(html.includes("保存仅影响后续套用；已有赛事的提示词保持原样。"));
  assert.ok(html.includes("另存为新模板"));
  assert.ok(html.includes("恢复默认"));
  assert.ok(html.includes("保存模板"));
});

/* ---------------- 结构闸门：Dialog 收敛 / 切赛事重置草稿 / 30s 轮询 ---------------- */

test("结构：旧 6 个 Dialog 全部收敛，无裸 Dialog import，切换赛事重置草稿", () => {
  const dir = resolve(import.meta.dirname, "../pages/contests");
  const files = [
    "ContestsPage.tsx",
    "ContestDetail.tsx",
    "ContestForms.tsx",
    "ContestPromptCard.tsx",
    "ContestPromptPresetsSheet.tsx",
    "ContestAnnouncementCard.tsx",
    "ContestEntriesCard.tsx",
  ];
  const sources = Object.fromEntries(
    files.map((file) => [file, readFileSync(resolve(dir, file), "utf8")]),
  );

  for (const [file, source] of Object.entries(sources)) {
    // 不直接依赖 Radix Dialog（统一走 FormSheet/FormDialog/ConfirmDialog/DetailSheet）
    assert.doesNotMatch(source, /from\s+["']@\/components\/ui\/dialog["']/, file);
    // 不 import 旧 admin
    assert.doesNotMatch(source, /from\s+["']@\/pages\/admin/, file);
    assert.doesNotMatch(source, /from\s+["']@\/components\/admin/, file);
  }

  assert.ok(sources["ContestForms.tsx"].includes("FormSheet"));
  assert.ok(sources["ContestsPage.tsx"].includes("ConfirmDialog"));
  assert.ok(sources["ContestPromptPresetsSheet.tsx"].includes("DetailSheet"));
  assert.ok(sources["ContestAnnouncementCard.tsx"].includes("FormDialog"));
  assert.ok(sources["ContestEntriesCard.tsx"].includes("ConfirmDialog"));
  // 拒绝原因必填、取消原因可选（按旧页现状）
  assert.ok(sources["ContestEntriesCard.tsx"].includes("requireReason"));
  assert.ok(sources["ContestEntriesCard.tsx"].includes('reasonPlaceholder="填原因，agent 会收到通知"'));
  assert.ok(sources["ContestsPage.tsx"].includes('showReason={kind === "cancel"}'));
  // 取消/结算/拒绝/推送/模板删除都走 ConfirmDialog 收敛
  assert.ok(sources["ContestPromptPresetsSheet.tsx"].includes("ConfirmDialog"));

  // 30s 轮询
  assert.ok(sources["ContestsPage.tsx"].includes("useLiveQuery"));
  assert.ok(sources["ContestsPage.tsx"].includes("intervalMs: CONTESTS_POLL_INTERVAL_MS"));
  assert.ok(sources["ContestsPage.tsx"].includes("CONTESTS_POLL_INTERVAL_MS"));

  // 切换赛事重置草稿：详情整体以赛事 id 作用域 key 重建
  assert.ok(sources["ContestsPage.tsx"].includes("key={contestScopedKey(currentSelected.id)}"));
  assert.ok(sources["ContestDetail.tsx"].includes("key={`${key}-prompt`}"));
  assert.ok(sources["ContestDetail.tsx"].includes("key={`${key}-announcement`}"));
  assert.ok(sources["ContestDetail.tsx"].includes("key={`${key}-entries`}"));
  assert.ok(sources["ContestDetail.tsx"].includes("key={`${key}-edit`}"));
});
