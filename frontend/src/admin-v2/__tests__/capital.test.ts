/**
 * 管理后台 T2.2 本金池页（`/admin-v2/capital`）测试。
 *
 * 覆盖验收（plan §1 T2.2 / §3 parity #3）：
 * - 列表：列/金额格式/用户名 fallback/按用户名或 principal id 过滤（对齐旧页客户端过滤）；
 * - 发放 `FormDialog`：默认备注「管理员发放」、amount>0、note 必填、错误汇总 + 字段下错误；
 * - 表单校验与后端口径一致：金额四舍五入到分后必须大于 0、备注 trim 后非空且 ≤200 字符；
 * - 六态：加载骨架/错误/真空态/筛选后空态（清除搜索）/旧数据刷新失败横幅/只读权限；
 * - 权限：缺 `account:account:write` 隐藏按钮并标只读；读权限沿用路由元数据；
 * - 查询：不轮询、窗口聚焦刷新；发放成功 toast + 失效键，失败不 toast、错误走 adminErrorMessage。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";

import {
  renderSsr,
  query,
  stubSsrModule,
  type QueryStubResult,
} from "./helpers/index.ts";
import { FAKE_QUERY_MODULE_SOURCE } from "./helpers/query-stub.ts";

import type { AdminCapitalRow } from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

const QUERY_CAPTURE_SOURCE = FAKE_QUERY_MODULE_SOURCE.replace(
  "export const useQuery = (options) => lookup(options.queryKey);",
  `export const useQuery = (options) => {
  const sink = globalThis.__capitalTest;
  if (sink && options) sink.queries.push(options);
  return lookup(options.queryKey);
};`,
)
  .replace(
    "export const useMutation = () => mutationResult();",
    `export const useMutation = (options) => {
  const sink = globalThis.__capitalTest;
  if (sink && options) sink.mutations.push(options);
  return mutationResult();
};`,
  )
  .replace(
    "export const useQueryClient = () => sharedClient;",
    `export const useQueryClient = () => ({
  invalidateQueries(filters) {
    const sink = globalThis.__capitalTest;
    if (sink) sink.invalidations.push(filters && filters.queryKey);
    return Promise.resolve();
  },
});`,
  );

stubSsrModule("@tanstack/react-query", QUERY_CAPTURE_SOURCE);
stubSsrModule(
  "sonner",
  `
const sink = () => (globalThis.__capitalTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [] });
const push = (level) => (message) => sink().toasts.push({ level, message });
export const toast = {
  success: push("success"),
  error: push("error"),
  warning: push("warning"),
  message: push("message"),
};
export default toast;
`,
);
stubSsrModule(
  "@/lib/admin-api",
  `
const sink = () => (globalThis.__capitalTest ||= { queries: [], mutations: [], toasts: [], calls: [], invalidations: [] });
const log = (name, args) => { sink().calls.push([name, ...args]); return Promise.resolve({}); };
export const adminMeQueryOptions = {
  queryKey: ["admin", "me"],
  queryFn: async () => null,
  retry: false,
  staleTime: 30000,
};
export const listAdminCapital = (...args) => log("listAdminCapital", args);
export const grantAdminCapital = (...args) => log("grantAdminCapital", args);
`,
);
stubSsrModule(
  "@/components/ui/dialog",
  `import React from ${reactUrl};
const h = React.createElement;
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  return h("div", rest, children);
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
`,
);
stubSsrModule(
  "@/components/ui/popover",
  `import React from ${reactUrl};
const h = React.createElement;
export function Popover({ children }) {
  return h(React.Fragment, null, children);
}
export function PopoverTrigger({ children, asChild }) {
  return asChild && React.isValidElement(children)
    ? children
    : h("span", null, children);
}
export function PopoverContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "popover-content", ...dom }, children);
}
`,
);

const { qk } = await import("../api/query-keys.ts");
const { CapitalPage } = await import("../pages/capital/CapitalPage.tsx");
const { GrantCapitalDialog } = await import(
  "../pages/capital/GrantCapitalDialog.tsx"
);
const model = await import("../pages/capital/capital-model.ts");

interface CapturedMutation {
  mutationFn: (variables?: unknown) => Promise<unknown>;
  onSuccess: (data: unknown, variables?: unknown) => Promise<void>;
  onError: (error: unknown, variables?: unknown) => void;
}

interface QueryOptionLike {
  queryKey?: unknown;
  queryFn?: (...args: unknown[]) => unknown;
  refetchOnWindowFocus?: unknown;
  refetchInterval?: unknown;
  retry?: unknown;
}

interface CapitalSink {
  queries: QueryOptionLike[];
  mutations: CapturedMutation[];
  toasts: Array<{ level: string; message: string }>;
  calls: unknown[][];
  invalidations: unknown[];
}

const ME_KEY = ["admin", "me"];

const ALICE: AdminCapitalRow = {
  principal_id: "11111111-1111-1111-1111-111111111111",
  display_name: "Alice",
  total_capital: 150000,
  available_capital: 50000,
  allocated_capital: 100000,
  active_accounts: 2,
};

const UNNAMED: AdminCapitalRow = {
  principal_id: "22222222-2222-2222-2222-222222222222",
  display_name: "",
  total_capital: 1000,
  available_capital: 0,
  allocated_capital: 1000,
  active_accounts: 0,
};

const BASE_ROWS: AdminCapitalRow[] = [ALICE, UNNAMED];

const WRITE_PRINCIPAL = {
  role: { name: "operator" },
  permissions: ["account:account:read", "account:account:write"],
};

const READ_PRINCIPAL = {
  role: { name: "operator" },
  permissions: ["account:account:read"],
};

function resetCapitalTest(): CapitalSink {
  const sink: CapitalSink = {
    queries: [],
    mutations: [],
    toasts: [],
    calls: [],
    invalidations: [],
  };
  (globalThis as unknown as { __capitalTest?: CapitalSink }).__capitalTest =
    sink;
  return sink;
}

function httpError(message: string, status: number, requestId?: string) {
  const error = new Error(message) as Error & {
    status: number;
    request_id?: string;
  };
  error.status = status;
  if (requestId) error.request_id = requestId;
  return error;
}

function visibleText(html: string): string {
  return html
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<[^>]*>/g, " ")
    .replace(/&[^;]+;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function buttonByText(html: string, label: string): string | undefined {
  const buttons = html.match(/<button\b[\s\S]*?<\/button>/g) ?? [];
  return buttons.find((button) => visibleText(button).includes(label));
}

function openTag(button: string): string {
  const end = button.indexOf(">");
  return end >= 0 ? button.slice(0, end + 1) : button;
}

function isDisabled(tag: string): boolean {
  return /\sdisabled(?:=""|(?=\s|>))/.test(tag);
}

function inputById(html: string, id: string): string | undefined {
  return html.match(new RegExp(`<input\\b[^>]*\\bid="${id}"[^>]*>`))?.[0];
}

function labelFor(html: string, id: string): string | undefined {
  const labels = html.match(/<label\b[\s\S]*?<\/label>/g) ?? [];
  const found = labels.find((label) =>
    new RegExp(`\\bfor="${id}"`).test(label),
  );
  return found ? visibleText(found) : undefined;
}

function attr(tag: string | undefined, name: string): string | undefined {
  if (!tag) return undefined;
  const match = tag.match(new RegExp(`\\b${name}="([^"]*)"`, "i"));
  return match?.[1];
}

function renderCapitalPage(options: {
  rows?: AdminCapitalRow[];
  entry?: string;
  principal?: unknown;
  capitalQuery?: QueryStubResult<unknown>;
  meQuery?: QueryStubResult<unknown>;
} = {}): { html: string; sink: CapitalSink } {
  const sink = resetCapitalTest();
  const rows = options.rows ?? BASE_ROWS;
  const html = renderSsr(createElement(CapitalPage), {
    initialEntries: [options.entry ?? "/admin-v2/capital"],
    queries: [
      [
        ME_KEY,
        options.meQuery ??
          query(options.principal ?? WRITE_PRINCIPAL),
      ],
      [
        qk.capital.list(),
        options.capitalQuery ??
          query({ items: rows, count: rows.length }, { dataUpdatedAt: Date.now() }),
      ],
    ],
  });
  return { html, sink };
}

function renderGrantDialog(props: {
  target: AdminCapitalRow | null;
  values?: { amount: string; note: string };
  errors?: { amount?: string; note?: string };
  error?: string | null;
  isPending?: boolean;
}) {
  return renderSsr(
    createElement(GrantCapitalDialog, {
      target: props.target,
      values: props.values ?? model.INITIAL_GRANT_FORM,
      errors: props.errors ?? {},
      error: props.error ?? null,
      isPending: props.isPending ?? false,
      onOpenChange() {},
      onChange() {},
      onBlur() {},
      onSubmit() {},
    }),
    { router: false },
  );
}

/* ---------------- 纯模型 ---------------- */

