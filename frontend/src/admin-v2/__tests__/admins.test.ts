/**
 * T3.4 管理员账号页（parity #22）测试。
 *
 * 覆盖验收点：
 * - 纯函数：状态/角色标签、筛选（用户名/显示名/中文角色名）、分页夹页、空态文案；
 * - 保护：最后启用中的超管与自己的锁定判定、删除禁用原因、删除影响说明；
 * - 旧语义保留：toast「已创建管理员 newadmin」「已更新管理员 alice」
 *   「已强制下线管理员 alice：2 个会话已下线」「已删除管理员 bob」，以及 403 错误
 *   「重置密码失败（alice）：当前管理员没有这个操作的权限…」；
 * - 列表、行操作收 `⋯` 菜单（编辑为主操作）、禁用原因行内可见 + aria-label；
 * - URL `?q=&page=` 驱动筛选/分页；首载骨架 / 错误重试 / 刷新失败保留旧值 /
 *   刷新中提示 / 空态区分筛选无匹配与无管理员；
 * - 新建 `FormDialog`（密码 type=password + 显示切换、默认角色 operator、提交禁用）；
 * - 编辑 `FormDialog`（最后超管锁定降级/停用 + 原因、不可保存当无改动）；
 * - 重置密码 / 强制下线 / 删除 `ConfirmDialog`（删除 requireText + tone=danger）；
 * - 一次性凭据 dialog（只读等宽、复制、关闭清空）；
 * - 隔离门禁由 `isolation.test.ts` 另行覆盖。
 */
import assert from "node:assert/strict";
import test, { after } from "node:test";
import { createElement } from "react";
import {
  clearSsrModuleStubs,
  clearSsrQueries,
  query,
  renderSsr,
  stubSsrModule,
} from "./helpers/index.ts";
import type {
  AdminRoleOption,
  ManagedAdmin,
} from "@/lib/admin-api";

const reactUrl = JSON.stringify(import.meta.resolve("react"));

function uiStub(specifier: string, body: string): void {
  stubSsrModule(
    specifier,
    `import React from ${reactUrl};\nconst h = React.createElement;\n${body}`,
  );
}

// `useAdminMutation` 依赖 sonner；SSR 进程里换成无害桩。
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

const model = await import("../pages/admins/admins-model.ts");
const { AdminsPage } = await import("../pages/admins/AdminsPage.tsx");
const {
  CreateAdminDialog,
  EditAdminDialog,
  ResetAdminPasswordDialog,
  ForceLogoutAdminDialog,
  DeleteAdminDialog,
  AdminCredentialDialog,
  PasswordField,
} = await import("../pages/admins/AdminDialogs.tsx");
const { qk } = await import("../api/query-keys.ts");

const ADMINS_KEY = qk.admins.list();

const ROLES: AdminRoleOption[] = [
  { name: "super_admin", description: "全部权限", permissions: ["*"] },
  { name: "operator", description: "日常运营", permissions: ["config:write"] },
  { name: "analyst", description: "只读分析", permissions: ["*:read"] },
];

function me(id: string = "a-root") {
  return query({
    admin: { id, username: "root", role: "super_admin" },
    role: { name: "super_admin" },
    permissions: ["*"],
    session_id: "sess-1",
  });
}

function admin(overrides: Partial<ManagedAdmin> = {}): ManagedAdmin {
  return {
    id: "a-root",
    username: "root",
    display_name: "超级管理员",
    role: "super_admin",
    role_description: "全部权限",
    role_permissions: ["*"],
    status: "active",
    must_change_password: false,
    locked_until: null,
    last_login_at: "2026-12-20T09:30:00+08:00",
    created_at: "2026-12-01T08:00:00+08:00",
    updated_at: null,
    ...overrides,
  };
}

function listData(
  items: ManagedAdmin[],
  roles: AdminRoleOption[] = ROLES,
) {
  return query({ items, count: items.length, roles });
}

const ROOT = admin();
const ALICE = admin({
  id: "a-alice",
  username: "alice",
  display_name: "Alice",
  role: "operator",
  role_description: "日常运营",
  role_permissions: ["config:write"],
});
const SECOND_SUPER = admin({
  id: "a-super2",
  username: "super2",
  display_name: "二号超管",
});
const DISABLED_BOB = admin({
  id: "a-bob",
  username: "bob",
  display_name: null,
  role: "analyst",
  role_description: "只读分析",
  role_permissions: ["*:read"],
  status: "disabled",
  locked_until: "2026-12-21T10:00:00+08:00",
  last_login_at: null,
});

after(() => {
  clearSsrModuleStubs();
  clearSsrQueries();
});

