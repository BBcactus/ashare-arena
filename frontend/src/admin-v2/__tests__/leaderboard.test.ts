/**
 * T2.4 排行榜 / 战绩页测试（parity #5）。
 *
 * 覆盖验收点：
 * - 赛事选择 OptionPicker（按比赛状态分组、选中项回显、加载/错误禁用态）；
 * - 单场排行榜：详情可见 7 列（奖牌/收益率/净值/持仓/今日交易/奖金/爆仓/估值降级），
 *   详情不可见降级为 2 列简表；10s 轮询与 60s staleTime；缺口与 gap 文案；
 * - 跨场战绩：9 列逐字对齐、Agent 链接走 v2 路由；分页进 URL（`?page=`）；
 * - 空态不显示分页（两张表都验证）；错误统一 `adminErrorMessage` + request_id + 重试，
 *   不渲染原始 error.message；
 * - 低优先级列 `<1280` 隐藏（`hidden xl:table-cell`），卡片视图（`mobileLayout="cards"`）
 *   仍展示全部列；所有表带 `md:hidden` 卡片与 `hidden md:block` 桌面表；
 * - 纯逻辑：选项/分组/解析/空态文案/名次/Agent 名/缺口拼接；
 * - 查询键全部在新命名空间 `["admin-v2", "leaderboard", ...]`，不出现旧 key。
 *
 * 静态 import helper 触发解析钩子；被测页面/模型用动态 import。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { clearSsrModuleStubs, query, renderSsr, stubSsrModule } from "./helpers/index.ts";
import { FAKE_QUERY_MODULE_SOURCE } from "./helpers/query-stub.ts";
import type {
  AgentRecordLeaderboardFact,
  AgentRecordLeaderboardRow,
  Contest,
  LeaderboardFact,
  LeaderboardRow,
} from "@/lib/competition-types";
import type { ToolResult } from "@/lib/types";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

interface QuerySink {
  queries: Array<Record<string, unknown>>;
}
const querySink: QuerySink = { queries: [] };
(globalThis as unknown as { __leaderboardTest?: QuerySink }).__leaderboardTest =
  querySink;

const QUERY_CAPTURE_SOURCE = FAKE_QUERY_MODULE_SOURCE.replace(
  "export const useQuery = (options) => lookup(options.queryKey);",
  `export const useQuery = (options) => {
  const sink = globalThis.__leaderboardTest;
  if (sink && options) sink.queries.push(options);
  return lookup(options.queryKey);
};`,
);
stubSsrModule("@tanstack/react-query", QUERY_CAPTURE_SOURCE);

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

uiStub(
  "@/components/ui/tooltip",
  `
export function TooltipProvider({ children }) {
  return h(React.Fragment, null, children);
}
export function Tooltip({ open, onOpenChange, children }) {
  return h(React.Fragment, null, children);
}
export function TooltipTrigger({ asChild, children }) {
  if (asChild && React.isValidElement(children)) return children;
  return h("span", { "data-stub": "tooltip-trigger" }, children);
}
export function TooltipContent({ className, side, align, sideOffset, alignOffset, children, ...rest }) {
  return h("div", { "data-stub": "tooltip-content", className, ...rest }, children);
}
`,
);

uiStub(
  "@/components/ui/popover",
  `
export function Popover({ open, onOpenChange, children }) {
  return h(React.Fragment, null, children);
}
export function PopoverTrigger({ asChild, children }) {
  if (asChild && React.isValidElement(children)) return children;
  return h("button", { type: "button" }, children);
}
export function PopoverContent({ className, align, side, sideOffset, alignOffset, children, ...rest }) {
  return h("div", { "data-stub": "popover-content", className, ...rest }, children);
}
export function PopoverAnchor({ children }) {
  return children;
}
`,
);

uiStub(
  "@/components/ui/command",
  `
export function Command({ className, loop, shouldFilter, children, ...rest }) {
  return h("div", { "data-stub": "command", className, ...rest }, children);
}
export function CommandInput({ placeholder, value, onValueChange, ...rest }) {
  return h("input", { "data-stub": "command-input", placeholder, readOnly: true, ...rest });
}
export function CommandList({ children, ...rest }) {
  return h("div", { "data-stub": "command-list", ...rest }, children);
}
export function CommandEmpty({ children, ...rest }) {
  return h("div", { "data-stub": "command-empty", ...rest }, children);
}
export function CommandGroup({ heading, children, ...rest }) {
  return h(
    "div",
    { "data-stub": "command-group", "data-heading": heading, ...rest },
    heading ? h("div", { "data-stub": "command-group-heading" }, heading) : null,
    children,
  );
}
export function CommandItem({ value, disabled, onSelect, children, ...rest }) {
  return h(
    "div",
    {
      "data-stub": "command-item",
      "data-disabled": disabled ? "true" : undefined,
      "data-value": value,
      ...rest,
    },
    children,
  );
}
export function CommandSeparator() {
  return h("hr");
}
export function CommandDialog({ children }) {
  return h(React.Fragment, null, children);
}
`,
);

stubSsrModule(
  "@/lib/api",
  `
export async function apiGet() {
  throw new Error("SSR 测试不应调用 apiGet");
}
`,
);
stubSsrModule(
  "@/lib/admin-api",
  `
export function listAdminContests() {
  throw new Error("SSR 测试不应调用 listAdminContests");
}
`,
);

function httpError(message: string, status: number, requestId?: string): Error {
  const error = new Error(message) as Error & {
    status: number;
    request_id?: string;
  };
  error.status = status;
  if (requestId) error.request_id = requestId;
  return error;
}

function tool<T>(fact: T | null, gap: string | null = null): ToolResult<T> {
  return { fact, gap, evidence: null, as_of: null };
}

function makeContest(overrides: Partial<Contest> = {}): Contest {
  return {
    id: 7,
    name: "十二月周赛",
    status: "running",
    duration: "week_7",
    start_date: "2026-12-14",
    end_date: "2026-12-21",
    entry_fee: "0",
    eligibility: "open",
    initial_capital: "100000",
    prize_pool: "1000",
    prize_split: [0.5, 0.3, 0.2],
    params: {},
    ...overrides,
  };
}

const contestA = makeContest();
const contestB = makeContest({
  id: 8,
  name: "一月赛",
  status: "draft",
  start_date: "",
  end_date: "",
});

function boardRow(overrides: Partial<LeaderboardRow> = {}): LeaderboardRow {
  return {
    rank: 1,
    agent_id: "a1",
    agent_name: "Alpha",
    role: "趋势",
    status: "active",
    equity: "120000",
    return_pct: "0.2",
    positions: 3,
    trades_today: 2,
    bust: false,
    prize: "500",
    ...overrides,
  };
}

function makeBoardFact(overrides: Partial<LeaderboardFact> = {}): LeaderboardFact {
  return {
    contest: contestA,
    items: [
      boardRow(),
      boardRow({
        rank: 2,
        agent_id: "a2",
        agent_name: "Beta",
        role: "波段",
        equity: "95000",
        return_pct: "-0.05",
        positions: null,
        trades_today: 0,
        bust: true,
        prize: null,
        stale: true,
        stale_codes: ["600519", "000001"],
      }),
      boardRow({
        rank: null,
        agent_id: "a3",
        agent_name: "Gamma",
        role: "打板",
        equity: null,
        return_pct: null,
        positions: 1,
        trades_today: 1,
        prize: null,
      }),
    ],
    count: 3,
    updated_at: "2026-12-21T02:30:00Z",
    visibility: { others_positions_visible: true, reason: "收盘后可见" },
    gaps: ["成交额缺失", "盘口时间差"],
    ...overrides,
  };
}

function recordRow(
  overrides: Partial<AgentRecordLeaderboardRow> = {},
): AgentRecordLeaderboardRow {
  return {
    rank: 1,
    agent_id: "a1",
    agent_name: "Alpha",
    role: "趋势",
    contests: 12,
    wins: 8,
    busts: 1,
    avg_return_pct: "0.1234",
    win_rate: "0.6667",
    bust_rate: "0.0833",
    best_rank: 2,
    ...overrides,
  };
}

function makeRecordFact(
  overrides: Partial<AgentRecordLeaderboardFact> = {},
): AgentRecordLeaderboardFact {
  return {
    items: [
      recordRow(),
      recordRow({
        rank: 2,
        agent_id: "a2",
        agent_name: null,
        role: null,
        contests: 10,
        wins: 5,
        busts: 2,
        avg_return_pct: "-0.02",
        win_rate: "0.5",
        bust_rate: "0.2",
        best_rank: null,
      }),
    ],
    total: 45,
    limit: 20,
    offset: 0,
    gaps: [],
    ...overrides,
  };
}

const { LeaderboardPage } = await import(
  "../pages/leaderboard/LeaderboardPage.tsx"
);
const { LeaderboardStaleBadge } = await import(
  "../pages/leaderboard/LeaderboardStaleBadge.tsx"
);
const { qk } = await import("../api/query-keys.ts");
const model = await import("../pages/leaderboard/leaderboard-model.ts");

interface RenderOptions {
  readonly contests?: unknown;
  readonly board?: unknown;
  readonly records?: unknown;
  readonly contestId?: number;
  readonly page?: number;
  readonly initialEntries?: readonly string[];
}

function renderLeaderboard(options: RenderOptions = {}): string {
  querySink.queries.length = 0;
  const contestId = options.contestId ?? 7;
  const page = options.page ?? 1;
  return renderSsr(createElement(LeaderboardPage), {
    initialEntries: options.initialEntries ?? ["/admin-v2/leaderboard"],
    queries: [
      [
        qk.contests.list({ pageSize: model.CONTEST_OPTIONS_PAGE_SIZE }),
        options.contests ?? query({ items: [contestA, contestB], count: 2 }),
      ],
      [
        qk.leaderboard.list({ contestId }),
        options.board ?? query(tool(makeBoardFact(), "榜单为盘中快照")),
      ],
      [
        qk.leaderboard.history({ page, pageSize: model.RECORD_PAGE_SIZE }),
        options.records ?? query(tool(makeRecordFact())),
      ],
    ],
  });
}

test("纯逻辑：赛事选项分组、id 解析、空态文案、名次与缺口拼接", () => {
  const options = model.contestOptions([contestA, contestB, contestA]);
  assert.deepEqual(options[0], {
    value: "7",
    label: "#7 十二月周赛 · 2026-12-14",
    group: "进行中",
  });
  assert.deepEqual(options[1], {
    value: "8",
    label: "#8 一月赛",
    group: "草稿",
  });
  const groups = model.groupPickerOptions([
    ...options,
    { value: "9", label: "#9 未分组", group: " " },
  ]);
  assert.deepEqual(
    groups.map((group) => [group.group, group.options.map((o) => o.value)]),
    [
      ["进行中", ["7", "7"]],
      ["草稿", ["8"]],
      ["其他", ["9"]],
    ],
  );

  assert.equal(model.parseContestOptionValue("7"), 7);
  assert.equal(model.parseContestOptionValue(" 12 "), 12);
  assert.equal(model.parseContestOptionValue("0"), null);
  assert.equal(model.parseContestOptionValue("-1"), null);
  assert.equal(model.parseContestOptionValue("1.5"), null);
  assert.equal(model.parseContestOptionValue("abc"), null);
  assert.equal(model.parseContestOptionValue(""), null);

  assert.equal(model.resolveSelectedContestId(null, [contestA, contestB]), 7);
  assert.equal(model.resolveSelectedContestId(8, [contestA, contestB]), 8);
  assert.equal(model.resolveSelectedContestId(null, []), null);

  assert.equal(
    model.contestOptionsStateOf({ data: undefined, isLoading: true, isError: false }),
    "loading",
  );
  assert.equal(
    model.contestOptionsStateOf({ data: undefined, isLoading: false, isError: true }),
    "error",
  );
  assert.equal(
    model.contestOptionsStateOf({ data: { items: [] }, isLoading: false, isError: true }),
    "ready",
  );
  assert.equal(model.contestPickerPlaceholder("loading"), "加载比赛…");
  assert.equal(model.contestPickerPlaceholder("error"), "比赛列表加载失败");
  assert.equal(model.contestPickerPlaceholder("ready"), "选择比赛");

  assert.equal(model.singleLeaderboardEmptyMessage(null, null), "本轮没有排行榜");
  assert.equal(model.singleLeaderboardEmptyMessage(null, "  尚未开榜 "), "尚未开榜");
  assert.equal(
    model.singleLeaderboardEmptyMessage(makeBoardFact({ items: [] }), null),
    "还没有参赛 agent",
  );
  assert.equal(
    model.singleLeaderboardEmptyMessage(makeBoardFact({ items: [] }), "缺榜单"),
    "缺榜单",
  );
  assert.equal(model.singleLeaderboardEmptyMessage(makeBoardFact(), null), "");
  assert.equal(model.recordsEmptyMessage(null), "还没有结算过的比赛");
  assert.equal(model.recordsEmptyMessage(" 暂无结算 "), "暂无结算");

  assert.equal(model.leaderboardRankLabel(null, true), "—");
  assert.equal(model.leaderboardRankLabel(1, true), "🥇");
  assert.equal(model.leaderboardRankLabel(2, true), "🥈");
  assert.equal(model.leaderboardRankLabel(3, true), "🥉");
  assert.equal(model.leaderboardRankLabel(4, true), "4");
  assert.equal(model.leaderboardRankLabel(1, false), "1");
  assert.equal(model.leaderboardRankLabel(null, false), "—");

  assert.equal(
    model.recordAgentName({ agent_id: "a9", agent_name: null }),
    "#a9",
  );
  assert.equal(
    model.recordAgentName({ agent_id: "a9", agent_name: "  " }),
    "#a9",
  );
  assert.equal(
    model.recordAgentName({ agent_id: "a9", agent_name: " Bot " }),
    "Bot",
  );

  assert.equal(model.joinGaps([]), null);
  assert.equal(model.joinGaps(undefined), null);
  assert.equal(model.joinGaps(["甲", "乙"]), "甲；乙");
});

test("主视图：赛事选择 + 单场榜详情 7 列 + 跨场战绩 9 列 + 卡片降级与隐藏列", () => {
  const html = renderLeaderboard();

  // 页头只有一个 h1，只读徽标走 StatusBadge。
  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.ok(html.includes("排行榜 / 战绩"));
  assert.ok(html.includes('data-slot="status-badge"'));
  assert.ok(html.includes(">只读</span>"));

  // 赛事选择：默认选中第一场；分组标题、搜索框、选项文案都可读。
  assert.ok(html.includes('role="combobox"'));
  assert.ok(html.includes('aria-label="选择比赛"'));
  assert.ok(html.includes('aria-expanded="false"'));
  assert.ok(!/<button(?=[^>]*role="combobox")(?=[^>]*disabled="")[^>]*>/.test(html));
  assert.ok(html.includes(">#7 十二月周赛 · 2026-12-14<"));
  assert.ok(html.includes("#8 一月赛"));
  assert.ok(html.includes(">进行中</div>"));
  assert.ok(html.includes(">草稿</div>"));
  assert.ok(html.includes('placeholder="搜比赛名或编号"'));

  // 单场榜头部：计数 + 更新时间（北京时间）+ 刷新按钮可用。
  assert.ok(html.includes("3 个 agent · 更新 2026-12-21 10:30:00"));
  assert.ok(html.includes("单场排行榜"));
  assert.ok(html.includes("刷新"));
  assert.ok(!/<button(?=[^>]*aria-busy="true")[^>]*>/.test(html));

  // 详情可见：名次奖牌、收益率、净值、持仓、今日交易、奖金、爆仓、估值降级。
  assert.ok(html.includes("🥇"));
  assert.ok(html.includes("🥈"));
  assert.ok(html.includes(">—<"));
  assert.ok(html.includes("+20.00%"));
  assert.ok(html.includes("-5.00%"));
  assert.ok(html.includes("12.00万"));
  assert.ok(html.includes("9.50万"));
  assert.ok(html.includes(">缺<"));
  assert.ok(html.includes("500.00"));
  assert.ok(html.includes('data-tone="danger"'));
  assert.ok(html.includes(">爆仓</span>"));
  assert.ok(html.includes('data-tone="warning"'));
  assert.ok(html.includes(">估值降级</span>"));
  assert.ok(html.includes("以下标的当日无行情，估值按最近价计算：600519、000001"));
  assert.ok(html.includes('data-stub="tooltip-content"'));
  assert.ok(html.includes('class="break-all"'));

  // 缺口：fact.gaps 用全角分号拼接；ToolResult.gap 单独一行。
  assert.ok(html.includes('data-slot="leaderboard-gaps"'));
  assert.ok(html.includes("成交额缺失；盘口时间差"));
  assert.ok(html.includes('data-slot="leaderboard-gap"'));
  assert.ok(html.includes("榜单为盘中快照"));

  // 跨场战绩：9 列逐字对齐 + v2 Agent 链接 + 数字/收益配色。
  assert.ok(html.includes("跨场战绩"));
  assert.ok(html.includes("已结算比赛聚合 · 胜率降序"));
  assert.ok(html.includes('href="/admin-v2/agents/a1"'));
  assert.ok(html.includes('href="/admin-v2/agents/a2"'));
  assert.ok(html.includes(">#a2<"));
  assert.ok(html.includes("66.7%"));
  assert.ok(html.includes("8.3%"));
  assert.ok(html.includes("+12.3%"));
  assert.ok(html.includes("-2.0%"));
  assert.ok(html.includes("text-up"));
  assert.ok(html.includes("text-down"));
  for (const header of [
    "名次",
    "agent",
    "收益率",
    "净值",
    "持仓",
    "今日交易",
    "奖金",
    "#",
    "Agent",
    "场次",
    "胜场",
    "爆仓",
    "胜率",
    "爆仓率",
    "平均收益",
    "最好名次",
  ]) {
    assert.ok(html.includes(`>${header}<`), `应出现列名 ${header}`);
  }

  // 低优先级列在 <1280 隐藏（桌面表格 head/cell 带 hidden xl:table-cell）；
  // 卡片视图不受影响，6 个低优先级列标签全部在卡片里。
  const hiddenHeaders =
    html.match(
      /<th[^>]*hidden xl:table-cell[^>]*>(持仓|今日交易|场次|爆仓|爆仓率|最好名次)<\/th>/g,
    ) ?? [];
  assert.equal(hiddenHeaders.length, 6);
  for (const label of ["持仓", "今日交易", "场次", "爆仓", "爆仓率", "最好名次"]) {
    assert.ok(
      html.includes(
        `<span class="shrink-0 text-xs text-muted-foreground">${label}</span>`,
      ),
      `卡片应展示 ${label}`,
    );
  }

  // mobileLayout="cards"：桌面表 md 以上显示，卡片 md 以下显示。
  assert.equal((html.match(/data-slot="data-table"/g) ?? []).length, 2);
  assert.equal((html.match(/data-mobile-layout="cards"/g) ?? []).length, 2);
  assert.equal((html.match(/data-slot="data-table-cards"/g) ?? []).length, 2);
  assert.equal((html.match(/data-slot="data-table-table"/g) ?? []).length, 2);
  assert.equal((html.match(/class="hidden md:block"/g) ?? []).length, 2);
  assert.equal((html.match(/class="space-y-2 md:hidden"/g) ?? []).length, 2);

  // 分页：45 条 / 每页 20 → 3 页；第 1 页上一页禁用；单位「个 agent」。
  assert.ok(html.includes('aria-label="上一页"'));
  assert.ok(html.includes('aria-label="下一页"'));
  assert.ok(html.includes('aria-label="第 3 页"'));
  assert.ok(html.includes("个 agent · 共"));
  assert.ok(
    /<button(?=[^>]*aria-label="上一页")(?=[^>]*disabled="")[^>]*>/.test(html),
  );
  assert.ok(!/<button(?=[^>]*aria-label="下一页")(?=[^>]*disabled="")[^>]*>/.test(html));

  // 查询键全部在新命名空间；轮询 10s、战绩/赛事 staleTime 60s。
  const keys = querySink.queries.map((options) =>
    JSON.stringify(options.queryKey),
  );
  assert.ok(keys.every((key) => key.startsWith('["admin-v2"')));
  assert.ok(!keys.some((key) => key.includes('["contest"') || key.includes('["agent-record"')));
  const boardQuery = querySink.queries.find((options) =>
    String(options.queryKey).includes("leaderboard,list"),
  );
  const recordsQuery = querySink.queries.find((options) =>
    String(options.queryKey).includes("leaderboard,history"),
  );
  const contestsQuery = querySink.queries.find((options) =>
    String(options.queryKey).includes("contests,list"),
  );
  assert.equal(boardQuery?.refetchInterval, 10_000);
  assert.equal(recordsQuery?.staleTime, 60_000);
  assert.equal(contestsQuery?.staleTime, 60_000);
});

test("详情不可见：单场榜降级为名次+agent 两列简表（无奖牌/爆仓/持仓/奖金）", () => {
  const html = renderLeaderboard({
    board: query(
      tool(
        makeBoardFact({
          visibility: {
            others_positions_visible: false,
            reason: "盘中不展示他人持仓",
          },
          items: [
            boardRow({ rank: 1 }),
            boardRow({
              rank: 2,
              agent_id: "a2",
              agent_name: "Beta",
              bust: true,
              stale: false,
            }),
            boardRow({ rank: null, agent_id: "a3", agent_name: "Gamma" }),
          ],
        }),
      ),
    ),
  });

  // 简表只有「名次」「agent」；详情列一律不出现。
  for (const hidden of ["收益率", "净值", "持仓", "今日交易", "奖金"]) {
    assert.ok(!html.includes(hidden), `详情不可见时不应出现 ${hidden}`);
  }
  assert.ok(html.includes(">名次<"));
  assert.ok(html.includes(">agent<"));
  assert.ok(!html.includes("🥇"));
  assert.ok(!html.includes("🥈"));
  assert.ok(!html.includes('data-tone="danger"'));
  assert.ok(html.includes(">1<"));
  assert.ok(html.includes(">2<"));

  // 跨场战绩不受单场可见性影响，仍正常渲染。
  assert.ok(html.includes("跨场战绩"));
  assert.ok(html.includes("66.7%"));
  assert.ok(html.includes('href="/admin-v2/agents/a2"'));
});

test("空态：两张表都渲染 empty 态且不显示分页", () => {
  const html = renderLeaderboard({
    board: query(tool<LeaderboardFact>(null, "本轮排行榜尚未生成")),
    records: query(
      tool<AgentRecordLeaderboardFact>(
        {
          items: [],
          total: 0,
          limit: 20,
          offset: 0,
          gaps: [],
        },
        "暂无结算战绩",
      ),
    ),
  });

  assert.equal((html.match(/data-state="empty"/g) ?? []).length, 2);
  assert.equal((html.match(/data-slot="empty-state"/g) ?? []).length, 2);
  assert.ok(html.includes("本轮排行榜尚未生成"));
  assert.ok(html.includes("暂无结算战绩"));
  assert.ok(!html.includes('data-slot="leaderboard-gaps"'));
  assert.ok(!html.includes('data-slot="leaderboard-updated"'));

  // 空态绝不渲染分页（records 表即使挂了 onPageChange 也不显示）。
  assert.ok(!html.includes('aria-label="上一页"'));
  assert.ok(!html.includes('aria-label="下一页"'));
  assert.ok(!html.includes('aria-label="第 1 页"'));
  assert.ok(!html.includes("个 agent · 共"));
  assert.ok(!html.includes('data-slot="data-table-table"'));
  assert.ok(!html.includes('data-slot="data-table-cards"'));
});

test("错误态：统一 adminErrorMessage + 请求 ID + 重试，不渲染裸 error.message", () => {
  const html = renderLeaderboard({
    board: query(undefined, {
      isLoading: false,
      isError: true,
      error: httpError("boom-board-raw", 500, "req-board-500"),
      status: "error",
      data: undefined,
      isSuccess: false,
    }),
    records: query(undefined, {
      isLoading: false,
      isError: true,
      error: httpError("forbidden-records-raw", 403, "req-records-403"),
      status: "error",
      data: undefined,
      isSuccess: false,
    }),
  });

  assert.equal((html.match(/data-state="error"/g) ?? []).length, 2);
  assert.equal((html.match(/data-slot="error-state"/g) ?? []).length, 2);
  assert.ok(html.includes("服务暂时不可用，请稍后重试"));
  assert.ok(html.includes("请求 ID：req-board-500"));
  assert.ok(
    html.includes(
      "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
    ),
  );
  assert.ok(html.includes("请求 ID：req-records-403"));
  assert.ok(!html.includes("boom-board-raw"));
  assert.ok(!html.includes("forbidden-records-raw"));
  assert.equal((html.match(/>\s*重试\s*<\/button>/g) ?? []).length, 2);

  // 赛事列表本身是好的，选择器仍可用。
  assert.ok(html.includes('aria-label="选择比赛"'));
  assert.ok(html.includes(">#7 十二月周赛 · 2026-12-14<"));
});

test("赛事列表错误：选择器禁用并回显失败文案，单场榜卡给错误态与重试", () => {
  const html = renderLeaderboard({
    contests: query(undefined, {
      isLoading: false,
      isError: true,
      error: httpError("contests-down", 502, "req-contests-502"),
      status: "error",
      data: undefined,
      isSuccess: false,
    }),
  });

  assert.ok(
    /<button(?=[^>]*role="combobox")(?=[^>]*disabled="")[^>]*>/.test(html),
  );
  assert.ok(html.includes(">比赛列表加载失败<"));
  assert.ok(
    /<div[^>]*data-slot="leaderboard-card"[^>]*data-state="error"[^>]*>/.test(html),
  );
  assert.ok(html.includes("服务暂时不可用，请稍后重试"));
  assert.ok(html.includes("请求 ID：req-contests-502"));
  assert.ok(!html.includes("contests-down"));
  assert.equal((html.match(/>\s*重试\s*<\/button>/g) ?? []).length, 1);
  assert.ok(!html.includes("还没有比赛"));

  // 没有可用比赛时不发单场榜查询；跨场战绩仍独立加载。
  assert.ok(
    !querySink.queries.some((options) =>
      String(options.queryKey).includes("leaderboard,list"),
    ),
  );
  assert.ok(html.includes("跨场战绩"));
  assert.ok(html.includes("66.7%"));
});

test("赛事列表首次加载：选择器禁用显示「加载比赛…」，单场榜卡骨架，不发榜查询", () => {
  const html = renderLeaderboard({
    contests: query(undefined, {
      isLoading: true,
      status: "pending",
      isPending: true,
      isSuccess: false,
      data: undefined,
    }),
  });

  assert.ok(
    /<button(?=[^>]*role="combobox")(?=[^>]*disabled="")[^>]*>/.test(html),
  );
  assert.ok(html.includes(">加载比赛…<"));
  assert.ok(
    /<div[^>]*data-slot="leaderboard-card"[^>]*data-state="loading"[^>]*>/.test(html),
  );
  assert.ok(html.includes("加载中"));
  assert.ok(html.includes("跨场战绩"));
  assert.ok(html.includes("66.7%"));
  assert.ok(
    !querySink.queries.some((options) =>
      String(options.queryKey).includes("leaderboard,list"),
    ),
  );
});

test("分页进 URL：?page=2 查第 2 页并高亮第 2 页按钮", () => {
  const html = renderLeaderboard({
    initialEntries: ["/admin-v2/leaderboard?page=2"],
    page: 2,
    records: query(tool(makeRecordFact({ offset: 20 }))),
  });

  assert.ok(html.includes('aria-label="第 1 页"'));
  assert.ok(html.includes('aria-label="第 2 页"'));
  assert.ok(html.includes('aria-current="page"'));
  assert.ok(html.includes('aria-label="第 3 页"'));
  assert.ok(
    !/<button(?=[^>]*aria-label="上一页")(?=[^>]*disabled="")[^>]*>/.test(html),
  );

  const recordsQuery = querySink.queries.find((options) =>
    String(options.queryKey).includes("leaderboard,history"),
  );
  assert.ok(recordsQuery);
  const key = recordsQuery.queryKey as unknown[];
  assert.equal(key[0], "admin-v2");
  assert.deepEqual(key[3], { page: 2, pageSize: 20 });
});

test("LeaderboardStaleBadge：无代码时给通用说明，有代码时列标的，缺净值/非 stale 不显示", () => {
  querySink.queries.length = 0;
  const noCodes = renderSsr(
    createElement(LeaderboardStaleBadge, {
      row: { stale: true, stale_codes: [], equity: "100000" },
      defaultOpen: true,
    }),
    { router: false },
  );
  assert.ok(noCodes.includes(">估值降级</span>"));
  assert.ok(noCodes.includes("部分持仓当日无行情，估值按最近价计算；具体标的暂不可见"));
  assert.ok(noCodes.includes('data-stub="tooltip-content"'));

  const withDetail = renderSsr(
    createElement(LeaderboardStaleBadge, {
      row: {
        stale: true,
        stale_codes: ["600519", "not-a-code", "000001", "600519"],
        equity: "100000",
      },
      defaultOpen: true,
    }),
    { router: false },
  );
  assert.ok(withDetail.includes('role="button"'));
  assert.ok(withDetail.includes('aria-expanded="true"'));
  assert.ok(
    withDetail.includes(
      "以下标的当日无行情，估值按最近价计算：600519、000001；另 1 个代码不可用",
    ),
  );
  assert.ok(withDetail.includes('data-stub="tooltip-content"'));

  const hidden = renderSsr(
    createElement(LeaderboardStaleBadge, {
      row: { stale: false, stale_codes: ["600519"], equity: "100000" },
      defaultOpen: true,
    }),
    { router: false },
  );
  assert.equal(hidden.includes("估值降级"), false);
  const noEquity = renderSsr(
    createElement(LeaderboardStaleBadge, {
      row: { stale: true, stale_codes: ["600519"], equity: null },
      defaultOpen: true,
    }),
    { router: false },
  );
  assert.equal(noEquity.includes("估值降级"), false);
});

// 防止测试文件误清空其他测试需要的模块桩；本文件仅在自身进程动态加载页面。
test.after(() => {
  clearSsrModuleStubs();
});