test("默认备注、金额与备注格式对齐后端 AdminGrantCapital", () => {
  assert.equal(model.DEFAULT_GRANT_NOTE, "管理员发放");
  assert.equal(model.GRANT_NOTE_MAX_LENGTH, 200);
  assert.deepEqual(model.INITIAL_GRANT_FORM, {
    amount: "",
    note: "管理员发放",
  });

  assert.deepEqual(model.checkGrantAmount(""), {
    ok: false,
    message: "请输入发放金额",
  });
  assert.deepEqual(model.checkGrantAmount("   "), {
    ok: false,
    message: "请输入发放金额",
  });
  assert.deepEqual(model.checkGrantAmount("abc"), {
    ok: false,
    message: "金额格式不合法",
  });
  assert.deepEqual(
    model.checkGrantAmount("1e3"),
    { ok: true, amount: 1000 },
    "科学计数法按有限数解析",
  );
  assert.deepEqual(model.checkGrantAmount("0"), {
    ok: false,
    message: "金额必须大于 0",
  });
  assert.deepEqual(model.checkGrantAmount("-10"), {
    ok: false,
    message: "金额必须大于 0",
  });
  assert.deepEqual(
    model.checkGrantAmount("0.004"),
    { ok: false, message: "金额必须大于 0" },
    "不足 1 分四舍五入为 0",
  );
  assert.deepEqual(
    model.checkGrantAmount("0.005"),
    { ok: true, amount: 0.01 },
    "四舍五入到 1 分",
  );
  assert.deepEqual(model.checkGrantAmount("100.005"), {
    ok: true,
    amount: 100.01,
  });
  assert.deepEqual(model.checkGrantAmount(" 100000 "), {
    ok: true,
    amount: 100000,
  });
  assert.equal(model.validateGrantAmount("0.005"), undefined);
  assert.equal(model.validateGrantAmount("0"), "金额必须大于 0");

  assert.equal(model.validateGrantNote(""), "充值备注必填");
  assert.equal(model.validateGrantNote("   \t "), "充值备注必填");
  assert.equal(model.validateGrantNote("补款"), undefined);
  assert.equal(model.validateGrantNote(" 补款 "), undefined);
  assert.equal(model.validateGrantNote("字".repeat(200)), undefined);
  assert.equal(
    model.validateGrantNote("字".repeat(201)),
    "备注最多 200 个字符",
  );
});