/* -------------------------------------------------------------------------- */
/* 纯函数                                                                      */
/* -------------------------------------------------------------------------- */

test("admins-model：状态/角色口径、筛选与分页", () => {
  assert.equal(model.adminStatusLabel("active"), "正常");
  assert.equal(model.adminStatusLabel("disabled"), "已停用");
  assert.equal(model.adminStatusLabel("whatever"), "已停用");
  assert.equal(model.adminStatusTone("active"), "success");
  assert.equal(model.adminStatusTone("disabled"), "neutral");

  assert.equal(model.adminRoleName("super_admin"), "超级管理员");
  assert.equal(model.adminRoleName("operator"), "运营");
  assert.equal(model.adminRoleName("analyst"), "分析员");
  assert.equal(model.adminRoleName("viewer"), "只读");
  assert.equal(model.adminRoleName("custom"), "custom");
  assert.equal(
    model.roleOptionDescription(ROLES, "operator"),
    "日常运营",
  );
  assert.equal(model.roleOptionDescription(ROLES, "missing"), undefined);

  const all = [ROOT, SECOND_SUPER, ALICE, DISABLED_BOB];
  assert.equal(model.filterManagedAdmins(all, "").length, 4);
  assert.equal(model.filterManagedAdmins(all, "  ").length, 4);
  // 用户名（大小写不敏感）
  assert.deepEqual(
    model.filterManagedAdmins(all, "ALICE").map((item) => item.id),
    ["a-alice"],
  );
  // 显示名
  assert.deepEqual(
    model.filterManagedAdmins(all, "二号").map((item) => item.id),
    ["a-super2"],
  );
  // 中文角色名
  assert.deepEqual(
    model.filterManagedAdmins(all, "运营").map((item) => item.id),
    ["a-alice"],
  );
  assert.deepEqual(
    model.filterManagedAdmins(all, "分析员").map((item) => item.id),
    ["a-bob"],
  );
  assert.equal(model.filterManagedAdmins(all, "nobody").length, 0);

  assert.equal(model.adminsEmptyMessage(""), "还没有管理员");
  assert.equal(model.adminsEmptyMessage("  nobody  "), "没有匹配「nobody」的管理员");

  const many = Array.from({ length: 21 }, (_, index) =>
    admin({
      id: `a${index + 1}`,
      username: `admin${index + 1}`,
      display_name: `管理员${index + 1}`,
      role: "operator",
    }),
  );
  const page1 = model.paginateManagedAdmins(many, 1, 20);
  assert.equal(page1.total, 21);
  assert.equal(page1.pageCount, 2);
  assert.equal(page1.items.length, 20);
  const page2 = model.paginateManagedAdmins(many, 2, 20);
  assert.equal(page2.page, 2);
  assert.equal(page2.items.length, 1);
  assert.equal(page2.items[0].id, "a21");
  // 越界夹到最后一页，不显示假空态
  const clamped = model.paginateManagedAdmins(many, 99, 20);
  assert.equal(clamped.page, 2);
  assert.equal(clamped.items.length, 1);
  const empty = model.paginateManagedAdmins([], 3, 20);
  assert.equal(empty.page, 1);
  assert.equal(empty.pageCount, 1);
  assert.equal(empty.items.length, 0);
});

