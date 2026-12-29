/**
 * T0.5 设计系统 B（数据与表单）SSR 渲染与纯函数测试（设计文档 §4.2 / §5.3）。
 *
 * 覆盖验收点：
 * - `DataTable` 四态矩阵（loading / error / empty / ready）+ 卡片降级 / 横向滚动 / 右固定操作列 / 分页 / 排序；
 * - `ConfirmDialog` 条件未满足禁用、提交中禁用、错误保留、tone 危险色；
 * - `FormSheet` / `FormDialog` 脏关闭守卫（纯函数矩阵 + 放弃文案 + 错误/提交中/待提交态）；
 * - `DetailSheet` 宽度档 / Body / Section / footer；
 * - `Field` 的 id / aria-invalid / aria-describedby 注入与错误只出现一次；
 * - `FilterBar` / `MultiSelectFacet` 重置显隐、刷新禁用、选项勾选与清空；
 * - `CommandMenu`（复用 T0.2 的 `shell/CommandMenu.tsx`）只列当前管理员有权限的页面与操作。
 *
 * SSR 测试桩：Dialog / Sheet / Popover / Command 走 `stubSsrModule`（仅本测试进程），
 * 以便断言抽屉/弹窗/浮层内部文本。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import type { ReactElement } from "react";
import { clearSsrModuleStubs, renderSsr, stubSsrModule } from "./helpers/index.ts";
import type {
  DataTableColumn,
  DataTableProps,
} from "../ui/data-table";
import type {
  ConfirmDialogProps,
} from "../ui/confirm-dialog";
import type { DetailSheetProps } from "../ui/detail-sheet";
import type { FieldProps } from "../ui/field";
import type { FilterBarProps, MultiSelectFacetProps } from "../ui/filter-bar";
import type { FormDialogProps } from "../ui/form-dialog";
import type { FormSheetProps } from "../ui/form-sheet";
import type { AdminCommandMenuProps } from "../shell/CommandMenu";
import type { AdminPageAction } from "../shell/command-model";
import type { AdminPermissionPrincipal } from "../api/permissions";
import type { AdminRoute } from "../routes";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

uiStub(
  "@/components/ui/dialog",
  `
export function Dialog({ open, children }) {
  return open ? h(React.Fragment, null, children) : null;
}
export function DialogContent({ children, ...rest }) {
  return h("div", { "data-stub": "dialog-content", ...rest }, children);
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
  return h("div", { "data-stub": "sheet-content", ...rest }, children);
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

uiStub(
  "@/components/ui/popover",
  `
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

uiStub(
  "@/components/ui/command",
  `
export function Command({ children, ...rest }) {
  const { loop, shouldFilter, ...dom } = rest;
  return h("div", { "data-stub": "command", ...dom }, children);
}
export function CommandInput({ placeholder, value, onValueChange, ...rest }) {
  return h("input", {
    "data-stub": "command-input",
    placeholder,
    value,
    onChange() {},
    ...rest,
  });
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
    h("div", { "data-stub": "command-group-heading" }, heading),
    children,
  );
}
export function CommandItem({ children, disabled, onSelect, value, ...rest }) {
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

const {
  DataTable,
  dataTableAlignClass,
  nextDataTableSort,
  resolveDataTableError,
} = await import("../ui/data-table.tsx");
const { ConfirmDialog, canConfirmDialog } = await import(
  "../ui/confirm-dialog.tsx"
);
const { Field, fieldControlAria } = await import("../ui/field.tsx");
const { FormDialog } = await import("../ui/form-dialog.tsx");
const { FormFields, FormSheet } = await import("../ui/form-sheet.tsx");
const {
  DetailSheet,
  DetailSheetBody,
  DetailSheetSection,
} = await import("../ui/detail-sheet.tsx");
const {
  FilterBar,
  MultiSelectFacet,
  toggleFacetValue,
} = await import("../ui/filter-bar.tsx");
const { FORM_DISCARD_COPY, formCloseAction } = await import(
  "../ui/form-close-guard.ts"
);
const { AdminCommandMenu } = await import("../shell/CommandMenu.tsx");
const { ADMIN_ROUTES } = await import("../routes.tsx");

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function buttonContaining(html: string, text: string): string {
  const buttons = html.match(/<button[^>]*>[\s\S]*?<\/button>/g) ?? [];
  const found = buttons.find((button) => button.includes(text));
  assert.ok(found, `找不到包含「${text}」的按钮：${html.slice(0, 600)}`);
  return found;
}

function openTag(html: string, attr: string): string {
  const escaped = attr.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = html.match(new RegExp(`<[a-z]+[^>]*${escaped}[^>]*>`));
  assert.ok(match, `找不到含 ${attr} 的开标签：${html.slice(0, 600)}`);
  return match[0];
}

function thContaining(html: string, text: string): string {
  const cells = html.match(/<th[^>]*>[\s\S]*?<\/th>/g) ?? [];
  const found = cells.find((cell) => cell.includes(text));
  assert.ok(found, `找不到包含「${text}」的表头：${html.slice(0, 600)}`);
  return found;
}

// ---------------------------------------------------------------------------
// DataTable：纯函数
// ---------------------------------------------------------------------------

test("nextDataTableSort：同列 asc → desc → 取消；换列从 asc 开始", () => {
  assert.deepEqual(nextDataTableSort(null, "equity"), {
    id: "equity",
    direction: "asc",
  });
  assert.deepEqual(nextDataTableSort(undefined, "equity"), {
    id: "equity",
    direction: "asc",
  });
  assert.deepEqual(
    nextDataTableSort({ id: "equity", direction: "asc" }, "equity"),
    { id: "equity", direction: "desc" },
  );
  assert.equal(
    nextDataTableSort({ id: "equity", direction: "desc" }, "equity"),
    null,
  );
  assert.deepEqual(
    nextDataTableSort({ id: "name", direction: "desc" }, "equity"),
    { id: "equity", direction: "asc" },
  );
});

test("dataTableAlignClass：数字右对齐并等宽，状态居中，默认左对齐", () => {
  assert.equal(dataTableAlignClass("right"), "text-right tabular-nums");
  assert.equal(dataTableAlignClass("center"), "text-center");
  assert.equal(dataTableAlignClass("left"), "text-left");
  assert.equal(dataTableAlignClass(), "text-left");
});

test("resolveDataTableError：字符串裁空白，对象走 adminErrorMessage 并带 request_id", () => {
  assert.deepEqual(resolveDataTableError(" 网络不可用 "), {
    message: "网络不可用",
  });
  assert.deepEqual(resolveDataTableError("   "), { message: "加载失败" });
  const permission = Object.assign(new Error("forbidden raw"), {
    status: 403,
    request_id: "req-42",
  });
  assert.deepEqual(resolveDataTableError(permission), {
    message: "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号",
    requestId: "req-42",
  });
  const server = Object.assign(new Error("raw boom"), {
    status: 500,
    response: { data: { request_id: "req-500" } },
  });
  assert.deepEqual(resolveDataTableError(server), {
    message: "服务暂时不可用，请稍后重试",
    requestId: "req-500",
  });
});

// ---------------------------------------------------------------------------
// DataTable：四态矩阵 + 数据态渲染
// ---------------------------------------------------------------------------

interface AccountRow {
  readonly id: string;
  readonly name: string;
  readonly equity: number;
  readonly status: string;
}

const ACCOUNT_ROWS: readonly AccountRow[] = [
  { id: "a1", name: "主账户", equity: 123456.78, status: "运行中" },
  { id: "a2", name: "备用账户", equity: 5000, status: "已归档" },
];

const ACCOUNT_COLUMNS: readonly DataTableColumn<AccountRow>[] = [
  { id: "name", header: "账户", cell: (row) => row.name },
  {
    id: "equity",
    header: "权益",
    align: "right",
    sortable: true,
    cell: (row) => row.equity,
  },
  {
    id: "status",
    header: "状态",
    align: "center",
    hideOnMobile: true,
    cell: (row) => row.status,
  },
];

function renderDataTable(
  overrides: Partial<DataTableProps<AccountRow>> = {},
): string {
  const props: DataTableProps<AccountRow> = {
    columns: ACCOUNT_COLUMNS,
    rows: ACCOUNT_ROWS,
    rowKey: (row) => row.id,
    ...overrides,
  };
  const Component = DataTable as unknown as (
    p: DataTableProps<AccountRow>,
  ) => ReactElement;
  return renderSsr(createElement(Component, props), { router: false });
}

test("DataTable 四态矩阵：loading 优先于 error / 空 / 数据，且不出分页", () => {
  const html = renderDataTable({
    isLoading: true,
    error: "不应出现的错误",
    rows: [],
    isEmpty: true,
    page: 1,
    total: 80,
    onPageChange() {},
    onRetry() {},
  });
  assert.match(html, /data-state="loading"/);
  assert.match(html, /data-slot="table-skeleton"/);
  assert.match(html, /加载中/);
  assert.doesNotMatch(html, /data-slot="data-table-error"/);
  assert.doesNotMatch(html, /data-slot="data-table-empty"/);
  assert.doesNotMatch(html, /data-slot="data-table-table"/);
  assert.doesNotMatch(html, /data-slot="data-table-cards"/);
  assert.doesNotMatch(html, /不应出现的错误/);
  assert.doesNotMatch(html, /aria-label="下一页"/);
});

test("DataTable 四态矩阵：error 走 ErrorState（role=alert + 翻译 + request_id + 重试），不出表格", () => {
  const html = renderDataTable({
    error: Object.assign(new Error("raw boom"), {
      status: 500,
      request_id: "req-77",
    }),
    onRetry() {},
    total: 80,
    onPageChange() {},
  });
  assert.match(html, /data-state="error"/);
  assert.match(html, /data-slot="data-table-error"/);
  assert.match(html, /role="alert"/);
  assert.match(html, /服务暂时不可用，请稍后重试/);
  assert.match(html, /请求 ID：req-77/);
  assert.doesNotMatch(html, /raw boom/);
  assert.match(buttonContaining(html, "重试"), /重试/);
  assert.doesNotMatch(html, /data-slot="data-table-table"/);
  assert.doesNotMatch(html, /aria-label="下一页"/);

  const plain = renderDataTable({ error: "  网络不可用  " });
  assert.match(plain, /data-state="error"/);
  assert.match(plain, /网络不可用/);
  assert.doesNotMatch(plain, /data-slot="data-table-empty"/);
});

test("DataTable 四态矩阵：empty（rows 为空或显式 isEmpty）走 EmptyState——消息/动作/清筛选，不出分页", () => {
  const byRows = renderDataTable({
    rows: [],
    empty: { message: "还没有账户", actionLabel: "重置筛选", onClear() {} },
    total: 30,
    onPageChange() {},
  });
  assert.match(byRows, /data-state="empty"/);
  assert.match(byRows, /data-slot="data-table-empty"/);
  assert.match(byRows, /data-slot="empty-state"/);
  assert.match(byRows, /还没有账户/);
  assert.match(buttonContaining(byRows, "重置筛选"), /重置筛选/);
  assert.doesNotMatch(byRows, /data-slot="data-table-table"/);
  assert.doesNotMatch(byRows, /aria-label="下一页"/);

  const byFlag = renderDataTable({ isEmpty: true });
  assert.match(byFlag, /data-state="empty"/);
  assert.match(byFlag, /暂无数据/);
  assert.doesNotMatch(byFlag, /主账户/);

  const customAction = renderDataTable({
    rows: [],
    empty: {
      message: "没有匹配的账户",
      action: createElement("span", null, "新建账户"),
    },
  });
  assert.match(customAction, /没有匹配的账户/);
  assert.match(customAction, /新建账户/);
});

test("DataTable 四态矩阵：ready——桌面表格 + 移动卡片降级（hideOnMobile 列只在表格）", () => {
  const html = renderDataTable({
    caption: "账户列表",
    toolbar: createElement("span", null, "工具栏内容"),
    total: 45,
    page: 2,
    pageSize: 20,
    onPageChange() {},
  });
  assert.match(html, /data-state="ready"/);
  assert.match(html, /data-mobile-layout="cards"/);
  assert.match(html, /data-slot="data-table-toolbar"/);
  assert.match(html, /工具栏内容/);
  assert.match(html, /账户列表/);

  const tableWrapper = openTag(html, 'data-slot="data-table-table"');
  assert.match(html, /data-slot="data-table-table" class="hidden md:block"/);
  assert.match(html, /data-slot="data-table-cards" class="space-y-2 md:hidden"/);

  assert.match(html, /主账户/);
  assert.match(html, /123456\.78/);
  assert.match(html, /运行中/);
  assert.match(html, /备用账户/);

  // 数字列右对齐 + 等宽数字；状态列居中。
  const equityHeader = thContaining(html, "权益");
  assert.match(equityHeader, /text-right tabular-nums/);
  const statusHeader = thContaining(html, "状态");
  assert.match(statusHeader, /text-center/);

  // 移动卡片区：隐藏列（状态）不出现；数值仍在。
  const cardsStart = html.indexOf('data-slot="data-table-cards"');
  assert.ok(cardsStart > 0);
  const cardsHtml = html.slice(cardsStart);
  assert.match(cardsHtml, /主账户/);
  assert.match(cardsHtml, /123456\.78/);
  assert.doesNotMatch(cardsHtml, /运行中/);
  assert.doesNotMatch(cardsHtml, /已归档/);
  assert.match(cardsHtml, /权益/);
  assert.doesNotMatch(cardsHtml, /<table/);
  void tableWrapper;

  // 服务端分页：给了 onPageChange 且有数据才显示。
  assert.match(html, /aria-label="下一页"/);
  assert.match(html, /aria-label="上一页"/);
  assert.match(html, /aria-current="page"/);
  assert.match(html, /第 2\/3 页/);
});

test("DataTable：mobileLayout=scroll 不渲染卡片区；无 onPageChange 不出分页", () => {
  const html = renderDataTable({ mobileLayout: "scroll" });
  assert.match(html, /data-mobile-layout="scroll"/);
  assert.match(html, /data-state="ready"/);
  assert.doesNotMatch(html, /data-slot="data-table-cards"/);
  assert.doesNotMatch(html, /md:hidden/);
  assert.match(html, /运行中/);
  assert.doesNotMatch(html, /aria-label="下一页"/);
});

test("DataTable：行操作列固定在右侧（sticky right-0），并同时出现在卡片底部", () => {
  const html = renderDataTable({
    rowActions: (row) => createElement("span", null, `操作${row.id}`),
    actionsHeader: "动作",
  });
  assert.match(html, /data-state="ready"/);
  assert.match(thContaining(html, "动作"), /sticky right-0/);
  assert.match(thContaining(html, "动作"), /bg-muted/);
  assert.match(thContaining(html, "动作"), /text-right/);

  // 桌面表格 + 卡片各渲染一份行操作。
  assert.equal((html.match(/操作a1/g) ?? []).length, 2);
  assert.equal((html.match(/操作a2/g) ?? []).length, 2);
  assert.match(html, /sticky right-0 z-10 w-px whitespace-nowrap border-l bg-background/);
  assert.match(html, /group-hover:bg-muted\/50/);
});

test("DataTable：可排序列按钮化 + aria-sort；未提供 onSortChange 时不出现排序按钮", () => {
  const unsorted = renderDataTable({ onSortChange() {} });
  const equityUnsorted = thContaining(unsorted, "权益");
  assert.match(equityUnsorted, /<button/);
  assert.doesNotMatch(equityUnsorted, /aria-sort/);
  // 非 sortable 列保持纯文本表头。
  assert.doesNotMatch(thContaining(unsorted, "账户"), /<button/);

  const ascending = renderDataTable({
    sort: { id: "equity", direction: "asc" },
    onSortChange() {},
  });
  assert.match(thContaining(ascending, "权益"), /aria-sort="ascending"/);

  const descending = renderDataTable({
    sort: { id: "equity", direction: "desc" },
    onSortChange() {},
  });
  assert.match(thContaining(descending, "权益"), /aria-sort="descending"/);

  // 没给 onSortChange 时列头不再是按钮（只展示当前排序状态，不可交互）。
  const readonly = renderDataTable({ sort: { id: "equity", direction: "asc" } });
  const readonlyHeader = thContaining(readonly, "权益");
  assert.doesNotMatch(readonlyHeader, /<button/);
  assert.match(readonlyHeader, /aria-sort="ascending"/);
});

test("DataTable：onRowClick 行可键盘聚焦，带 getRowAriaLabel；卡片同步可点", () => {
  const html = renderDataTable({
    onRowClick() {},
    getRowAriaLabel: (row) => `查看账户 ${row.name}`,
  });
  assert.match(html, /aria-label="查看账户 主账户"/);
  assert.match(html, /aria-label="查看账户 备用账户"/);
  const clickableRows = html.match(/<tr[^>]*tabindex="0"[^>]*>/g) ?? [];
  assert.equal(clickableRows.length, 2);
  assert.match(clickableRows[0], /cursor-pointer/);
  const cardButtons = html.match(/<div[^>]*role="button"[^>]*>/g) ?? [];
  assert.equal(cardButtons.length, 2);
  const nonClickable = renderDataTable();
  assert.doesNotMatch(nonClickable, /tabindex="0"/);
  assert.doesNotMatch(nonClickable, /role="button"/);
});

// ---------------------------------------------------------------------------
// Field
// ---------------------------------------------------------------------------

test("fieldControlAria：合并已有描述 + hint + error，去重且只在有错时 aria-invalid", () => {
  assert.deepEqual(fieldControlAria({ controlId: "c" }), {});
  assert.deepEqual(
    fieldControlAria({ controlId: "c", hintId: "c-hint", required: true }),
    { "aria-describedby": "c-hint" },
  );
  assert.deepEqual(
    fieldControlAria({
      controlId: "c",
      errorId: "c-error",
      hasError: true,
    }),
    { "aria-describedby": "c-error", "aria-invalid": true },
  );
  assert.deepEqual(
    fieldControlAria({
      controlId: "c",
      hintId: "c-hint",
      errorId: "c-error",
      hasError: true,
      existingDescribedBy: "external c-hint",
    }),
    {
      "aria-describedby": "external c-hint c-error",
      "aria-invalid": true,
    },
  );
  assert.deepEqual(
    fieldControlAria({
      controlId: "c",
      hintId: "c-hint",
      errorId: "c-error",
      hasError: false,
      existingDescribedBy: "external",
    }),
    { "aria-describedby": "external c-hint" },
  );
});

test("Field：注入 id / aria-invalid / aria-describedby，错误只在控件下方出现一次", () => {
  const control = createElement("input", {
    id: "acct-name",
    "aria-describedby": "external-hint",
  });
  const props: FieldProps = {
    label: "账户名",
    htmlFor: "acct-name",
    required: true,
    hint: "2–32 个字符",
    error: "名称重复",
    children: control,
  };
  const html = renderSsr(createElement(Field, props), { router: false });

  assert.match(html, /data-slot="field"/);
  assert.match(html, /<label[^>]*for="acct-name"[^>]*>/);
  assert.match(html, /账户名/);
  assert.match(html, /aria-hidden="true"[^>]*>\*/);
  assert.match(html, /（必填）/);
  assert.match(
    html,
    /<input[^>]*id="acct-name"[^>]*aria-describedby="external-hint acct-name-hint acct-name-error"[^>]*aria-invalid="true"/,
  );
  assert.match(
    html,
    /<p id="acct-name-hint" data-slot="field-hint"[^>]*>2–32 个字符<\/p>/,
  );
  assert.match(
    html,
    /<p id="acct-name-error" data-slot="field-error" role="alert"[^>]*>名称重复<\/p>/,
  );
  // 错误文案只出现一次（字段下方），label 里没有重复。
  assert.equal((html.match(/名称重复/g) ?? []).length, 1);
  assert.match(html, /text-xs text-destructive/);
});