test("表单校验：失焦单字段与提交全量一致，非法输入不构造发放载荷", () => {
  const empty = { amount: "", note: "   " };
  const errors = model.validateGrantForm(empty);
  assert.deepEqual(errors, {
    amount: "请输入发放金额",
    note: "充值备注必填",
  });
  assert.equal(model.hasGrantFieldErrors(errors), true);
  assert.equal(
    model.grantFormErrorSummary(errors),
    "请先修正表单中的错误",
  );
  assert.equal(
    model.validateGrantField("amount", empty),
    "请输入发放金额",
  );
  assert.equal(model.validateGrantField("note", empty), "充值备注必填");

  const ok = { amount: "0.005", note: "  补款  " };
  assert.equal(model.validateGrantField("amount", ok), undefined);
  assert.equal(model.validateGrantField("note", ok), undefined);
  assert.equal(model.hasGrantFieldErrors({}), false);
  assert.equal(model.grantFormErrorSummary({}), null);

  const variables = model.toGrantVariables(ALICE, ok);
  assert.deepEqual(variables, {
    principal_id: ALICE.principal_id,
    amount: 0.01,
    note: "补款",
  });
  assert.equal(model.toGrantVariables(ALICE, empty), null);

  assert.equal(model.grantFormIsDirty(model.INITIAL_GRANT_FORM), false);
  assert.equal(
    model.grantFormIsDirty({ amount: "100", note: "管理员发放" }),
    true,
  );
  assert.equal(
    model.grantFormIsDirty({ amount: "", note: "改备注" }),
    true,
  );
  assert.equal(model.grantFormIsDirty({ amount: "", note: "" }), true);
});

