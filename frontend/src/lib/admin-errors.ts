const NETWORK_FAILURE = /failed to fetch|networkerror|load failed|network request failed/i;
const RAW_HTTP = /^请求失败：HTTP \d{3}$/;
const PERMISSION_DENIED = /无权限|缺少.*权限|permission denied|forbidden/i;

/**
 * 管理后台错误 → 用户能照做的一句话。
 *
 * 只翻译**已有证据**的几类：403（后端 `require_admin` 的权限拒绝）、断网、
 * 没有业务信息的裸 HTTP 失败、响应不是 JSON。后端自带的业务文案（如
 * 「管理员用户名已存在」「管理员角色不存在」）原样返回，不吞掉可操作细节。
 *
 * 不改变任何鉴权判断：401 仍由路由守卫跳 `/admin/login`，这里只负责说明。
 */
export function adminErrorMessage(cause: unknown): string {
  const raw = cause instanceof Error ? cause.message : typeof cause === "string" ? cause : "";
  const message = raw.trim();
  // 只读结构上的 status，不 import 客户端类：错误包装层与测试替身都能用。
  const status =
    typeof cause === "object" &&
    cause !== null &&
    "status" in cause &&
    typeof (cause as { status: unknown }).status === "number"
      ? (cause as { status: number }).status
      : 0;

  if (status === 401) return "登录状态已失效，请重新登录管理后台";
  if (status === 403 || PERMISSION_DENIED.test(message)) {
    return "当前管理员没有这个操作的权限，请联系超级管理员授权或换有权限的账号";
  }
  if (status >= 500 || RAW_HTTP.test(message)) {
    return "服务暂时不可用，请稍后重试";
  }
  if (status === 404) return "找不到对应的记录，可能已经被删除";
  if (NETWORK_FAILURE.test(message)) return "网络连接失败，请检查网络后重试";
  if (message === "响应不是合法 JSON") return "服务返回了无法识别的内容，请稍后重试";
  return message || "操作没有完成，请稍后重试";
}