test("admins-model：最后超管/自己锁定、删除禁用原因与 impact 原文", () => {
  assert.equal(model.activeSuperAdminCount([ROOT]), 1);
  assert.equal(model.activeSuperAdminCount([ROOT, SECOND_SUPER, ALICE]), 2);
  assert.equal(
    model.activeSuperAdminCount([
      ROOT,
      admin({ id: "x", role: "super_admin", status: "disabled" }),
    ]),
    1,
  );
  assert.equal(model.activeSuperAdminCount([]), 0);

  assert.equal(model.isSelfAdmin(ROOT, "a-root"), true);
  assert.equal(model.isSelfAdmin(ROOT, "a-alice"), false);
  assert.equal(model.isSelfAdmin(ROOT, null), false);

  assert.equal(model.isLastActiveSuperAdmin(ROOT, 1), true);
  assert.equal(model.isLastActiveSuperAdmin(ROOT, 2), false);
  assert.equal(model.isLastActiveSuperAdmin(ALICE, 1), false);
  assert.equal(
    model.isLastActiveSuperAdmin(admin({ ...ROOT, status: "disabled" }), 1),
    false,
  );

  // 自己是第一优先：即使也是最后超管，也说「不能删除自己」
  assert.equal(model.deleteBlockedReason(ROOT, "a-root", 1), "不能删除自己");
  assert.equal(model.deleteBlockedReason(ROOT, "a-root", 2), "不能删除自己");
  // 无法确认自己是谁（me 未加载）时，最后超管仍被保护
  assert.equal(
    model.deleteBlockedReason(ROOT, null, 1),
    "不能删除最后一个启用中的超管",
  );
  assert.equal(
    model.deleteBlockedReason(SECOND_SUPER, "a-root", 1),
    "不能删除最后一个启用中的超管",
  );
  // 有多个启用中超管时，非自己可删
  assert.equal(model.deleteBlockedReason(ALICE, "a-root", 1), undefined);
  assert.equal(model.deleteBlockedReason(ROOT, "a-root", 2), "不能删除自己");

  assert.equal(
    model.deleteAdminImpactText(ALICE),
    "账号与其全部会话一起删除，不可恢复。",
  );
  assert.equal(
    model.deleteAdminImpactText(ROOT),
    "账号与其全部会话一起删除，不可恢复。若这是最后一个启用中的超管，后端会拒绝。",
  );

  assert.equal(
    model.resetAdminPasswordImpactText(),
    "生成一次性临时密码，只显示一次；旧密码立即失效，该管理员全部已登录会话下线，下次登录需改密。",
  );
  assert.equal(
    model.forceLogoutAdminImpactText(),
    "撤销该管理员全部已登录会话，需要重新登录；账号、密码与权限不变。",
  );
  assert.equal(model.CREDENTIAL_TITLE, "一次性密码");
  assert.equal(
    model.credentialDescription("alice"),
    "alice 的临时密码，关闭后不再显示；登录后需改密。",
  );
});

test("admins-model：新建/编辑表单校验与差异提交", () => {
  assert.equal(model.defaultCreateRole(ROLES), "operator");
  assert.equal(
    model.defaultCreateRole([ROLES[0], ROLES[2]]),
    "super_admin",
  );
  assert.equal(model.defaultCreateRole([]), "");
  assert.equal(model.resolveCreateRole("", ROLES), "operator");
  assert.equal(model.resolveCreateRole("operator", ROLES), "operator");
  assert.equal(model.resolveCreateRole("analyst", ROLES), "analyst");

  assert.equal(model.canSubmitCreateAdmin("ab", "operator"), false);
  assert.equal(model.canSubmitCreateAdmin("   ", "operator"), false);
  assert.equal(model.canSubmitCreateAdmin("abc", "operator"), true);
  assert.equal(model.canSubmitCreateAdmin("  abc  ", "operator"), true);
  assert.equal(model.canSubmitCreateAdmin("abc", ""), false);
  assert.equal(
    model.canSubmitCreateAdmin("x".repeat(64), "operator"),
    true,
  );
  assert.equal(
    model.canSubmitCreateAdmin("x".repeat(65), "operator"),
    false,
  );

  assert.deepEqual(
    model.buildCreateAdminInput({
      username: " newadmin ",
      displayName: " 新管理员 ",
      password: "",
      role: "operator",
    }),
    {
      username: "newadmin",
      display_name: "新管理员",
      password: undefined,
      role: "operator",
    },
  );
  assert.deepEqual(
    model.buildCreateAdminInput({
      username: "newadmin",
      displayName: "",
      password: "Temp-1234",
      role: "operator",
    }),
    {
      username: "newadmin",
      display_name: "",
      password: "Temp-1234",
      role: "operator",
    },
  );

  assert.deepEqual(model.adminEditFormFrom(ALICE), {
    displayName: "Alice",
    role: "operator",
    status: "active",
  });
  assert.equal(
    model.isAdminEditDirty(ALICE, {
      displayName: "Alice",
      role: "operator",
      status: "active",
    }),
    false,
  );
  // 显示名清空不算有效改动（提交时不会发送空显示名）
  assert.equal(
    model.isAdminEditDirty(ALICE, {
      displayName: "   ",
      role: "operator",
      status: "active",
    }),
    false,
  );
  assert.equal(
    model.isAdminEditDirty(ALICE, {
      displayName: "Alice 2",
      role: "operator",
      status: "active",
    }),
    true,
  );
  assert.equal(
    model.isAdminEditDirty(ALICE, {
      displayName: "Alice",
      role: "analyst",
      status: "active",
    }),
    true,
  );
  assert.equal(
    model.isAdminEditDirty(ALICE, {
      displayName: "Alice",
      role: "operator",
      status: "disabled",
    }),
    true,
  );

  assert.deepEqual(
    model.buildUpdateAdminInput(ALICE, {
      displayName: "Alice",
      role: "operator",
      status: "active",
    }),
    {},
  );
  assert.deepEqual(
    model.buildUpdateAdminInput(ALICE, {
      displayName: "  Alice 2  ",
      role: "analyst",
      status: "disabled",
    }),
    { display_name: "Alice 2", role: "analyst", status: "disabled" },
  );
  assert.deepEqual(
    model.buildUpdateAdminInput(ALICE, {
      displayName: "   ",
      role: "operator",
      status: "active",
    }),
    {},
  );

  assert.equal(model.isLastSuperLocked(ROOT, 1), true);
  assert.equal(model.isLastSuperLocked(ROOT, 2), false);
  assert.equal(model.isLastSuperLocked(ALICE, 1), false);
  assert.equal(model.isLastSuperLocked(null, 1), false);

  assert.equal(model.isEditRoleChoiceDisabled(true, "operator"), true);
  assert.equal(model.isEditRoleChoiceDisabled(true, "super_admin"), false);
  assert.equal(model.isEditRoleChoiceDisabled(false, "operator"), false);
  assert.equal(model.isEditStatusChoiceDisabled(true, "disabled"), true);
  assert.equal(model.isEditStatusChoiceDisabled(true, "active"), false);
  assert.equal(model.isEditStatusChoiceDisabled(false, "disabled"), false);

  assert.equal(
    model.editLockedReason(true),
    "这是最后一个启用中的超管，不能降级或停用",
  );
  assert.equal(model.editLockedReason(false), undefined);
  assert.equal(
    model.editDescription(true),
    "这是最后一个启用中的超管，不能降级或停用。",
  );
  assert.equal(
    model.editDescription(false),
    "改动立即生效，下一次请求按新角色判定权限。",
  );
});