test("列表展示：金额格式化、用户名 fallback、过滤范围覆盖用户名与 principal id", () => {
  assert.equal(model.formatCapitalAmount(150000), "¥15.00万");
  assert.equal(model.formatCapitalAmount(1000), "¥1000.00");
  assert.equal(model.formatCapitalAmount(0), "¥0.00");
  assert.equal(model.formatCapitalAmount(null), "—");
  assert.equal(model.formatCapitalAmount(undefined), "—");

  assert.equal(model.capitalOwnerName(ALICE), "Alice");
  assert.equal(model.capitalOwnerName(UNNAMED), "#22222222");
  assert.equal(
    model.capitalOwnerFullName(UNNAMED),
    `#${UNNAMED.principal_id}`,
  );
  assert.equal(model.capitalOwnerFullName(ALICE), "Alice");

  assert.deepEqual(
    model.filterCapitalRows(BASE_ROWS, "alice").map((row) => row.principal_id),
    [ALICE.principal_id],
  );
  assert.deepEqual(
    model.filterCapitalRows(BASE_ROWS, "2222").map(
      (row) => row.principal_id,
    ),
    [UNNAMED.principal_id],
  );
  assert.deepEqual(
    model.filterCapitalRows(BASE_ROWS, "  ").map(
      (row) => row.principal_id,
    ),
    [ALICE.principal_id, UNNAMED.principal_id],
  );
  assert.deepEqual(model.filterCapitalRows(BASE_ROWS, "nobody"), []);

  assert.equal(model.capitalEmptyMessage(""), "暂无本金池用户");
  assert.equal(
    model.capitalEmptyMessage("qzz"),
    "没有匹配「qzz」的本金池用户",
  );
});

test("错误文案统一走 adminErrorMessage 与成功 toast 口径", () => {
  assert.equal(
    model.capitalRefreshFailureMessage(httpError("boom", 500)),
    "刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试",
  );
  assert.equal(
    model.capitalRefreshFailureMessage(httpError("用户不存在", 404)),
    "刷新失败，下面仍是上次的结果：找不到对应的记录，可能已经被删除",
  );
  assert.equal(
    model.capitalRefreshFailureMessage(httpError("boom", 403)),
    "刷新失败，下面仍是上次的结果：当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
  );
  assert.equal(
    model.grantSuccessToast(75000),
    "已发放，可用本金 ¥7.50万",
  );
  assert.equal(
    model.grantSuccessToast(1234.5),
    "已发放，可用本金 ¥1234.50",
  );
});

/* ---------------- 发放弹窗 ---------------- */

test("发放弹窗打开：默认备注「管理员发放」、收款人/当前可用、按钮可提交", () => {
  const html = renderGrantDialog({ target: ALICE });
  const text = visibleText(html);

  assert.ok(text.includes("发放本金"), "标题");
  assert.ok(text.includes("收款本金池"));
  assert.ok(text.includes("Alice"));
  assert.ok(text.includes("当前可用"));
  assert.ok(text.includes("¥5.00万"));
  assert.ok(text.includes("金额（元）"));
  assert.ok(text.includes("备注"));
  assert.ok(labelFor(html, "grant-amount")?.includes("金额（元）"));
  assert.ok(labelFor(html, "grant-note")?.includes("备注"));
  assert.ok(labelFor(html, "grant-amount")?.includes("必填"));
  assert.ok(labelFor(html, "grant-note")?.includes("必填"));

  const amount = inputById(html, "grant-amount");
  assert.equal(attr(amount, "type"), "number");
  assert.equal(attr(amount, "min"), "0.01");
  assert.equal(attr(amount, "step"), "0.01");
  assert.equal(attr(amount, "placeholder"), "100000");
  assert.equal(attr(amount, "value"), "");
  assert.equal(attr(amount, "aria-required"), "true");
  assert.equal(attr(amount, "aria-invalid"), undefined);
  assert.equal(isDisabled(amount ?? ""), false);

  const note = inputById(html, "grant-note");
  assert.equal(attr(note, "value"), "管理员发放");
  assert.equal(attr(note, "maxlength"), "200");
  assert.equal(attr(note, "aria-required"), "true");
  assert.equal(isDisabled(note ?? ""), false);

  const submit = buttonByText(html, "发放");
  assert.ok(submit, "有发放按钮");
  assert.equal(isDisabled(openTag(submit)), false);
  assert.ok(buttonByText(html, "取消"));
  assert.ok(!html.includes('data-slot="form-dialog-error"'));
  assert.ok(!html.includes('data-slot="field-error"'));
});

