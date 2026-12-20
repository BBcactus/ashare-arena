/**
 * 用户管理纯函数（T2.5，parity #6）：
 * 旧 `pages/admin/AdminUsersPage.tsx` 的展示口径、校验阈值与文案原样保留，
 * 不依赖 React / 请求层，SSR 测试可直接断言。
 *
 * 阈值与后端 `backend/app/identity/api/admin_user_routes.py` 对齐：
 * - 用户名 3..32（`AdminCreateUserBody.username`）
 * - 显示名 max 32、密码 max 128（密码最短 8 位是旧页 `MIN_PASSWORD_LEN` 约定）
 */
import type { PlatformUser } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";

export const MIN_USERNAME_LEN = 3;
export const USERNAME_MAX_LEN = 32;
export const DISPLAY_NAME_MAX_LEN = 32;
export const MIN_PASSWORD_LEN = 8;
export const PASSWORD_MAX_LEN = 128;

/** 列表每页条数（旧页无分页；v2 用客户端分页，URL `?page=`）。 */
export const USERS_PAGE_SIZE = 20;

export const USER_STATUS_OPTIONS = [
  { value: "", label: "全部" },
  { value: "active", label: "正常" },
  { value: "disabled", label: "已停用" },
] as const;

export interface UsersListQuery {
  readonly keyword: string;
  readonly status: string;
}

export function userStatusLabel(status: string): string {
  return status === "active" ? "正常" : "已停用";
}

export function userStatusTone(status: string): "success" | "neutral" {
  return status === "active" ? "success" : "neutral";
}

export function userDisplaySubtitle(user: PlatformUser): string | undefined {
  return user.display_name && user.display_name !== user.username
    ? user.display_name
    : undefined;
}

/**
 * 关键字 + 状态筛选（与旧页口径一致：ID 精确命中、用户名/显示名小写 includes）。
 * 关键字按旧页放在客户端过滤，避免每次输入都打后端。
 */
export function filterPlatformUsers(
  users: readonly PlatformUser[],
  query: UsersListQuery,
): PlatformUser[] {
  const rawKey = query.keyword.trim();
  const key = rawKey.toLowerCase();
  const status = query.status.trim();
  return users.filter((user) => {
    if (status && user.status !== status) return false;
    if (!key) return true;
    return (
      user.id === rawKey ||
      user.username.toLowerCase().includes(key) ||
      user.display_name.toLowerCase().includes(key)
    );
  });
}

export interface UsersPageSlice {
  readonly items: PlatformUser[];
  readonly total: number;
  readonly page: number;
  readonly pageCount: number;
}

/** 客户端分页：页码越界时夹到最后一页（筛选变化后 URL 里的旧 page 不会渲染空表）。 */
export function paginatePlatformUsers(
  users: readonly PlatformUser[],
  requestedPage: number,
  pageSize: number = USERS_PAGE_SIZE,
): UsersPageSlice {
  const total = users.length;
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const page = Math.min(Math.max(1, Math.floor(requestedPage) || 1), pageCount);
  const start = (page - 1) * pageSize;
  return {
    items: users.slice(start, start + pageSize),
    total,
    page,
    pageCount,
  };
}

/** 删除受阻的明细（旧页 `blocker(user)` 同款字段顺序与量词）。 */
export function deleteBlockerParts(user: PlatformUser): string[] {
  const parts: string[] = [];
  if (user.trades) parts.push(`${user.trades} 笔成交`);
  if (user.positions) parts.push(`${user.positions} 个持仓`);
  if (user.ledger) parts.push(`${user.ledger} 条资金流水`);
  if (user.entries) parts.push(`${user.entries} 条比赛报名`);
  return parts;
}

export function deleteBlockerReason(user: PlatformUser): string {
  return deleteBlockerParts(user).join("、");
}