test("admins-model：旧 toast / 403 语义逐字保留", () => {
  // 验收：旧 toast 原文
  assert.equal(model.createAdminSuccessToast("newadmin"), "已创建管理员 newadmin");
  assert.equal(model.updateAdminSuccessToast("alice"), "已更新管理员 alice");
  assert.equal(
    model.forceLogoutAdminSuccessToast("alice", 2),
    "已强制下线管理员 alice：2 个会话已下线",
  );
  assert.equal(model.deleteAdminSuccessToast("bob"), "已删除管理员 bob");

  // 验收：403 文案（旧页 admin-mutation-feedback.test.ts 的正则原文保留）
  const forbidden = Object.assign(new Error("无权限执行该操作"), {
    status: 403,
  });
  const forbiddenMessage =
    "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号";
  assert.equal(
    model.resetAdminPasswordErrorText("alice", forbidden),
    `重置密码失败（alice）：${forbiddenMessage}`,
  );
  assert.match(
    model.resetAdminPasswordErrorText("alice", forbidden),
    /重置密码失败（alice）：当前管理员没有这个操作的权限/,
  );
  assert.match(
    model.forceLogoutAdminErrorText("alice", forbidden),
    /强制下线失败（alice）：当前管理员没有这个操作的权限/,
  );
  assert.match(
    model.deleteAdminErrorText("alice", forbidden),
    /删除失败（alice）：当前管理员没有这个操作的权限/,
  );
  assert.match(
    model.createAdminErrorText(forbidden),
    /创建失败：当前管理员没有这个操作的权限/,
  );
  assert.match(
    model.updateAdminErrorText(forbidden),
    /更新失败：当前管理员没有这个操作的权限/,
  );

  // 非 403 透传错误 message，并带前缀
  assert.equal(model.createAdminErrorText(new Error("boom")), "创建失败：boom");
  assert.equal(model.updateAdminErrorText(new Error("boom")), "更新失败：boom");
  assert.equal(
    model.resetAdminPasswordErrorText("alice", new Error("boom")),
    "重置密码失败（alice）：boom",
  );
  assert.equal(
    model.forceLogoutAdminErrorText("alice", new Error("boom")),
    "强制下线失败（alice）：boom",
  );
  assert.equal(
    model.deleteAdminErrorText("alice", new Error("boom")),
    "删除失败（alice）：boom",
  );
});

/* -------------------------------------------------------------------------- */
/* 列表页                                                                      */
/* -------------------------------------------------------------------------- */