test("Field：无错误时不注入 aria-invalid / error id；自动 id 让 label 与控件关联", () => {
  const props: FieldProps = {
    label: "备注",
    hint: "可选",
    children: createElement("input", null),
  };
  const html = renderSsr(createElement(Field, props), { router: false });
  const labelFor = html.match(/<label[^>]*for="([^"]+)"/)?.[1];
  const inputId = html.match(/<input[^>]*id="([^"]+)"/)?.[1];
  assert.ok(labelFor);
  assert.equal(labelFor, inputId);
  assert.ok(html.includes(`id="${inputId}-hint"`));
  assert.ok(html.includes(`aria-describedby="${inputId}-hint"`));
  assert.doesNotMatch(html, /aria-invalid/);
  assert.doesNotMatch(html, /-error"/);
  assert.doesNotMatch(html, /role="alert"/);
  assert.doesNotMatch(html, /（必填）/);

  // 子控件自带 id 时优先复用；不传 htmlFor 也能关联。
  const withId: FieldProps = {
    label: "代码",
    children: createElement("input", { id: "custom-code" }),
  };
  const html2 = renderSsr(createElement(Field, withId), { router: false });
  assert.match(html2, /<label[^>]*for="custom-code"/);
  assert.match(html2, /<input[^>]*id="custom-code"/);
});

