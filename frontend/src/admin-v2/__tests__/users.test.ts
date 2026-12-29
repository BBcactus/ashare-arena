/**
 * T2.5 用户管理页（parity #6）测试。
 *
 * 覆盖验收点：
 * - 纯函数：状态标签/文案、客户端筛选（ID 精确 + 用户名/显示名包含）、分页夹页、
 *   不可删除 blocker 原因拼装（禁用原因可见）、删除影响说明原文、停用/启用 toast
 *   保留旧语义「已停用用户 u1，该用户不能再登录」、表单可提交条件、凭据与错误文案；
 * - SSR：列表渲染 / URL `?status=&q=&page=` 状态 / 权限只读；
 * - 四种非就绪态：骨架、错误重试、刷新失败保留旧值（非最新）、刷新中 UpdatingNotice；
 * - 空态区分筛选无匹配与无用户；
 * - 删除项禁用 + 原因可见（行内 + aria-label）；
 * - 弹窗：新建（密码 type="password" + 显示切换、提交禁用）、重置密码（自动/自定义、
 *   吊销 agent 凭据默认勾选）、删除（requireText、impact 原文）、一次性凭据
 *   （只读等宽、复制按钮、吊销提示、不进 URL）；
 * - 错误在弹窗内（role="alert"），不在表下；
 * - 隔离门禁由 `isolation.test.ts` 另行覆盖。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  clearSsrQueries,
  query,
  queryKeyId,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type { PlatformUser } from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// `useAdminMutation` 依赖 sonner；SSR 进程里换成无害桩，避免加载浏览器侧运行时。
stubSsrModule(
  "sonner",
  `export const toast = { success() {}, error() {}, info() {} };
export default toast;`,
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
  const { onOpenAutoFocus, onCloseAutoFocus, ...dom } = rest;
  return h("div", { "data-stub": "sheet-content", ...dom }, children);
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

// 共享 DropdownMenu 内容走 portal 无法在 SSR 看到；换成直出子节点的桩，
// 行操作菜单项（含禁用态与 aria-label）才能被断言。
uiStub(
  "@/components/ui/dropdown-menu",
  `
export function DropdownMenu({ children }) {
  return h(React.Fragment, null, children);
}
export function DropdownMenuTrigger({ children, asChild, ...rest }) {
  return asChild
    ? React.cloneElement(React.Children.only(children), rest)
    : h("button", { type: "button", ...rest }, children);
}
export function DropdownMenuContent({ children, ...rest }) {
  const { align, side, sideOffset, alignOffset, ...dom } = rest;
  return h("div", { "data-stub": "dropdown-content", ...dom }, children);
}
export function DropdownMenuGroup({ children, ...rest }) {
  return h("div", rest, children);
}
export function DropdownMenuLabel({ children, ...rest }) {
  return h("div", rest, children);
}
export function DropdownMenuItem({ children, disabled, onSelect, ...rest }) {
  return h(
    "button",
    {
      type: "button",
      "data-stub": "dropdown-item",
      disabled: disabled || undefined,
      ...rest,
    },
    children,
  );
}
export function DropdownMenuSeparator() {
  return h("hr");
}
`,
);

const model = await import("../pages/users/users-model.ts");
const { UsersPage } = await import("../pages/users/UsersPage.tsx");
const {
  CreateUserDialog,
  ResetPasswordDialog,
  DeleteUserDialog,
  CredentialDialog,
  PasswordField,
} = await import("../pages/users/UserDialogs.tsx");
const { qk } = await import("../api/query-keys.ts");

const USERS_KEY = qk.users.list();

function me(permissions: string[]) {
  return query({
    admin: { id: 1, username: "root", role: "admin" },
    role: { name: "admin" },
    permissions,
    session_id: "sess-1",
  });
}

function user(overrides: Partial<PlatformUser> = {}): PlatformUser {
  return {
    id: "u1",
    principal_id: "p-u1",
    username: "u1",
    display_name: "张三",
    status: "active",
    last_login_at: "2026-12-20T09:30:00+08:00",
    created_at: "2026-12-01T08:00:00+08:00",
    agent_count: 1,
    account_count: 2,
    trades: 0,
    positions: 0,
    ledger: 0,
    entries: 0,
    deletable: true,
    ...overrides,
  };
}

function listData(items: PlatformUser[]) {
  return query({ items, count: items.length });
}

const ACTIVE_USER = user();
const BLOCKED_USER = user({
  id: "u2",
  principal_id: "p-u2",
  username: "blocked",
  display_name: "blocked",
  status: "disabled",
  agent_count: 0,
  account_count: 1,
  trades: 2,
  positions: 1,
  ledger: 0,
  entries: 3,
  deletable: false,
});
const BLOCKED_REASON = "有2 笔成交、1 个持仓、3 条比赛报名，只能停用";

test("users-model：状态口径、副标题与筛选/分页", () => {
  assert.equal(model.userStatusLabel("active"), "正常");
  assert.equal(model.userStatusLabel("disabled"), "已停用");
  assert.equal(model.userStatusLabel("anything"), "已停用");
  assert.equal(model.userStatusTone("active"), "success");
  assert.equal(model.userStatusTone("disabled"), "neutral");
  assert.equal(model.userDisplaySubtitle(ACTIVE_USER), "张三");
  assert.equal(
    model.userDisplaySubtitle(user({ username: "same", display_name: "same" })),
    undefined,
  );
  assert.deepEqual(
    model.USER_STATUS_OPTIONS.map((o: { value: string }) => o.value),
    ["", "active", "disabled"],
  );

  const users = [
    ACTIVE_USER,
    BLOCKED_USER,
    user({ id: "u3", principal_id: "p-u3", username: "alice", display_name: "Alice" }),
  ];
  assert.deepEqual(
    model.filterPlatformUsers(users, { keyword: "", status: "" }).map((u: PlatformUser) => u.id),
    ["u1", "u2", "u3"],
  );
  assert.deepEqual(
    model.filterPlatformUsers(users, { keyword: "", status: "disabled" }).map((u: PlatformUser) => u.id),
    ["u2"],
  );
  assert.deepEqual(
    model.filterPlatformUsers(users, { keyword: "ALICE", status: "" }).map((u: PlatformUser) => u.id),
    ["u3"],
  );
  assert.deepEqual(
    model.filterPlatformUsers(users, { keyword: "张", status: "" }).map((u: PlatformUser) => u.id),
    ["u1"],
  );
  // ID 走精确匹配，不误伤子串
  const idOnly = user({
    id: "user-999",
    principal_id: "p-999",
    username: "bob",
    display_name: "Bob",
  });
  assert.deepEqual(
    model.filterPlatformUsers([idOnly], { keyword: "user-9", status: "" }),
    [],
  );
  assert.deepEqual(
    model
      .filterPlatformUsers([idOnly], { keyword: "user-999", status: "" })
      .map((u: PlatformUser) => u.id),
    ["user-999"],
  );

  const many = Array.from({ length: 21 }, (_, i) =>
    user({ id: `u${i + 1}`, principal_id: `p${i + 1}`, username: `user${i + 1}` }),
  );
  const page1 = model.paginatePlatformUsers(many, 1, 20);
  assert.equal(page1.total, 21);
  assert.equal(page1.pageCount, 2);
  assert.equal(page1.items.length, 20);
  const page2 = model.paginatePlatformUsers(many, 2, 20);
  assert.equal(page2.page, 2);
  assert.equal(page2.items.length, 1);
  assert.equal(page2.items[0].id, "u21");
  // 越界页码夹到最后一页，不显示假空态
  const clamped = model.paginatePlatformUsers(many, 99, 20);
  assert.equal(clamped.page, 2);
  assert.equal(clamped.items.length, 1);
  const empty = model.paginatePlatformUsers([], 3, 20);
  assert.equal(empty.page, 1);
  assert.equal(empty.pageCount, 1);
  assert.equal(empty.items.length, 0);
});

test("users-model：删除 blocker 原因、impact 原文与停用/启用 toast", () => {
  assert.equal(model.deleteBlockerReason(ACTIVE_USER), "");
  assert.equal(model.deleteBlockedText(ACTIVE_USER), undefined);
  assert.equal(model.deleteBlockerReason(BLOCKED_USER), "2 笔成交、1 个持仓、3 条比赛报名");
  assert.equal(model.deleteBlockedText(BLOCKED_USER), BLOCKED_REASON);

  const tradesOnly = user({ trades: 1, deletable: false });
  assert.equal(model.deleteBlockedText(tradesOnly), "有1 笔成交，只能停用");
  assert.equal(
    model.deleteBlockerReason(user({ ledger: 2, entries: 4, deletable: false })),
    "2 条资金流水、4 条比赛报名",
  );
  assert.equal(model.deleteBlockedText(user({ deletable: false })), "有历史记录，只能停用");

  assert.equal(
    model.deleteImpactText(BLOCKED_USER),
    "不可恢复：名下 0 个 agent、1 个账户，连同会话、笔记、绑定一起清掉。有成交、持仓、资金流水或比赛报名的账号不能删，只能停用。",
  );

  // 验收：旧语义「已停用用户 u1，该用户不能再登录」保留
  assert.deepEqual(model.planStatusToggle(ACTIVE_USER), {
    nextStatus: "disabled",
    actionLabel: "停用",
    successToast: "已停用用户 u1，该用户不能再登录",
  });
  assert.deepEqual(model.planStatusToggle(BLOCKED_USER), {
    nextStatus: "active",
    actionLabel: "启用",
    successToast: "已启用用户 blocked，可以重新登录",
  });
});

test("users-model：表单可提交条件、凭据与错误/成功文案", () => {
  assert.equal(model.canSubmitCreateUser("ab", ""), false);
  assert.equal(model.canSubmitCreateUser("abc", ""), true);
  assert.equal(model.canSubmitCreateUser("  abc  ", "1234567"), false);
  assert.equal(model.canSubmitCreateUser("abc", "12345678"), true);
  assert.equal(model.canSubmitCreateUser("abc", "x".repeat(129)), false);

  assert.equal(model.canSubmitResetPassword("auto", ""), true);
  assert.equal(model.canSubmitResetPassword("custom", "1234567"), false);
  assert.equal(model.canSubmitResetPassword("custom", "12345678"), true);
  assert.equal(model.canSubmitResetPassword("custom", "x".repeat(129)), false);

  assert.deepEqual(model.credentialFromCreate("u1", "Tmp-12345"), {
    username: "u1",
    password: "Tmp-12345",
    generated: true,
    agentCredentialsRevoked: false,
  });
  assert.equal(model.credentialTitle(true), "临时密码");
  assert.equal(model.credentialTitle(false), "密码已更新");
  assert.equal(
    model.credentialDescription("u1"),
    "u1 的新密码，关闭后不再显示。",
  );
  assert.equal(
    model.CREDENTIAL_REVOKED_NOTICE,
    "该用户名下 agent 的 apikey 与未兑换配对码已失效，需要重新接入。",
  );

  assert.equal(model.createUserSuccessToast("u1"), "已创建用户 u1");
  assert.equal(model.deleteUserSuccessToast("u1"), "已删除用户 u1");
  assert.equal(model.unlockUserSuccessToast("u1"), "已解锁用户 u1，可以重新登录");
  assert.equal(model.createUserErrorText(new Error("boom")), "创建用户失败：boom");
  assert.equal(model.resetPasswordErrorText(new Error("boom")), "重置密码失败：boom");
  assert.equal(model.deleteUserErrorText(new Error("boom")), "删除失败：boom");
  assert.equal(
    model.statusToggleErrorText("停用", "u1", new Error("boom")),
    "停用失败（u1）：boom",
  );
  assert.equal(model.unlockUserErrorText("u1", new Error("boom")), "解锁失败（u1）：boom");
});

test("UsersPage：列表、读写权限、禁用删除原因可见与行操作菜单", () => {
  const html = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData([ACTIVE_USER, BLOCKED_USER])],
    ],
  });

  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.match(html, /<h1[^>]*>用户管理<\/h1>/);
  assert.match(html, /新建用户/);
  assert.match(html, /<svg[^>]*aria-hidden="true"[^>]*>.*?<\/svg>新建用户/);
  assert.match(html, /平台用户<span[^>]*>2<\/span>/);
  // 列表字段
  assert.match(html, /张三/);
  assert.match(html, />u1</);
  assert.match(html, />正常</);
  assert.match(html, />已停用</);
  assert.match(html, /2026-12-20 09:30/);
  assert.match(html, /2026-12-01/);
  // 筛选分面（默认全部）
  assert.match(html, /aria-pressed="true"[^>]*>全部<\/button>/);
  assert.match(html, />正常<\/button>/);
  assert.match(html, />已停用<\/button>/);

  // 不可删除原因：行内可见 + 菜单项 aria-label（供读屏）
  assert.match(html, /data-slot="user-delete-blocked"[^>]*>不能删除：有2 笔成交、1 个持仓、3 条比赛报名，只能停用</);
  assert.match(
    html,
    /<button[^>]*data-stub="dropdown-item"[^>]*disabled=""[^>]*title="有2 笔成交、1 个持仓、3 条比赛报名，只能停用"[^>]*aria-label="删除（有2 笔成交、1 个持仓、3 条比赛报名，只能停用）"[^>]*>删除<\/button>/,
  );
  // 可删除用户的删除项无 disabled / title
  assert.match(
    html,
    /<button[^>]*data-stub="dropdown-item"[^>]*>删除<\/button>/,
  );
  // 行操作菜单项
  assert.match(html, /aria-label="用户 u1 的操作"/);
  assert.match(html, />修改密码</);
  assert.match(html, />解锁</);
  assert.match(html, />停用</);
  assert.match(html, />启用</);
  // 错误只在弹窗内，不在表下
  assert.equal(html.includes("创建用户失败："), false);
  assert.equal(html.includes("重置密码失败："), false);
  assert.equal(html.includes("删除失败："), false);
});

test("UsersPage：URL 状态 ?status=&q=&page= 驱动筛选与分页", () => {
  const many = Array.from({ length: 21 }, (_, i) =>
    user({
      id: `u${i + 1}`,
      principal_id: `p${i + 1}`,
      username: `user${i + 1}`,
      display_name: `user${i + 1}`,
    }),
  );
  const queries = (items: PlatformUser[]) =>
    [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData(items)],
    ] as const;

  // status=disabled
  const disabledHtml = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users?status=disabled"],
    queries: [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData([ACTIVE_USER, BLOCKED_USER])],
    ],
  });
  assert.match(disabledHtml, /aria-pressed="true"[^>]*>已停用<\/button>/);
  assert.equal(disabledHtml.includes("张三"), false);
  assert.match(disabledHtml, />blocked</);

  // q=blocked
  const keywordHtml = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users?q=blocked"],
    queries: [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData([ACTIVE_USER, BLOCKED_USER])],
    ],
  });
  assert.equal(keywordHtml.includes("张三"), false);
  assert.match(keywordHtml, />blocked</);

  // 筛选无匹配 → 空态含关键词 + 清除筛选
  const noMatch = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users?q=nobody"],
    queries: [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData([ACTIVE_USER, BLOCKED_USER])],
    ],
  });
  assert.match(noMatch, /没有匹配「nobody」的用户/);
  assert.match(noMatch, /清除筛选/);

  // page=2 只展示第二页
  const page2 = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users?page=2"],
    queries: queries(many),
  });
  assert.match(page2, />user21</);
  assert.equal(page2.includes(">user1<"), false);

  // page 越界夹到最后一页而非空态
  const clamped = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users?page=99"],
    queries: queries(many),
  });
  assert.match(clamped, />user21</);
});

test("UsersPage：无写权限时只读（无新建/行操作）并给出可见原因", () => {
  const html = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read"])],
      [USERS_KEY, listData([ACTIVE_USER])],
    ],
  });
  assert.equal(html.includes("新建用户"), false);
  assert.equal(html.includes("修改密码"), false);
  assert.equal(html.includes("的操作"), false);
  assert.match(
    html,
    /data-slot="users-readonly-notice"[^>]*>当前管理员缺少写权限（identity:user:write），只能查看用户列表。</,
  );
});

test("UsersPage：首载骨架 / 加载错误重试 / 刷新失败保留旧值 / 刷新中提示 / 无用户空态", () => {
  // 首载骨架
  const loading = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read"])],
      [USERS_KEY, query(undefined, { isLoading: true, isPending: true, status: "pending" })],
    ],
  });
  assert.match(loading, /尚未更新/);
  assert.match(loading, /role="status"/);

  // 首载错误 + 重试
  const errored = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read"])],
      [
        USERS_KEY,
        query(undefined, {
          error: new Error("boom"),
          status: "error",
          isLoading: false,
          isPending: false,
          isError: true,
          isSuccess: false,
        }),
      ],
    ],
  });
  assert.match(errored, /boom/);
  assert.match(errored, />重试<\/button>/);

  // 刷新失败但保留旧数据
  const stale = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read"])],
      [
        USERS_KEY,
        query(listData([ACTIVE_USER]).data, {
          error: new Error("boom"),
          isFetching: false,
          isError: true,
        }),
      ],
    ],
  });
  assert.match(stale, /张三/);
  assert.match(stale, /刷新失败，当前显示的是上次结果：boom/);
  assert.match(stale, />非最新</);

  // 刷新中提示
  const updating = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read"])],
      [USERS_KEY, query(listData([ACTIVE_USER]).data, { isFetching: true })],
    ],
  });
  assert.match(updating, /张三/);
  assert.match(updating, /data-slot="updating-notice"/);

  // 无任何用户
  const none = renderSsr(createElement(UsersPage), {
    initialEntries: ["/admin-v2/users"],
    queries: [
      [["admin", "me"], me(["identity:user:read", "identity:user:write"])],
      [USERS_KEY, listData([])],
    ],
  });
  assert.match(none, /还没有用户/);
});

test("CreateUserDialog：密码 type=password + 显示切换、提交禁用、错误在框内", () => {
  const html = renderSsr(
    createElement(CreateUserDialog, {
      open: true,
      onOpenChange: () => {},
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="form-dialog"/);
  assert.match(html, />新建用户</);
  assert.match(html, /密码留空自动生成，只显示一次。/);
  assert.match(html, /<label[^>]*for="user-username"/);
  assert.match(html, /<label[^>]*for="user-display-name"/);
  assert.match(html, /<label[^>]*for="user-password"/);
  assert.match(html, /<input[^>]*type="password"[^>]*id="user-password"/);
  assert.match(html, /id="user-password"[^>]*autoComplete="new-password"/);
  assert.match(html, /placeholder="留空自动生成"/);
  assert.match(html, /3–32 个字符，创建后不可改名。/);
  // 显示切换按钮
  assert.match(html, /<button[^>]*type="button"[^>]*aria-label="显示密码"/);
  assert.match(html, /aria-label="显示密码"[^>]*aria-pressed="false"/);
  assert.match(html, /aria-controls="user-password"/);
  // 用户名未填满足 3 位 → 提交按钮禁用
  assert.match(html, /<button[^>]*type="submit"[^>]*disabled=""[^>]*>创建<\/button>/);
  // 关闭时不渲染内容（凭据不残留）
  const closed = renderSsr(
    createElement(CreateUserDialog, {
      open: false,
      onOpenChange: () => {},
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("PasswordField：可切换明文/密文与退化禁用", () => {
  const field = renderSsr(
    createElement(PasswordField, {
      id: "demo-password",
      label: "新密码",
      value: "secret-123",
      onChange: () => {},
      required: true,
      hint: "至少 8 位",
      placeholder: "至少 8 位",
    }),
    { router: false },
  );
  assert.match(field, /<input[^>]*type="password"[^>]*id="demo-password"/);
  assert.match(field, /aria-label="显示密码"/);
  assert.match(field, /aria-describedby="demo-password-hint"/);
  assert.match(field, /至少 8 位/);
  assert.match(field, /（必填）/);
});

test("ResetPasswordDialog：自动/自定义、吊销 agent 凭据默认勾选、错误在框内", () => {
  const html = renderSsr(
    createElement(ResetPasswordDialog, {
      target: ACTIVE_USER,
      onOpenChange: () => {},
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="form-dialog"/);
  assert.match(html, />修改密码</);
  assert.match(html, />u1</);
  assert.match(html, /提交后生成随机密码，只显示一次。/);
  assert.match(html, />自动生成</);
  assert.match(html, />自定义</);
  // 默认勾选吊销 agent 凭据，并说明影响
  assert.match(
    html,
    /<input[^>]*type="checkbox"[^>]*id="user-revoke-agent-credentials"[^>]*checked=""/,
  );
  assert.match(html, /同时吊销该用户所有 agent 凭据/);
  assert.match(html, /勾选后名下所有 apikey 与未兑换配对码立即失效，agent 需要重新接入；取消只让登录会话失效。/);
  // 默认自动生成，提交可用
  assert.match(html, /<button[^>]*type="submit"[^>]*>确认<\/button>/);
  assert.equal(
    /<button[^>]*type="submit"[^>]*disabled=""/.test(html),
    false,
  );
});

test("DeleteUserDialog：requireText 输用户名确认 + impact 原文", () => {
  const html = renderSsr(
    createElement(DeleteUserDialog, {
      target: BLOCKED_USER,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="confirm-dialog"/);
  assert.match(html, />删除 blocked</);
  assert.match(
    html,
    /不可恢复：名下 0 个 agent、1 个账户，连同会话、笔记、绑定一起清掉。有成交、持仓、资金流水或比赛报名的账号不能删，只能停用。/,
  );
  assert.match(html, /输入 <span[^>]*>blocked<\/span> 确认/);
  assert.match(html, /placeholder="blocked"/);
  // 未输入确认文本 → 删除按钮禁用
  assert.match(
    html,
    /<button[^>]*type="button"[^>]*disabled=""[^>]*>删除<\/button>/,
  );

  const closed = renderSsr(
    createElement(DeleteUserDialog, { target: null, onOpenChange: () => {} }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("CredentialDialog：一次性凭据只读展示、复制、吊销提示、关闭清空", () => {
  const generated = renderSsr(
    createElement(CredentialDialog, {
      credential: {
        username: "u1",
        password: "Tmp-Secret-9876",
        generated: true,
        agentCredentialsRevoked: false,
      },
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(generated, />临时密码</);
  assert.match(generated, /u1 的新密码，关闭后不再显示。/);
  assert.match(
    generated,
    /<input[^>]*data-slot="credential-password"[^>]*readonly=""/,
  );
  assert.match(generated, /value="Tmp-Secret-9876"/);
  assert.match(generated, /aria-label="一次性密码"/);
  assert.match(generated, /font-mono/);
  assert.match(generated, /复制密码/);
  assert.equal(generated.includes("apikey 与未兑换配对码已失效"), false);
  // 一次性密码只出现在输入框，不进任何链接/属性地址
  assert.equal(generated.includes("Tmp-Secret-9876"), true);
  assert.equal(generated.split("Tmp-Secret-9876").length - 1, 1);
  assert.equal(generated.includes("href="), false);

  const custom = renderSsr(
    createElement(CredentialDialog, {
      credential: {
        username: "u1",
        password: "Custom-Pass-1",
        generated: false,
        agentCredentialsRevoked: true,
      },
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(custom, />密码已更新</);
  assert.match(custom, /该用户名下 agent 的 apikey 与未兑换配对码已失效，需要重新接入。/);

  const closed = renderSsr(
    createElement(CredentialDialog, { credential: null, onOpenChange: () => {} }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("USERS_KEY 与页面使用的查询键一致", () => {
  assert.equal(
    queryKeyId(qk.users.list()),
    '["admin-v2","users","list",{}]',
  );
});

test.after(() => {
  clearSsrModuleStubs();
  clearSsrQueries();
});