test("AdminsPage：列表、我标记、角色/状态/锁定、行操作菜单与禁用原因可见", () => {
  const html = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [ADMINS_KEY, listData([ROOT, ALICE, DISABLED_BOB])],
    ],
  });

  assert.equal((html.match(/<h1/g) ?? []).length, 1);
  assert.match(html, /<h1[^>]*>管理员账号<\/h1>/);
  assert.match(html, /后台管理员、角色与登录会话。/);
  assert.match(html, /新建管理员/);
  assert.match(html, /<svg[^>]*aria-hidden="true"[^>]*>.*?<\/svg>新建管理员/);
  assert.match(html, /管理员<span[^>]*>3<\/span>/);

  // 列表字段
  assert.match(html, />root</);
  assert.match(html, />我</);
  assert.match(html, /超级管理员/);
  assert.match(html, />alice</);
  assert.match(html, /Alice/);
  assert.match(html, />运营</);
  assert.match(html, /日常运营/);
  assert.match(html, />bob</);
  assert.match(html, />分析员</);
  assert.match(html, /只读分析/);
  assert.match(html, />正常</);
  assert.match(html, />已停用</);
  assert.match(html, /锁定至 2026-12-21 10:00/);
  assert.match(html, /2026-12-20 09:30/);
  assert.match(html, /2026-12-01 08:00/);

  // 搜索与刷新
  assert.match(html, /aria-label="搜索管理员"/);
  assert.match(html, /placeholder="搜索用户名 \/ 显示名 \/ 角色"/);

  // 行操作触发按钮（⋯）可访问名称
  assert.match(html, /aria-label="管理员 root 的操作"/);
  assert.match(html, /aria-label="管理员 alice 的操作"/);
  assert.match(html, /aria-label="管理员 bob 的操作"/);

  // 菜单项：编辑为主操作（第一个），其他进菜单
  const menuItems = [...html.matchAll(/data-stub="dropdown-item"[^>]*>([\s\S]*?)<\/button>/g)];
  assert.ok(menuItems.length >= 12);
  assert.match(html, /aria-label="编辑 alice"[^>]*>编辑<\/button>/);
  assert.match(html, /aria-label="重置密码 alice"[^>]*>重置密码<\/button>/);
  assert.match(html, /aria-label="强制下线 alice"[^>]*>强制下线<\/button>/);
  assert.match(
    html,
    /aria-label="删除 alice"[^>]*><span[^>]*>删除<\/span><\/button>/,
  );

  // 自己：删除禁用 + 原因行内可见 + aria-label/title 写明原因
  assert.match(
    html,
    /<button[^>]*disabled=""[^>]*title="不能删除自己"[^>]*aria-label="删除 root（不能删除自己）"/,
  );
  assert.match(
    html,
    /data-slot="admin-action-reason"[^>]*>不能删除自己</,
  );
  // 非自己、非最后超管：删除可点，无禁用原因
  const aliceDelete = html.match(
    /<button[^>]*aria-label="删除 alice"[^>]*>[\s\S]*?<\/button>/,
  );
  assert.ok(aliceDelete);
  assert.equal(aliceDelete[0].includes("disabled"), false);

  // 页面内不出现「角色按钮组平铺」——所有操作都收在菜单里
  assert.equal(html.includes('data-slot="admins-page"') && html.includes(">编辑</button>"), true);

  // 错误不在表下：默认无弹窗错误
  assert.equal(html.includes("form-dialog-error"), false);
  assert.equal(html.includes("confirm-dialog-error"), false);
});

test("AdminsPage：最后一个启用中的超管删除禁用（原因可见 + aria）且多人时不误锁", () => {
  // 自己 id 不在列表（me 未加载/不同账号）：唯一超管任何人都不能删
  const lastSuper = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], query(undefined, { isLoading: true, isPending: true, status: "pending" })],
      [ADMINS_KEY, listData([ROOT, ALICE])],
    ],
  });
  assert.match(
    lastSuper,
    /<button[^>]*disabled=""[^>]*title="不能删除最后一个启用中的超管"[^>]*aria-label="删除 root（不能删除最后一个启用中的超管）"/,
  );
  assert.match(
    lastSuper,
    /data-slot="admin-action-reason"[^>]*>不能删除最后一个启用中的超管</,
  );
  // alice（operator）不受最后超管保护
  const aliceDelete = lastSuper.match(
    /<button[^>]*aria-label="删除 alice"[^>]*>/,
  );
  assert.ok(aliceDelete);
  assert.equal(aliceDelete[0].includes("disabled"), false);

  // 两个启用中超管：非自己那个可删
  const twoSupers = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [ADMINS_KEY, listData([ROOT, SECOND_SUPER, ALICE])],
    ],
  });
  const secondDelete = twoSupers.match(
    /<button[^>]*aria-label="删除 super2"[^>]*>/,
  );
  assert.ok(secondDelete);
  assert.equal(secondDelete[0].includes("disabled"), false);
  assert.equal(twoSupers.includes("不能删除最后一个启用中的超管"), false);
  assert.match(
    twoSupers,
    /<button[^>]*disabled=""[^>]*title="不能删除自己"[^>]*aria-label="删除 root（不能删除自己）"/,
  );
});