// ---------------------------------------------------------------------------
// ConfirmDialog
// ---------------------------------------------------------------------------

test("canConfirmDialog：requireText / requireReason / isPending 条件矩阵", () => {
  assert.equal(canConfirmDialog({}), true);
  assert.equal(canConfirmDialog({ isPending: true }), false);

  assert.equal(canConfirmDialog({ requireText: "账户A" }), false);
  assert.equal(canConfirmDialog({ requireText: "账户A", confirmText: "   " }), false);
  assert.equal(canConfirmDialog({ requireText: "账户A", confirmText: "账户" }), false);
  assert.equal(canConfirmDialog({ requireText: "账户A", confirmText: "账户a" }), false);
  assert.equal(canConfirmDialog({ requireText: "账户A", confirmText: "账户A" }), true);
  assert.equal(
    canConfirmDialog({ requireText: "账户A", confirmText: " 账户A " }),
    true,
  );
  assert.equal(
    canConfirmDialog({
      requireText: "账户A",
      confirmText: "账户A",
      isPending: true,
    }),
    false,
  );
  // 纯空白 requireText 视为不需要二次确认文本。
  assert.equal(canConfirmDialog({ requireText: "   ", confirmText: "" }), true);

  assert.equal(canConfirmDialog({ requireReason: true }), false);
  assert.equal(canConfirmDialog({ requireReason: true, reason: "   " }), false);
  assert.equal(canConfirmDialog({ requireReason: true, reason: "误操作" }), true);
  assert.equal(
    canConfirmDialog({
      requireText: "账户A",
      requireReason: true,
      confirmText: "账户A",
      reason: "误操作",
    }),
    true,
  );
  assert.equal(
    canConfirmDialog({
      requireText: "账户A",
      requireReason: true,
      confirmText: "账户A",
      reason: "",
    }),
    false,
  );
});

