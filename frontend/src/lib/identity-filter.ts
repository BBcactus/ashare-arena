import { isIdentityId } from "./identity-ids.ts";

/**
 * UUID 型筛选（Agent / 收件人）的输入状态。
 *
 * - `empty`：没填，等于不筛选；
 * - `valid`：合法，可以发请求；
 * - `invalid`：没填完或格式不对，**不发请求**，也不能把后端参数错误伪装成「没有数据」。
 */
export type IdentityFilterState = "empty" | "valid" | "invalid";

export function identityFilterState(raw: string | null | undefined): IdentityFilterState {
  const value = (raw ?? "").trim();
  if (!value) return "empty";
  return isIdentityId(value) ? "valid" : "invalid";
}

/** 是否应该按这个筛选值发请求（非法 UUID 一律不请求）。 */
export function identityFilterQueries(raw: string | null | undefined): boolean {
  return identityFilterState(raw) !== "invalid";
}
