import { safeAdminNext } from "../../shell/guard-model";

/**
 * `/admin-v2/403` 页面从路由 `location.state` 读取的提示信息。
 *
 * 守卫在 401/403/权限不足重定向时通过 `Navigate state` 传入；直接访问
 * `/admin-v2/403` 时 `state` 为空，页面仍按无权限兜底展示。
 */
export interface AdminForbiddenState {
  /** 路由元数据要求的权限点，例如 `audit:log:read`。 */
  readonly permission?: string;
  /** 触发 403 的原始站内路径（含查询串），供「重新登录为其它账号」带回。 */
  readonly from?: string;
}

function nonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

export function readAdminForbiddenState(state: unknown): AdminForbiddenState {
  if (typeof state !== "object" || state === null) return {};
  const raw = state as { readonly permission?: unknown; readonly from?: unknown };
  const permission = nonEmptyString(raw.permission);
  const from = safeAdminNext(nonEmptyString(raw.from));
  return {
    ...(permission ? { permission } : {}),
    ...(from ? { from } : {}),
  };
}