function renderConfirm(overrides: Partial<ConfirmDialogProps> = {}): string {
  const props: ConfirmDialogProps = {
    open: true,
    onOpenChange() {},
    title: "删除账户",
    impact: "账户与持仓将删除，交易流水保留。",
    confirmLabel: "删除账户",
    onConfirm() {},
    ...overrides,
  };
  return renderSsr(createElement(ConfirmDialog, props), { router: false });
}

test("ConfirmDialog：条件未满足时主按钮禁用，取消按钮仍可点；impact 写明后果", () => {
  const html = renderConfirm({ requireText: "账户A" });
  assert.match(html, /data-slot="confirm-dialog"/);
  assert.match(html, /<h2[^>]*>删除账户<\/h2>/);
  assert.match(html, /data-slot="confirm-dialog-impact"/);
  assert.match(html, /账户与持仓将删除，交易流水保留。/);
  assert.match(html, /data-slot="confirm-dialog-fields"/);
  assert.match(html, /输入 <span[^>]*>账户A<\/span> 确认/);
  assert.match(html, /placeholder="账户A"/);

  const confirmButton = buttonContaining(html, "删除账户");
  assert.match(confirmButton, /disabled=""/);
  assert.doesNotMatch(confirmButton, /aria-busy="true"/);
  const cancelButton = buttonContaining(html, "取消");
  assert.doesNotMatch(cancelButton, /disabled=""/);
  assert.doesNotMatch(html, /data-slot="confirm-dialog-error"/);

  // requireReason：主按钮同样禁用，出现原因输入框；两者同时给则两个字段都在。
  const reasonHtml = renderConfirm({ requireReason: true });
  assert.match(buttonContaining(reasonHtml, "删除账户"), /disabled=""/);
  assert.match(reasonHtml, /<textarea/);
  assert.match(reasonHtml, /placeholder="请填写原因"/);
  assert.match(reasonHtml, /（必填）/);

  const bothHtml = renderConfirm({ requireText: "账户A", requireReason: true });
  assert.match(bothHtml, /placeholder="账户A"/);
  assert.match(bothHtml, /placeholder="请填写原因"/);
  assert.equal((bothHtml.match(/（必填）/g) ?? []).length, 2);

  const noGate = renderConfirm();
  assert.doesNotMatch(noGate, /data-slot="confirm-dialog-fields"/);
  assert.doesNotMatch(buttonContaining(noGate, "删除账户"), /disabled=""/);
});

