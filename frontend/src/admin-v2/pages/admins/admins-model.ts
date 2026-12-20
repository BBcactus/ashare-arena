/**
 * 管理员账号页纯函数（T3.4，parity #22）：
 * 旧 `pages/admin/AdminAdminsPage.tsx` 的展示口径、保护阈值与文案原样保留，
 * 不依赖 React / 请求层，SSR 测试可直接断言。
 *
 * 阈值与后端 `backend/app/identity/api/admin_admin_routes.py` 对齐：
 * - 用户名 3..64、显示名 max 64、密码 max 256
 * - 「最后一个启用中的超管」「不能删除自己」由后端强制；前端锁定 + 原因只是提前呈现，
 *   真正的边界仍是 `admin_accounts.py` 的用例校验。
 */
import type {
  AdminRoleOption,
  ManagedAdmin,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminRoleLabel } from "@/lib/labels";

export const MIN_ADMIN_USERNAME_LEN = 3;
export const ADMIN_USERNAME_MAX_LEN = 64;
export const ADMIN_DISPLAY_NAME_MAX_LEN = 64;
export const ADMIN_PASSWORD_MAX_LEN = 256;

/** 列表每页条数（旧页无分页；v2 客户端分页，URL `?page=`）。 */
export const ADMINS_PAGE_SIZE = 20;

export const SUPER_ADMIN_ROLE = "super_admin";
export const ADMIN_STATUS_ACTIVE = "active";
export const ADMIN_STATUS_DISABLED = "disabled";

export const ADMIN_STATUS_CHOICES = [
  { value: ADMIN_STATUS_ACTIVE, label: "正常" },
  { value: ADMIN_STATUS_DISABLED, label: "停用" },
] as const;

/** 一次性的明文凭据：只活在 React 内存 state，不进 URL / query cache / 日志。 */
export interface AdminCredential {
  readonly username: string;
  readonly password: string;
}

export function adminStatusLabel(status: string): string {
  return status === ADMIN_STATUS_ACTIVE ? "正常" : "已停用";
}

export function adminStatusTone(status: string): "success" | "neutral" {
  return status === ADMIN_STATUS_ACTIVE ? "success" : "neutral";
}

export function adminRoleName(role: string): string {
  return adminRoleLabel(role);
}

export function roleOptionDescription(
  roles: readonly AdminRoleOption[],
  roleName: string,
): string | undefined {
  const description = roles.find((role) => role.name === roleName)?.description;
  return description && description.trim() !== "" ? description : undefined;
}

/**
 * 关键字筛选（与旧页口径一致：用户名 / 显示名 / 中文角色名，小写 includes）。
 */
export function filterManagedAdmins(
  admins: readonly ManagedAdmin[],
  keyword: string,
): ManagedAdmin[] {
  const key = keyword.trim().toLowerCase();
  if (!key) return [...admins];
  return admins.filter(
    (admin) =>
      admin.username.toLowerCase().includes(key) ||
      (admin.display_name ?? "").toLowerCase().includes(key) ||
      adminRoleLabel(admin.role).toLowerCase().includes(key),
  );
}

export interface AdminsPageSlice {
  readonly items: ManagedAdmin[];
  readonly total: number;
  readonly page: number;
  readonly pageCount: number;
}

/** 客户端分页：页码越界时夹到最后一页（筛选变化后 URL 里的旧 page 不会渲染空表）。 */
export function paginateManagedAdmins(
  admins: readonly ManagedAdmin[],
  requestedPage: number,
  pageSize: number = ADMINS_PAGE_SIZE,
): AdminsPageSlice {
  const total = admins.length;
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const page = Math.min(Math.max(1, Math.floor(requestedPage) || 1), pageCount);
  const start = (page - 1) * pageSize;
  return {
    items: admins.slice(start, start + pageSize),
    total,
    page,
    pageCount,
  };
}

export function adminsEmptyMessage(keyword: string): string {
  const trimmed = keyword.trim();
  return trimmed ? `没有匹配「${trimmed}」的管理员` : "还没有管理员";
}