test("发放弹窗字段错误：错误挂在字段下并带 aria-invalid/aria-describedby，footer 给汇总", () => {
  const html = renderGrantDialog({
    target: UNNAMED,
    values: { amount: "-1", note: "   " },
    errors: { amount: "金额必须大于 0", note: "充值备注必填" },
    error: "请先修正表单中的错误",
  });
  const text = visibleText(html);

  assert.ok(text.includes("收款本金池"));
  assert.ok(text.includes(`#${UNNAMED.principal_id}`), "display_name 为空时展示完整 #id");
  assert.ok(text.includes("金额必须大于 0"));
  assert.ok(text.includes("充值备注必填"));

  const amount = inputById(html, "grant-amount");
  assert.equal(attr(amount, "value"), "-1");
  assert.equal(attr(amount, "aria-invalid"), "true");
  assert.equal(attr(amount, "aria-describedby"), "grant-amount-error");
  const note = inputById(html, "grant-note");
  assert.equal(attr(note, "value"), "   ");
  assert.equal(attr(note, "aria-invalid"), "true");
  assert.equal(attr(note, "aria-describedby"), "grant-note-error");

  assert.ok(html.includes('id="grant-amount-error"'));
  assert.ok(html.includes('id="grant-note-error"'));
  assert.ok(
    (html.match(/data-slot="field-error"/g) ?? []).length === 2,
    "两条字段错误各挂一次",
  );
  assert.ok(
    html.includes('data-slot="form-dialog-error"'),
    "footer 汇总错误",
  );
  assert.ok(text.includes("请先修正表单中的错误"));
});

test("发放弹窗服务端错误：保留输入并在 footer 显示，不伪装成字段错误", () => {
  const html = renderGrantDialog({
    target: ALICE,
    values: { amount: "500", note: "补款" },
    error: "用户不存在",
  });

  assert.equal(attr(inputById(html, "grant-amount"), "value"), "500");
  assert.equal(attr(inputById(html, "grant-note"), "value"), "补款");
  assert.ok(visibleText(html).includes("用户不存在"));
  assert.ok(html.includes('data-slot="form-dialog-error"'));
  assert.ok(!html.includes('data-slot="field-error"'));
  assert.equal(
    attr(inputById(html, "grant-amount"), "aria-invalid"),
    undefined,
  );
});

test("发放弹窗提交中：按钮/输入禁用，文案「发放中…」", () => {
  const html = renderGrantDialog({
    target: ALICE,
    values: { amount: "100", note: "管理员发放" },
    isPending: true,
  });

  const submit = buttonByText(html, "发放中…");
  assert.ok(submit, "pending 文案");
  assert.equal(isDisabled(openTag(submit)), true);
  assert.equal(attr(openTag(submit), "aria-busy"), "true");
  assert.equal(isDisabled(inputById(html, "grant-amount") ?? ""), true);
  assert.equal(isDisabled(inputById(html, "grant-note") ?? ""), true);
  const cancel = buttonByText(html, "取消");
  assert.ok(cancel);
  assert.equal(isDisabled(openTag(cancel)), true);
});

test("发放弹窗关闭时不渲染内容", () => {
  const html = renderGrantDialog({ target: null });
  assert.ok(!visibleText(html).includes("发放本金"));
  assert.equal(html.includes('data-slot="form-dialog"'), false);
});

/* ---------------- 页面 SSR ---------------- */