test("ConfirmDialog：提交中两个按钮都禁用、主按钮显示提交中文案并标记 aria-busy", () => {
  const html = renderConfirm({
    isPending: true,
    requireText: "账户A",
    pendingLabel: "删除中…",
  });
  assert.match(buttonContaining(html, "取消"), /disabled=""/);
  const pendingButton = buttonContaining(html, "删除中…");
  assert.match(pendingButton, /disabled=""/);
  assert.match(pendingButton, /aria-busy="true"/);
  assert.doesNotMatch(html, />删除账户<\/button>/);

  const defaultPending = renderConfirm({ isPending: true });
  assert.match(buttonContaining(defaultPending, "提交中…"), /disabled=""/);
});

test("ConfirmDialog：错误留在框内（role=alert），不关闭对话框、不清空输入", () => {
  const html = renderConfirm({
    requireText: "账户A",
    error: "删除失败：账户仍有关联持仓",
  });
  assert.match(html, /data-slot="confirm-dialog"/);
  assert.match(html, /data-slot="confirm-dialog-error"/);
  assert.match(html, /role="alert"/);
  assert.match(html, /删除失败：账户仍有关联持仓/);
  // 字段仍在、输入框仍在，说明冲突时保留用户输入。
  assert.match(html, /placeholder="账户A"/);
  assert.match(html, /data-slot="confirm-dialog-fields"/);
  assert.match(buttonContaining(html, "删除账户"), /disabled=""/);
});

test("ConfirmDialog：tone=danger 用破坏性按钮，默认 tone 用主按钮", () => {
  const danger = renderConfirm({ tone: "danger" });
  assert.match(buttonContaining(danger, "删除账户"), /bg-destructive/);

  const normal = renderConfirm({ tone: "default" });
  const normalButton = buttonContaining(normal, "删除账户");
  assert.doesNotMatch(normalButton, /bg-destructive/);
  assert.match(normalButton, /bg-primary/);

  const defaultTone = renderConfirm();
  assert.doesNotMatch(buttonContaining(defaultTone, "删除账户"), /bg-destructive/);
});

test("ConfirmDialog：open=false 不渲染任何内容（关闭后重置内部状态）", () => {
  const html = renderConfirm({ open: false });
  assert.equal(html, "");
});

// ---------------------------------------------------------------------------
// FormSheet / FormDialog（脏关闭守卫 + 错误/提交中）
// ---------------------------------------------------------------------------

test("formCloseAction：提交中忽略关闭；已脏要二次确认；未脏直接关", () => {
  assert.equal(formCloseAction({ dirty: true, isPending: false }), "confirm");
  assert.equal(formCloseAction({ dirty: false, isPending: false }), "close");
  assert.equal(formCloseAction({ dirty: true, isPending: true }), "ignore");
  assert.equal(formCloseAction({ dirty: false, isPending: true }), "ignore");
  assert.equal(formCloseAction({}), "close");
  assert.deepEqual(FORM_DISCARD_COPY, {
    title: "放弃未保存的修改？",
    impact: "关闭后本次修改不会保存，原值保持不变。",
    confirmLabel: "放弃修改",
  });
});

const FORM_CHILD = createElement(FormFields, {
  children: createElement(
    Field,
    {
      label: "账户名",
      htmlFor: "f-name",
      required: true,
      children: createElement("input", { id: "f-name" }),
    },
  ),
});

