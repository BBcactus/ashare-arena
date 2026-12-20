import { ADMIN_V2_BASE } from "../../paths";
import { safeAdminNext } from "../../shell/guard-model";

/** 从登录页 `location.search` 解析 `?next=`；不合法时回 `fallbackBase`（当前挂载前缀的运行总览）。 */
export function resolveLoginTarget(
  search: string,
  fallbackBase: string = ADMIN_V2_BASE,
): string {
  const params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  return safeAdminNext(params.get("next")) ?? fallbackBase;
}

/** 登录页是否展示「密码已修改」提示（改密成功回登录页带 `?changed=1`）。 */
export function loginPasswordChanged(search: string): boolean {
  const params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  return params.get("changed") === "1";
}

/** 429 倒计时剩余整秒数（不会为负）。 */
export function rateLimitCountdownSeconds(
  endsAtMs: number | null,
  nowMs: number,
): number {
  if (endsAtMs === null) return 0;
  return Math.max(0, Math.ceil((endsAtMs - nowMs) / 1000));
}

/** 429 倒计时文案；归零后仍提示稍后重试，但提交按钮恢复可用。 */
export function rateLimitMessage(remainingSeconds: number): string {
  return remainingSeconds > 0
    ? `尝试次数过多，请在 ${remainingSeconds} 秒后重试`
    : "尝试次数过多，请稍后重试";
}