/* ------------------------------ 保护规则 ------------------------------ */

export function activeSuperAdminCount(admins: readonly ManagedAdmin[]): number {
  return admins.filter(
    (admin) =>
      admin.role === SUPER_ADMIN_ROLE && admin.status === ADMIN_STATUS_ACTIVE,
  ).length;
}

export function isSelfAdmin(
  admin: Pick<ManagedAdmin, "id">,
  selfAdminId: string | null | undefined,
): boolean {
  return (
    selfAdminId !== null &&
    selfAdminId !== undefined &&
    String(admin.id) === String(selfAdminId)
  );
}

/** 目标是「最后一个启用中的超管」：降级 / 停用 / 删除都要锁。 */
export function isLastActiveSuperAdmin(
  admin: Pick<ManagedAdmin, "role" | "status">,
  activeSuperCount: number,
): boolean {
  return (
    admin.role === SUPER_ADMIN_ROLE &&
    admin.status === ADMIN_STATUS_ACTIVE &&
    activeSuperCount <= 1
  );
}

/** 删除受阻原因（旧页 `title` 原文）；可删除返回 undefined。 */
export function deleteBlockedReason(
  admin: Pick<ManagedAdmin, "id" | "role" | "status">,
  selfAdminId: string | null | undefined,
  activeSuperCount: number,
): string | undefined {
  if (isSelfAdmin(admin, selfAdminId)) return "不能删除自己";
  if (isLastActiveSuperAdmin(admin, activeSuperCount)) {
    return "不能删除最后一个启用中的超管";
  }
  return undefined;
}

/** 删除确认弹窗的后果说明（旧页原文；超管多一句后端保护提示）。 */
export function deleteAdminImpactText(
  admin: Pick<ManagedAdmin, "role">,
): string {
  const base = "账号与其全部会话一起删除，不可恢复。";
  return admin.role === SUPER_ADMIN_ROLE
    ? `${base}若这是最后一个启用中的超管，后端会拒绝。`
    : base;
}

/* ------------------------------ 新建 ------------------------------ */

export function defaultCreateRole(roles: readonly AdminRoleOption[]): string {
  return roles.some((role) => role.name === "operator")
    ? "operator"
    : (roles[0]?.name ?? "");
}

/** 未手动选角色时落到默认角色；角色列表加载后默认值才稳定。 */
export function resolveCreateRole(
  selectedRole: string,
  roles: readonly AdminRoleOption[],
): string {
  return selectedRole || defaultCreateRole(roles);
}

export function canSubmitCreateAdmin(
  username: string,
  role: string,
): boolean {
  const trimmed = username.trim();
  return (
    trimmed.length >= MIN_ADMIN_USERNAME_LEN &&
    trimmed.length <= ADMIN_USERNAME_MAX_LEN &&
    role.length > 0
  );
}

export interface CreateAdminFormValues {
  readonly username: string;
  readonly displayName: string;
  readonly password: string;
  readonly role: string;
}

export function buildCreateAdminInput(values: CreateAdminFormValues): {
  username: string;
  display_name: string;
  password?: string;
  role: string;
} {
  return {
    username: values.username.trim(),
    display_name: values.displayName.trim(),
    password: values.password || undefined,
    role: values.role,
  };
}

export function createAdminSuccessToast(username: string): string {
  return `已创建管理员 ${username}`;
}

export function createAdminErrorText(error: unknown): string {
  return `创建失败：${adminErrorMessage(error)}`;
}

/* ------------------------------ 编辑 ------------------------------ */

export interface AdminEditForm {
  readonly displayName: string;
  readonly role: string;
  readonly status: string;
}

export const EMPTY_ADMIN_EDIT_FORM: AdminEditForm = {
  displayName: "",
  role: "",
  status: ADMIN_STATUS_ACTIVE,
};