function renderFormSheet(overrides: Partial<FormSheetProps> = {}): string {
  const props: FormSheetProps = {
    open: true,
    onOpenChange() {},
    title: "编辑账户",
    description: "修改后立即生效",
    submitLabel: "保存修改",
    dirty: true,
    error: "保存失败：名称重复",
    onSubmit() {},
    children: FORM_CHILD,
    ...overrides,
  };
  return renderSsr(createElement(FormSheet, props), { router: false });
}

test("FormSheet：表单布局、dirty 标记、错误固定 role=alert、footer 取消/提交按钮", () => {
  const html = renderFormSheet();
  assert.match(html, /data-slot="form-sheet"/);
  assert.match(html, /sm:max-w-lg/);
  assert.match(html, /<h2[^>]*>编辑账户<\/h2>/);
  assert.match(html, /修改后立即生效/);
  assert.match(html, /data-slot="form-sheet-form"/);
  assert.match(html, /novalidate/);
  assert.match(html, /data-slot="form-fields"/);
  assert.match(html, /data-slot="field"/);
  assert.match(html, /data-slot="form-sheet-body"/);
  assert.match(
    html,
    /<p data-slot="form-sheet-error" role="alert"[^>]*>保存失败：名称重复<\/p>/,
  );
  assert.match(html, /data-slot="form-sheet-footer"/);

  const cancel = buttonContaining(html, "取消");
  assert.match(cancel, /type="button"/);
  assert.doesNotMatch(cancel, /disabled=""/);
  const submit = buttonContaining(html, "保存修改");
  assert.match(submit, /type="submit"/);
  assert.doesNotMatch(submit, /disabled=""/);
  assert.doesNotMatch(submit, /aria-busy="true"/);

  // 脏关闭确认框此时未打开；阻止误关靠守卫。
  assert.doesNotMatch(html, /放弃未保存的修改/);

  // 无 description 时不渲染描述。
  const noDesc = renderFormSheet({ description: undefined, error: null });
  assert.doesNotMatch(noDesc, /修改后立即生效/);
  assert.doesNotMatch(noDesc, /data-slot="form-sheet-error"/);
});

test("FormSheet：提交中禁用取消与提交按钮、显示 pendingLabel + aria-busy", () => {
  const html = renderFormSheet({
    isPending: true,
    dirty: false,
    error: null,
  });
  const cancel = buttonContaining(html, "取消");
  assert.match(cancel, /disabled=""/);
  const submit = buttonContaining(html, "保存中…");
  assert.match(submit, /disabled=""/);
  assert.match(submit, /aria-busy="true"/);
  assert.doesNotMatch(html, /保存修改/);

  const custom = renderFormSheet({ isPending: true, pendingLabel: "更新中…" });
  assert.match(buttonContaining(custom, "更新中…"), /disabled=""/);
});

test("FormSheet：open=false 不渲染；脏关闭二次确认文案与 danger 按钮", () => {
  const closed = renderFormSheet({ open: false });
  assert.equal(closed, "");
  // 守卫的二次确认复用 ConfirmDialog；用同一份 FORM_DISCARD_COPY 确认文案与危险色。
  const discard = renderConfirm({
    title: FORM_DISCARD_COPY.title,
    impact: FORM_DISCARD_COPY.impact,
    confirmLabel: FORM_DISCARD_COPY.confirmLabel,
    tone: "danger",
  });
  assert.match(discard, /放弃未保存的修改？/);
  assert.match(discard, /关闭后本次修改不会保存，原值保持不变。/);
  assert.match(buttonContaining(discard, "放弃修改"), /bg-destructive/);
  assert.doesNotMatch(buttonContaining(discard, "放弃修改"), /disabled=""/);
});

function renderFormDialog(overrides: Partial<FormDialogProps> = {}): string {
  const props: FormDialogProps = {
    open: true,
    onOpenChange() {},
    title: "新建账户",
    submitLabel: "创建账户",
    dirty: true,
    error: "账户名已存在",
    onSubmit() {},
    children: FORM_CHILD,
    ...overrides,
  };
  return renderSsr(createElement(FormDialog, props), { router: false });
}

test("FormDialog：≤2 字段弹窗同语义——错误/禁用/pending 文案/宽度", () => {
  const html = renderFormDialog();
  assert.match(html, /data-slot="form-dialog"/);
  assert.match(html, /sm:max-w-md/);
  assert.match(html, /<h2[^>]*>新建账户<\/h2>/);
  assert.match(html, /data-slot="form-dialog-form"/);
  assert.match(html, /data-slot="form-dialog-body"/);
  assert.match(
    html,
    /<p data-slot="form-dialog-error" role="alert"[^>]*>账户名已存在<\/p>/,
  );
  assert.equal(buttonContaining(html, "取消").includes('disabled=""'), false);
  assert.equal(buttonContaining(html, "创建账户").includes('disabled=""'), false);
  assert.doesNotMatch(html, /放弃未保存的修改/);

  const pending = renderFormDialog({
    isPending: true,
    error: null,
    pendingLabel: "创建中…",
  });
  assert.match(buttonContaining(pending, "取消"), /disabled=""/);
  assert.match(buttonContaining(pending, "创建中…"), /disabled=""/);
  assert.match(buttonContaining(pending, "创建中…"), /aria-busy="true"/);
  assert.doesNotMatch(pending, /data-slot="form-dialog-error"/);

  assert.equal(renderFormDialog({ open: false }), "");
});

// ---------------------------------------------------------------------------
// DetailSheet
// ---------------------------------------------------------------------------