test("本金池页：写权限展示完整列表、金额格式与发放按钮", () => {
  const { html } = renderCapitalPage();
  const text = visibleText(html);

  for (const column of [
    "用户",
    "总本金",
    "池中可用",
    "已分配到账户",
    "活跃账户",
    "操作",
  ]) {
    assert.ok(text.includes(column), `列 ${column}`);
  }
  assert.ok(text.includes("¥15.00万"));
  assert.ok(text.includes("¥5.00万"));
  assert.ok(text.includes("¥10.00万"));
  assert.ok(text.includes("¥1000.00"));
  assert.ok(text.includes("¥0.00"));
  assert.ok(text.includes("Alice"));
  assert.ok(text.includes("#22222222"));
  assert.ok(text.includes(`#${ALICE.principal_id}`));
  assert.ok(text.includes(`#${UNNAMED.principal_id}`), "展示完整 principal id");

  const grantButton = html.match(
    /<button\b[^>]*aria-label="给「Alice」发放本金"[^>]*>/,
  )?.[0];
  assert.ok(grantButton, "写权限有发放按钮");
  assert.ok(text.includes("发放"));

  assert.ok(
    html.includes('placeholder="搜索用户 / principal id"'),
    "筛选框 placeholder",
  );
  assert.ok(html.includes('aria-label="搜索本金池"'));
  assert.ok(html.includes('data-mobile-layout="cards"'));
  assert.ok(html.includes('data-slot="data-table-cards"'), "移动端卡片降级");
  assert.ok(text.includes("用户本金池"), "表格 caption");
  assert.ok(text.includes("更新于"), "LastUpdated 时间戳");
  assert.ok(html.includes('aria-label="刷新"'));
  assert.equal(buttonByText(html, "重置"), undefined, "无筛选不显示重置");
  assert.ok(!text.includes("只读"));
  assert.ok(!html.includes('data-slot="error-state"'));
});

test("本金池页：缺写权限只读隐藏发放按钮，权限加载中/失败有独立只读说明", () => {
  const readonly = renderCapitalPage({ principal: READ_PRINCIPAL }).html;
  assert.ok(visibleText(readonly).includes("只读 · 缺 account:account:write 权限"));
  assert.equal(
    readonly.includes('aria-label="给「Alice」发放本金"'),
    false,
  );
  assert.ok(!visibleText(readonly).includes("操作"));
  assert.ok(visibleText(readonly).includes("¥15.00万"), "只读仍展示列表");

  const loading = renderCapitalPage({
    principal: READ_PRINCIPAL,
    meQuery: query(undefined, { isLoading: true, isFetching: true }),
  }).html;
  assert.ok(visibleText(loading).includes("只读 · 权限校验中"));
  assert.equal(loading.includes('aria-label="给「Alice」发放本金"'), false);

  const failed = renderCapitalPage({
    principal: READ_PRINCIPAL,
    meQuery: query(undefined, {
      error: httpError("forbidden", 403),
      status: "error",
      isError: true,
    }),
  }).html;
  assert.ok(visibleText(failed).includes("只读 · 管理员权限加载失败"));
  assert.equal(failed.includes('aria-label="给「Alice」发放本金"'), false);
});

test("本金池页：筛选参数走 URL，大小写不敏感且同时匹配用户名与 principal id", () => {
  const byName = renderCapitalPage({
    entry: "/admin-v2/capital?q=ALICE",
  }).html;
  assert.ok(byName.includes('value="ALICE"'));
  assert.ok(visibleText(byName).includes("¥15.00万"));
  assert.ok(!visibleText(byName).includes("¥1000.00"));
  assert.ok(visibleText(byName).includes("1"));

  const byId = renderCapitalPage({
    entry: "/admin-v2/capital?q=22222222",
  }).html;
  assert.ok(visibleText(byId).includes("#22222222"));
  assert.ok(!visibleText(byId).includes("Alice"));
  assert.ok(visibleText(byId).includes("¥1000.00"));
});