export function adminEditFormFrom(admin: ManagedAdmin): AdminEditForm {
  return {
    displayName: admin.display_name ?? "",
    role: admin.role,
    status: admin.status,
  };
}

function displayNameChanged(
  admin: Pick<ManagedAdmin, "display_name">,
  displayName: string,
): boolean {
  const trimmed = displayName.trim();
  return trimmed !== "" && trimmed !== (admin.display_name ?? "");
}

export function isAdminEditDirty(
  admin: ManagedAdmin,
  form: AdminEditForm,
): boolean {
  return (
    displayNameChanged(admin, form.displayName) ||
    form.role !== admin.role ||
    form.status !== admin.status
  );
}

export function buildUpdateAdminInput(
  admin: ManagedAdmin,
  form: AdminEditForm,
): { display_name?: string; role?: string; status?: string } {
  const input: { display_name?: string; role?: string; status?: string } = {};
  if (displayNameChanged(admin, form.displayName)) {
    input.display_name = form.displayName.trim();
  }
  if (form.role !== admin.role) input.role = form.role;
  if (form.status !== admin.status) input.status = form.status;
  return input;
}

export function isLastSuperLocked(
  admin: ManagedAdmin | null,
  activeSuperCount: number,
): boolean {
  return admin !== null && isLastActiveSuperAdmin(admin, activeSuperCount);
}

/** 最后一个启用中的超管：非超管角色不能选（降级会锁死后台）。 */
export function isEditRoleChoiceDisabled(
  lastSuperLocked: boolean,
  roleName: string,
): boolean {
  return lastSuperLocked && roleName !== SUPER_ADMIN_ROLE;
}

/** 最后一个启用中的超管：不能选「停用」。 */
export function isEditStatusChoiceDisabled(
  lastSuperLocked: boolean,
  status: string,
): boolean {
  return lastSuperLocked && status === ADMIN_STATUS_DISABLED;
}

export function editLockedReason(lastSuperLocked: boolean): string | undefined {
  return lastSuperLocked
    ? "这是最后一个启用中的超管，不能降级或停用"
    : undefined;
}

export function editDescription(lastSuperLocked: boolean): string {
  if (lastSuperLocked) {
    return "这是最后一个启用中的超管，不能降级或停用。";
  }
  return "改动立即生效，下一次请求按新角色判定权限。";
}

export function updateAdminSuccessToast(username: string): string {
  return `已更新管理员 ${username}`;
}

export function updateAdminErrorText(error: unknown): string {
  return `更新失败：${adminErrorMessage(error)}`;
}

/* ------------------------------ 重置密码 ------------------------------ */

export function resetAdminPasswordImpactText(): string {
  return "生成一次性临时密码，只显示一次；旧密码立即失效，该管理员全部已登录会话下线，下次登录需改密。";
}

export function resetAdminPasswordErrorText(
  username: string,
  error: unknown,
): string {
  return `重置密码失败（${username}）：${adminErrorMessage(error)}`;
}

export const CREDENTIAL_TITLE = "一次性密码";

export function credentialDescription(username: string): string {
  return `${username} 的临时密码，关闭后不再显示；登录后需改密。`;
}

/* ------------------------------ 强制下线 ------------------------------ */

export function forceLogoutAdminImpactText(): string {
  return "撤销该管理员全部已登录会话，需要重新登录；账号、密码与权限不变。";
}

export function forceLogoutAdminSuccessToast(
  username: string,
  revokedSessions: number,
): string {
  return `已强制下线管理员 ${username}：${revokedSessions} 个会话已下线`;
}

export function forceLogoutAdminErrorText(
  username: string,
  error: unknown,
): string {
  return `强制下线失败（${username}）：${adminErrorMessage(error)}`;
}

/* ------------------------------ 删除 ------------------------------ */

export function deleteAdminSuccessToast(username: string): string {
  return `已删除管理员 ${username}`;
}

export function deleteAdminErrorText(
  username: string,
  error: unknown,
): string {
  return `删除失败（${username}）：${adminErrorMessage(error)}`;
}