function renderDetailSheet(
  overrides: Partial<DetailSheetProps> = {},
): string {
  const props: DetailSheetProps = {
    open: true,
    onOpenChange() {},
    title: "账户详情",
    description: "只读",
    width: "md",
    footer: createElement("span", null, "底部操作"),
    children: createElement(DetailSheet.Body, {
      children: createElement(DetailSheet.Section, {
        title: "基本信息",
        children: createElement("p", null, "主账户 · 运行中"),
      }),
    }),
    ...overrides,
  };
  return renderSsr(createElement(DetailSheet, props), { router: false });
}

test("DetailSheet：两档宽度、Body/Section 子组件与 footer", () => {
  assert.equal(DetailSheet.Body, DetailSheetBody);
  assert.equal(DetailSheet.Section, DetailSheetSection);

  const html = renderDetailSheet();
  assert.match(html, /data-slot="detail-sheet"/);
  assert.match(html, /sm:max-w-md/);
  assert.doesNotMatch(html, /sm:max-w-2xl/);
  assert.match(html, /<h2[^>]*>账户详情<\/h2>/);
  assert.match(html, /只读/);
  assert.match(html, /data-slot="detail-sheet-body"/);
  assert.match(html, /data-slot="detail-sheet-section"/);
  assert.match(html, /<h3[^>]*>基本信息<\/h3>/);
  assert.match(html, /主账户 · 运行中/);
  assert.match(html, /底部操作/);
  assert.match(html, /border-t pt-4/);

  const wide = renderDetailSheet({ width: "lg", footer: undefined });
  assert.match(wide, /sm:max-w-2xl/);
  assert.doesNotMatch(wide, /sm:max-w-md/);
  assert.doesNotMatch(wide, /底部操作/);

  const noTitleInSection = renderDetailSheet({
    children: createElement(DetailSheet.Section, {
      children: createElement("p", null, "无标题分区"),
    }),
  });
  assert.match(noTitleInSection, /无标题分区/);
  assert.doesNotMatch(noTitleInSection, /<h3/);

  assert.equal(renderDetailSheet({ open: false }), "");
});

// ---------------------------------------------------------------------------
// FilterBar / MultiSelectFacet
// ---------------------------------------------------------------------------

test("toggleFacetValue：勾选追加、取消移除、不修改原数组且不重复", () => {
  const original = ["active"];
  assert.deepEqual(toggleFacetValue([], "active", true), ["active"]);
  assert.deepEqual(toggleFacetValue(original, "archived", true), [
    "active",
    "archived",
  ]);
  assert.equal(original.length, 1, "不得原地修改 selected");
  assert.deepEqual(toggleFacetValue(original, "active", true), ["active"]);
  assert.deepEqual(toggleFacetValue(["active", "archived"], "active", false), [
    "archived",
  ]);
  assert.deepEqual(toggleFacetValue(original, "missing", false), ["active"]);
});

const FACET_OPTIONS = [
  { value: "active", label: "运行中" },
  { value: "archived", label: "已归档" },
] as const;

function renderFacet(
  overrides: Partial<MultiSelectFacetProps> = {},
): string {
  const props: MultiSelectFacetProps = {
    label: "状态",
    options: FACET_OPTIONS,
    selected: ["active"],
    onChange() {},
    ...overrides,
  };
  return renderSsr(createElement(MultiSelectFacet, props), { router: false });
}

test("MultiSelectFacet：已选数量徽标、勾选态、清空按钮与禁用态", () => {
  const html = renderFacet();
  const trigger = buttonContaining(html, "状态");
  assert.match(trigger, />1</);
  assert.doesNotMatch(trigger, /disabled=""/);
  assert.match(html, /role="group"[^>]*aria-label="状态"/);
  assert.equal((html.match(/type="checkbox"/g) ?? []).length, 2);
  assert.match(html, /运行中/);
  assert.match(html, /已归档/);
  assert.equal((html.match(/checked=""/g) ?? []).length, 1);
  assert.match(buttonContaining(html, "清空"), /清空/);

  const none = renderFacet({ selected: [] });
  assert.doesNotMatch(buttonContaining(none, "状态"), />\d+</);
  assert.equal((none.match(/checked=""/g) ?? []).length, 0);
  assert.doesNotMatch(none, />清空</);

  const disabled = renderFacet({ disabled: true });
  assert.match(buttonContaining(disabled, "状态"), /disabled=""/);

  const empty = renderFacet({ options: [] });
  assert.match(empty, /data-slot="empty-state"/);
  assert.match(empty, /暂无可选项/);
  assert.equal((empty.match(/type="checkbox"/g) ?? []).length, 0);

  const customEmpty = renderFacet({ options: [], emptyText: "没有可用状态" });
  assert.match(customEmpty, /没有可用状态/);
});

function renderFilterBar(overrides: Partial<FilterBarProps> = {}): string {
  const props: FilterBarProps = {
    keyword: "主",
    onKeywordChange() {},
    keywordPlaceholder: "搜索账户",
    searchLabel: "搜索账户",
    facets: createElement(MultiSelectFacet, {
      label: "状态",
      options: FACET_OPTIONS,
      selected: ["active"],
      onChange() {},
    }),
    moreFilters: createElement("span", null, "高级筛选项"),
    active: true,
    onReset() {},
    onRefresh() {},
    ...overrides,
  };
  return renderSsr(createElement(FilterBar, props), { router: false });
}

test("FilterBar：左搜索 + facet + 更多筛选，右重置（仅 active 时）/刷新，无说明小字", () => {
  const html = renderFilterBar();
  assert.match(html, /data-slot="filter-bar"/);
  assert.match(html, /data-slot="filter-bar-actions"/);
  assert.match(html, /<input[^>]*placeholder="搜索账户"/);
  assert.match(html, /<input[^>]*aria-label="搜索账户"/);
  assert.match(html, /aria-label="清空搜索"/);
  assert.match(buttonContaining(html, "状态"), />1</);
  assert.match(buttonContaining(html, "更多筛选"), /SlidersHorizontal|svg/);
  assert.match(html, /高级筛选项/);
  assert.doesNotMatch(html, /data-slot="empty-state"/);

  const reset = buttonContaining(html, "重置");
  assert.doesNotMatch(reset, /disabled=""/);
  const refresh = buttonContaining(html, "刷新");
  assert.doesNotMatch(refresh, /disabled=""/);
  assert.doesNotMatch(refresh, /animate-spin/);
  assert.doesNotMatch(refresh, /aria-busy/);

  // 没有说明性文字行（只剩按钮/占位等交互文本）。
  assert.doesNotMatch(html, /筛选条件|可多选|点击/);
});