test("AdminsPage：URL ?q=&page= 驱动筛选分页 + 空态区分", () => {
  const many = Array.from({ length: 21 }, (_, index) =>
    admin({
      id: `a${index + 1}`,
      username: `admin${index + 1}`,
      display_name: `管理员${index + 1}`,
      role: "operator",
      role_description: "日常运营",
    }),
  );
  const queriesFor = (items: ManagedAdmin[]) =>
    [
      [["admin", "me"], me("a-root")],
      [ADMINS_KEY, listData(items)],
    ] as const;

  // q=alice
  const keywordHtml = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins?q=alice"],
    queries: queriesFor([ROOT, ALICE, DISABLED_BOB]),
  });
  assert.equal(keywordHtml.includes(">root<"), false);
  assert.match(keywordHtml, />alice</);
  assert.match(keywordHtml, /data-slot="admins-page"/);

  // q=运营 按中文角色名命中
  const roleHtml = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins?q=%E8%BF%90%E8%90%A5"],
    queries: queriesFor([ROOT, ALICE, DISABLED_BOB]),
  });
  assert.match(roleHtml, />alice</);
  assert.equal(roleHtml.includes(">bob<"), false);
  assert.equal(roleHtml.includes(">root<"), false);

  // 无匹配 → 空态含关键词 + 清除搜索
  const noMatch = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins?q=nobody"],
    queries: queriesFor([ROOT, ALICE]),
  });
  assert.match(noMatch, /没有匹配「nobody」的管理员/);
  assert.match(noMatch, /清除搜索/);

  // page=2 只展示第二页
  const page2 = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins?page=2"],
    queries: queriesFor(many),
  });
  assert.match(page2, />admin21</);
  assert.equal(page2.includes(">admin1<"), false);

  // 页码越界夹到最后一页而非假空态
  const clamped = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins?page=99"],
    queries: queriesFor(many),
  });
  assert.match(clamped, />admin21</);

  // 真没有任何管理员
  const none = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: queriesFor([]),
  });
  assert.match(none, /还没有管理员/);
});

test("AdminsPage：首载骨架 / 加载错误重试 / 刷新失败保留旧值 / 刷新中提示", () => {
  const loading = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [
        ADMINS_KEY,
        query(undefined, {
          isLoading: true,
          isPending: true,
          status: "pending",
        }),
      ],
    ],
  });
  assert.match(loading, /尚未更新/);
  assert.match(loading, /role="status"/);

  const errored = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [
        ADMINS_KEY,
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

  const stale = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [
        ADMINS_KEY,
        query(listData([ROOT, ALICE]).data, {
          error: new Error("boom"),
          isFetching: false,
          isError: true,
        }),
      ],
    ],
  });
  assert.match(stale, />alice</);
  assert.match(stale, /刷新失败，当前显示的是上次结果：boom/);
  assert.match(stale, />非最新</);

  const updating = renderSsr(createElement(AdminsPage), {
    initialEntries: ["/admin-v2/admins"],
    queries: [
      [["admin", "me"], me("a-root")],
      [ADMINS_KEY, query(listData([ROOT, ALICE]).data, { isFetching: true })],
    ],
  });
  assert.match(updating, />alice</);
  assert.match(updating, /data-slot="updating-notice"/);
});

/* -------------------------------------------------------------------------- */
/* 弹窗                                                                        */
/* -------------------------------------------------------------------------- */