test("本金池页：加载骨架/首载错误/真空态/筛选后空态", () => {
  const loading = renderCapitalPage({
    capitalQuery: query(undefined, {
      isLoading: true,
      isFetching: true,
      status: "pending",
    }),
  }).html;
  assert.ok(loading.includes('data-slot="table-skeleton"'));
  assert.ok(visibleText(loading).includes("加载中"));
  assert.ok(!loading.includes('data-slot="error-state"'));

  const error = renderCapitalPage({
    capitalQuery: query(undefined, {
      error: httpError("boom", 500, "req-cap-1"),
      status: "error",
      isError: true,
    }),
  }).html;
  const errorText = visibleText(error);
  assert.ok(errorText.includes("服务暂时不可用，请稍后重试"));
  assert.ok(errorText.includes("请求 ID：req-cap-1"));
  assert.ok(buttonByText(error, "重试"), "错误态可重试");
  assert.ok(!error.includes('data-slot="table-skeleton"'));

  const empty = renderCapitalPage({
    rows: [],
    capitalQuery: query({ items: [], count: 0 }),
  }).html;
  assert.ok(visibleText(empty).includes("暂无本金池用户"));
  assert.equal(buttonByText(empty, "清除搜索"), undefined);

  const filteredEmpty = renderCapitalPage({
    entry: "/admin-v2/capital?q=zzz",
  }).html;
  const filteredText = visibleText(filteredEmpty);
  assert.ok(filteredText.includes("没有匹配「zzz」的本金池用户"));
  const clear = buttonByText(filteredEmpty, "清除搜索");
  assert.ok(clear, "筛选后空态提供清除搜索");
  assert.ok(buttonByText(filteredEmpty, "重置"));
});

test("本金池页：刷新失败但仍有旧数据时保留列表、标「非最新」并给重试", () => {
  const { html } = renderCapitalPage({
    capitalQuery: query(
      { items: BASE_ROWS, count: BASE_ROWS.length },
      {
        dataUpdatedAt: Date.now(),
        error: httpError("boom", 500, "req-refresh-1"),
        status: "error",
        isError: true,
        isFetching: true,
      },
    ),
  });
  const text = visibleText(html);

  assert.ok(text.includes("Alice"), "旧数据仍保留");
  assert.ok(text.includes("¥15.00万"));
  assert.ok(
    text.includes(
      "刷新失败，下面仍是上次的结果：服务暂时不可用，请稍后重试",
    ),
  );
  assert.ok(text.includes("请求 ID：req-refresh-1"));
  assert.ok(text.includes("非最新"));
  assert.ok(text.includes("正在更新"));
  assert.ok(buttonByText(html, "重试"));
  assert.ok(html.includes('data-slot="data-table"'));
});

test("本金池查询选项：一次拉全量（过滤在客户端）、不轮询、窗口聚焦刷新", async () => {
  const { sink } = renderCapitalPage();
  const capitalQuery = sink.queries.find(
    (option) =>
      Array.isArray(option.queryKey) &&
      option.queryKey[0] === "admin-v2" &&
      option.queryKey[1] === "capital",
  );
  assert.ok(capitalQuery, "注册了本金池查询");
  assert.equal(capitalQuery.refetchOnWindowFocus, true);
  assert.equal(capitalQuery.refetchInterval, undefined, "本金池不轮询");
  assert.equal(capitalQuery.retry, false);

  await capitalQuery.queryFn?.();
  assert.deepEqual(sink.calls, [["listAdminCapital"]]);
});

test("本金池发放 mutation：调用参数、成功 toast、失效键与失败不 toast", async () => {
  const { sink } = renderCapitalPage();
  const [grant] = sink.mutations;
  assert.ok(grant);

  const variables = {
    principal_id: ALICE.principal_id,
    amount: 1234.56,
    note: "补款",
  };
  await grant.mutationFn(variables);
  assert.deepEqual(sink.calls[0], ["grantAdminCapital", variables]);

  const result = {
    principal_id: ALICE.principal_id,
    total_capital: 151234.56,
    available_capital: 75000,
    transfer_id: "t1",
  };
  await grant.onSuccess(result, variables);
  assert.deepEqual(sink.toasts, [
    { level: "success", message: "已发放，可用本金 ¥7.50万" },
  ]);
  assert.deepEqual(sink.invalidations, [
    qk.capital.all(),
    qk.audit.all(),
    qk.overview(),
  ]);

  grant.onError(httpError("用户不存在", 404), variables);
  assert.equal(sink.toasts.length, 1, "失败不弹 toast，错误留给弹窗展示");
  assert.equal(
    model.capitalRefreshFailureMessage(httpError("用户不存在", 404)),
    "刷新失败，下面仍是上次的结果：找不到对应的记录，可能已经被删除",
  );
});