test("FilterBar：无筛选时隐藏重置；刷新中禁用并转圈；可按需隐藏更多筛选", () => {
  const inactive = renderFilterBar({ active: false });
  assert.doesNotMatch(inactive, />重置</);
  assert.doesNotMatch(inactive, /aria-label="重置"/);
  assert.match(buttonContaining(inactive, "刷新"), /刷新/);

  const activeNoReset = renderFilterBar({ active: true, onReset: undefined });
  assert.doesNotMatch(activeNoReset, />重置</);

  const refreshing = renderFilterBar({ isRefreshing: true });
  const spinning = buttonContaining(refreshing, "刷新");
  assert.match(spinning, /disabled=""/);
  assert.match(spinning, /aria-busy="true"/);
  assert.match(spinning, /animate-spin/);
  // 刷新中重置仍可点。
  assert.doesNotMatch(buttonContaining(refreshing, "重置"), /disabled=""/);

  const bare = renderFilterBar({
    keyword: undefined,
    onKeywordChange: undefined,
    moreFilters: undefined,
    active: false,
    onReset: undefined,
    onRefresh: undefined,
  });
  assert.doesNotMatch(bare, /<input[^>]*placeholder="搜索/);
  assert.doesNotMatch(bare, />更多筛选</);
  assert.doesNotMatch(bare, />刷新</);
  assert.doesNotMatch(bare, /aria-label="清空搜索"/);
});

// ---------------------------------------------------------------------------
// CommandMenu（复用 shell/CommandMenu.tsx + command-model.ts）
// ---------------------------------------------------------------------------

const COMMAND_ROUTES = ADMIN_ROUTES.map((route) =>
  route.name === "accounts" || route.name === "contests"
    ? { ...route, implemented: true }
    : route,
) as unknown as readonly AdminRoute[];

const ACCOUNT_ONLY_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "运营" },
  permissions: ["account:account:read"],
};

const CONTEST_ONLY_PRINCIPAL: AdminPermissionPrincipal = {
  role: { name: "赛事运营" },
  permissions: ["contest:contest:read", "contest:contest:write"],
};

const PAGE_ACTIONS: readonly AdminPageAction[] = [
  {
    id: "sync-account",
    label: "同步账户",
    permission: "account:account:write",
    onSelect() {},
  },
  {
    id: "cancel-contest",
    label: "取消比赛",
    permission: "contest:contest:write",
    onSelect() {},
  },
  { id: "inspect", label: "查看诊断", onSelect() {} },
];

function renderCommandMenu(
  overrides: Partial<AdminCommandMenuProps> = {},
): string {
  const props: AdminCommandMenuProps = {
    open: true,
    onOpenChange() {},
    principal: ACCOUNT_ONLY_PRINCIPAL,
    theme: "dark",
    onToggleTheme() {},
    routes: COMMAND_ROUTES,
    pageActions: PAGE_ACTIONS,
    ...overrides,
  };
  return renderSsr(createElement(AdminCommandMenu, props));
}

test("CommandMenu：只列当前管理员有权限的页面与当前页操作", () => {
  const html = renderCommandMenu();
  // 有权限：账户管理页、无权限要求的操作、全局主题切换。
  assert.match(html, /账户管理/);
  assert.match(html, /查看诊断/);
  assert.match(html, /切换到亮色主题/);
  // 无权限：比赛管理页、需要 account:write / contest:write 的操作。
  assert.doesNotMatch(html, /比赛管理/);
  assert.doesNotMatch(html, /同步账户/);
  assert.doesNotMatch(html, /取消比赛/);

  assert.match(html, /data-heading="页面跳转"/);
  assert.match(html, /data-heading="当前页操作"/);
  assert.match(html, /data-heading="全局动作"/);
  assert.match(html, /placeholder="搜索页面或操作"/);
});

test("CommandMenu：换权限后只换出对应页面/操作；亮色主题切到暗色文案", () => {
  const contests = renderCommandMenu({
    principal: CONTEST_ONLY_PRINCIPAL,
    theme: "light",
  });
  assert.match(contests, /比赛管理/);
  assert.match(contests, /取消比赛/);
  assert.match(contests, /查看诊断/);
  assert.match(contests, /切换到暗色主题/);
  assert.doesNotMatch(contests, /账户管理/);
  assert.doesNotMatch(contests, /同步账户/);

  // 未登录 / 无权限主体：没有页面与受限操作，但没有权限要求的操作与全局动作仍在。
  const anonymous = renderCommandMenu({
    principal: null,
    theme: "light",
  });
  assert.doesNotMatch(anonymous, /账户管理/);
  assert.doesNotMatch(anonymous, /比赛管理/);
  assert.doesNotMatch(anonymous, /同步账户/);
  assert.doesNotMatch(anonymous, /取消比赛/);
  assert.match(anonymous, /查看诊断/);
  assert.match(anonymous, /切换到暗色主题/);
});

test("CommandMenu：open=false 不渲染面板", () => {
  const closed = renderCommandMenu({ open: false });
  assert.equal(closed, "");
});

// 本文件只更换进程内 UI 模块桩，测试结束后清理，避免影响同进程其他文件。
test.after(() => {
  clearSsrModuleStubs();
});