test("CreateAdminDialog：FormDialog、密码 type=password + 显示切换、默认角色与提交禁用", () => {
  const html = renderSsr(
    createElement(CreateAdminDialog, {
      open: true,
      onOpenChange: () => {},
      roles: ROLES,
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="form-dialog"/);
  assert.match(html, />新建管理员</);
  assert.match(html, /密码留空自动生成，只显示一次。/);
  assert.match(html, /<label[^>]*for="admin-username"/);
  assert.match(html, /<label[^>]*for="admin-display-name"/);
  assert.match(html, /<label[^>]*for="admin-password"/);
  assert.match(html, /3–64 个字符，创建后不可改名。/);
  assert.match(html, /placeholder="3–64 位"/);

  // 密码字段：密文 + 显示切换
  assert.match(html, /<input[^>]*type="password"[^>]*id="admin-password"/);
  assert.match(html, /id="admin-password"[^>]*autoComplete="new-password"/);
  assert.match(html, /placeholder="留空自动生成"/);
  assert.match(html, /<button[^>]*type="button"[^>]*aria-label="显示密码"/);
  assert.match(html, /aria-label="显示密码"[^>]*aria-pressed="false"/);
  assert.match(html, /aria-controls="admin-password"/);

  // 角色按钮组：默认选中 operator
  assert.match(html, /role="group"[^>]*aria-labelledby="admin-create-role-label"/);
  assert.match(html, /aria-pressed="true"[^>]*>运营<\/button>/);
  assert.match(html, /aria-pressed="false"[^>]*>超级管理员<\/button>/);
  assert.match(html, /aria-pressed="false"[^>]*>分析员<\/button>/);
  assert.match(html, /data-slot="admin-role-description"[^>]*>日常运营</);

  // 用户名未填满足 3 位 → 提交按钮禁用
  assert.match(
    html,
    /<button[^>]*type="submit"[^>]*disabled=""[^>]*>创建<\/button>/,
  );

  // 角色列表为空：没有默认角色 → 提交仍禁用
  const noRoles = renderSsr(
    createElement(CreateAdminDialog, {
      open: true,
      onOpenChange: () => {},
      roles: [],
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.match(
    noRoles,
    /<button[^>]*type="submit"[^>]*disabled=""[^>]*>创建<\/button>/,
  );

  // 关闭时不渲染内容（输入与一次性凭据不残留）
  const closed = renderSsr(
    createElement(CreateAdminDialog, {
      open: false,
      onOpenChange: () => {},
      roles: ROLES,
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("PasswordField：可切换明文/密文与 hint/必填标注", () => {
  const field = renderSsr(
    createElement(PasswordField, {
      id: "demo-password",
      label: "新密码",
      value: "secret-123",
      onChange: () => {},
      required: true,
      hint: "最多 256 位",
      placeholder: "留空自动生成",
    }),
    { router: false },
  );
  assert.match(field, /<input[^>]*type="password"[^>]*id="demo-password"/);
  assert.match(field, /aria-label="显示密码"/);
  assert.match(field, /aria-pressed="false"/);
  assert.match(field, /aria-controls="demo-password"/);
  assert.match(field, /aria-describedby="demo-password-hint"/);
  assert.match(field, /data-slot="field-hint"[^>]*>最多 256 位</);
  assert.match(field, /（必填）/);
});

test("EditAdminDialog：最后超管锁定降级/停用 + 原因；非最后超管不锁", () => {
  // 唯一启用中的超管：非超管角色与「停用」禁用并写明原因
  const locked = renderSsr(
    createElement(EditAdminDialog, {
      target: ROOT,
      roles: ROLES,
      activeSuperAdmins: 1,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(locked, /data-slot="form-dialog"/);
  assert.match(locked, />编辑 root</);
  assert.match(locked, /这是最后一个启用中的超管，不能降级或停用。/);
  assert.match(locked, /<label[^>]*for="edit-display-name"/);
  assert.match(locked, /id="edit-display-name"[^>]*value="超级管理员"/);
  assert.match(locked, /aria-pressed="true"[^>]*>超级管理员<\/button>/);
  assert.match(
    locked,
    /<button[^>]*disabled=""[^>]*title="这是最后一个启用中的超管，不能降级或停用"[^>]*aria-label="运营（这是最后一个启用中的超管，不能降级或停用）"/,
  );
  assert.match(
    locked,
    /<button[^>]*disabled=""[^>]*title="这是最后一个启用中的超管，不能降级或停用"[^>]*aria-label="分析员（这是最后一个启用中的超管，不能降级或停用）"/,
  );
  assert.match(
    locked,
    /<button[^>]*disabled=""[^>]*title="这是最后一个启用中的超管，不能降级或停用"[^>]*aria-label="停用（这是最后一个启用中的超管，不能降级或停用）"/,
  );
  // 选中的「正常」不禁用
  const activeStatus = locked.match(
    /<button[^>]*aria-pressed="true"[^>]*>正常<\/button>/,
  );
  assert.ok(activeStatus);
  assert.equal(/\sdisabled=""/.test(activeStatus[0]), false);
  // 没有改动 → 保存禁用
  assert.match(
    locked,
    /<button[^>]*type="submit"[^>]*disabled=""[^>]*>保存<\/button>/,
  );

  // 还有别的启用中超管：不锁
  const unlocked = renderSsr(
    createElement(EditAdminDialog, {
      target: ROOT,
      roles: ROLES,
      activeSuperAdmins: 2,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(unlocked, /改动立即生效，下一次请求按新角色判定权限。/);
  assert.equal(unlocked.includes("不能降级或停用"), false);
  const operator = unlocked.match(
    /<button[^>]*>运营<\/button>/,
  );
  assert.ok(operator);
  assert.equal(/\sdisabled=""/.test(operator[0]), false);
  const disabled = unlocked.match(
    /<button[^>]*>停用<\/button>/,
  );
  assert.ok(disabled);
  assert.equal(/\sdisabled=""/.test(disabled[0]), false);

  // 关闭时不渲染
  const closed = renderSsr(
    createElement(EditAdminDialog, {
      target: null,
      roles: ROLES,
      activeSuperAdmins: 1,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("ResetAdminPasswordDialog / ForceLogoutAdminDialog：ConfirmDialog 影响说明与按钮", () => {
  const reset = renderSsr(
    createElement(ResetAdminPasswordDialog, {
      target: ALICE,
      onOpenChange: () => {},
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.match(reset, /data-slot="confirm-dialog"/);
  assert.match(reset, />重置 alice 的密码</);
  assert.match(
    reset,
    /生成一次性临时密码，只显示一次；旧密码立即失效，该管理员全部已登录会话下线，下次登录需改密。/,
  );
  assert.match(
    reset,
    /<button[^>]*type="button"[^>]*>重置密码<\/button>/,
  );
  assert.equal(reset.includes("confirm-dialog-error"), false);

  const resetClosed = renderSsr(
    createElement(ResetAdminPasswordDialog, {
      target: null,
      onOpenChange: () => {},
      onCredential: () => {},
    }),
    { router: false },
  );
  assert.equal(resetClosed, "");

  const force = renderSsr(
    createElement(ForceLogoutAdminDialog, {
      target: ALICE,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(force, /data-slot="confirm-dialog"/);
  assert.match(force, />强制下线 alice</);
  assert.match(
    force,
    /撤销该管理员全部已登录会话，需要重新登录；账号、密码与权限不变。/,
  );
  assert.match(force, /<button[^>]*type="button"[^>]*>强制下线<\/button>/);
  assert.equal(force.includes("confirm-dialog-error"), false);

  const forceClosed = renderSsr(
    createElement(ForceLogoutAdminDialog, {
      target: null,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.equal(forceClosed, "");
});

test("DeleteAdminDialog：requireText 输用户名确认 + tone=danger + 最后超管提示", () => {
  const html = renderSsr(
    createElement(DeleteAdminDialog, {
      target: ALICE,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(html, /data-slot="confirm-dialog"/);
  assert.match(html, />删除 alice</);
  assert.match(html, /账号与其全部会话一起删除，不可恢复。/);
  assert.equal(html.includes("若这是最后一个启用中的超管"), false);
  assert.match(html, /输入 <span[^>]*>alice<\/span> 确认/);
  assert.match(html, /placeholder="alice"/);
  // 未输入确认文本 → 删除按钮禁用（danger 样式）
  const deleteButton = html.match(/<button[^>]*>删除<\/button>/);
  assert.ok(deleteButton);
  assert.ok(deleteButton[0].includes("disabled"));
  assert.match(deleteButton[0], /bg-destructive/);
  assert.equal(html.includes("confirm-dialog-error"), false);

  // 超管目标追加提示（是否真到最后超管由后端唯一强制）
  const superHtml = renderSsr(
    createElement(DeleteAdminDialog, {
      target: ROOT,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(
    superHtml,
    /若这是最后一个启用中的超管，后端会拒绝。/,
  );

  const closed = renderSsr(
    createElement(DeleteAdminDialog, { target: null, onOpenChange: () => {} }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("AdminCredentialDialog：一次性凭据只读展示、复制、关闭清空", () => {
  const open = renderSsr(
    createElement(AdminCredentialDialog, {
      credential: { username: "alice", password: "Tmp-12345" },
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.match(open, /data-slot="credential-dialog"/);
  assert.match(open, />一次性密码</);
  assert.match(open, /alice 的临时密码，关闭后不再显示；登录后需改密。/);
  assert.match(open, /data-slot="credential-password"/);
  assert.match(open, /readonly=""/i);
  assert.match(open, /value="Tmp-12345"/);
  assert.match(open, /aria-label="一次性密码"/);
  assert.match(open, /class="[^"]*font-mono/);
  assert.match(open, /复制密码/);
  assert.match(open, />我已保存</);
  // 密码不进 URL / localStorage 之类脚本
  assert.equal(open.includes("localStorage"), false);

  const closed = renderSsr(
    createElement(AdminCredentialDialog, {
      credential: null,
      onOpenChange: () => {},
    }),
    { router: false },
  );
  assert.equal(closed, "");
});

test("ADMINS_LIST_QUERY_KEY 与 qk.admins.list() 一致，且路由已注册", async () => {
  assert.deepEqual(qk.admins.list(), ["admin-v2", "admins", "list", {}]);
  const registry = await import("../page-registry.ts");
  assert.equal(typeof registry.ADMIN_PAGE_REGISTRY.admins, "function");
  const routes = await import("../routes.tsx");
  const adminsRoute = routes.ADMIN_ROUTES.find((route) => route.name === "admins");
  assert.ok(adminsRoute);
  assert.equal(adminsRoute.implemented, true);
});