/** 禁用「删除」的原因：不可删除时返回「有 X，只能停用」，可删除返回 undefined。 */
export function deleteBlockedText(user: PlatformUser): string | undefined {
  if (user.deletable) return undefined;
  const reason = deleteBlockerReason(user);
  return reason ? `有${reason}，只能停用` : "有历史记录，只能停用";
}

/** 删除确认弹窗的后果说明（旧页原文）。 */
export function deleteImpactText(user: PlatformUser): string {
  return (
    `不可恢复：名下 ${user.agent_count} 个 agent、${user.account_count} 个账户，` +
    "连同会话、笔记、绑定一起清掉。有成交、持仓、资金流水或比赛报名的账号不能删，只能停用。"
  );
}

export interface StatusTogglePlan {
  readonly nextStatus: "active" | "disabled";
  readonly actionLabel: "停用" | "启用";
  readonly successToast: string;
}

/** 停用/启用计划：旧页成功提示逐字保留（停用 →「不能再登录」；启用 →「可以重新登录」）。 */
export function planStatusToggle(user: PlatformUser): StatusTogglePlan {
  if (user.status === "active") {
    return {
      nextStatus: "disabled",
      actionLabel: "停用",
      successToast: `已停用用户 ${user.username}，该用户不能再登录`,
    };
  }
  return {
    nextStatus: "active",
    actionLabel: "启用",
    successToast: `已启用用户 ${user.username}，可以重新登录`,
  };
}

export function canSubmitCreateUser(username: string, password: string): boolean {
  if (username.trim().length < MIN_USERNAME_LEN) return false;
  // 密码留空 = 自动生成；填了就必须至少 8 位（且不超过后端上限）。
  if (password !== "" && password.length < MIN_PASSWORD_LEN) return false;
  return password.length <= PASSWORD_MAX_LEN;
}

export function canSubmitResetPassword(
  mode: "auto" | "custom",
  customPassword: string,
): boolean {
  if (mode === "auto") return true;
  return (
    customPassword.length >= MIN_PASSWORD_LEN &&
    customPassword.length <= PASSWORD_MAX_LEN
  );
}

/** 一次性的明文凭据：只活在 React 内存 state，不进 URL / query cache / 日志。 */
export interface UserCredential {
  readonly username: string;
  readonly password: string;
  readonly generated: boolean;
  readonly agentCredentialsRevoked: boolean;
}

export function credentialFromCreate(
  username: string,
  temporaryPassword: string,
): UserCredential {
  return {
    username,
    password: temporaryPassword,
    generated: true,
    agentCredentialsRevoked: false,
  };
}

export function credentialTitle(generated: boolean): string {
  return generated ? "临时密码" : "密码已更新";
}

export function credentialDescription(username: string): string {
  return `${username} 的新密码，关闭后不再显示。`;
}

export const CREDENTIAL_REVOKED_NOTICE =
  "该用户名下 agent 的 apikey 与未兑换配对码已失效，需要重新接入。";

export function createUserSuccessToast(username: string): string {
  return `已创建用户 ${username}`;
}

export function deleteUserSuccessToast(username: string): string {
  return `已删除用户 ${username}`;
}

export function unlockUserSuccessToast(username: string): string {
  return `已解锁用户 ${username}，可以重新登录`;
}

export function createUserErrorText(error: unknown): string {
  return `创建用户失败：${adminErrorMessage(error)}`;
}

export function resetPasswordErrorText(error: unknown): string {
  return `重置密码失败：${adminErrorMessage(error)}`;
}

export function deleteUserErrorText(error: unknown): string {
  return `删除失败：${adminErrorMessage(error)}`;
}

export function statusToggleErrorText(
  actionLabel: string,
  username: string,
  error: unknown,
): string {
  return `${actionLabel}失败（${username}）：${adminErrorMessage(error)}`;
}

export function unlockUserErrorText(username: string, error: unknown): string {
  return `解锁失败（${username}）：${adminErrorMessage(error)}`;
}
