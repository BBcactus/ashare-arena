import type { AdminPrincipal } from "@/lib/admin-api";
import { can } from "../api/permissions";
import type { AdminForbiddenState } from "../pages/errors/forbidden-state";
import { ADMIN_V2_BASE, adminBaseFromPathname, currentAdminBase, v2Path } from "../paths";
import type { AdminRoute } from "../routes";

/**
 * admin-v2 路由守卫生成目标地址与纯函数判定（T0.3）。
 *
 * 不依赖 React 的判定放在这里，便于单测覆盖四类分支：
 * 401 → 登录页（保留完整 `next`）；403 → 403 页；其它 → 连接失败；`must_change_password` → 强制改密。
 * 组件只在 `RequireAdminV2.tsx` 里做渲染与跳转。
 */

export const ADMIN_LOGIN_PATH = v2Path("login");
export const ADMIN_FORBIDDEN_PATH = v2Path("forbidden");

/** 允许作为登录后落点的站内前缀（admin-v2 与旧 admin）。 */
const ALLOWED_NEXT_PREFIXES: readonly string[] = [ADMIN_V2_BASE, "/admin"];

/**
 * 登录后跳转目标白名单：只接受 `/admin-v2` 或 `/admin` 前缀的站内路径。
 *
 * 拒绝 `//host`（协议相对地址）、带协议的 URL（`https://…`、`javascript:…`）、
 * 反斜杠与控制字符、`.`/`..` 路径段（含百分号编码，避免浏览器规范化后逃逸到 `//host`），
 * 以及 `/admin-v2x` 这类只是字符串前缀相同的路径。
 * 不合法返回 `null`，由调用方回退到运行总览。
 */
export function safeAdminNext(raw: string | null | undefined): string | null {
  if (typeof raw !== "string") return null;
  const value = raw.trim();
  if (!value.startsWith("/") || value.startsWith("//")) return null;
  if (value.includes("\\") || /[\u0000-\u001f\u007f]/.test(value)) return null;
  const pathPart = value.split(/[?#]/, 1)[0] ?? "";
  for (const segment of pathPart.split("/")) {
    let decoded: string;
    try {
      decoded = decodeURIComponent(segment);
    } catch {
      return null;
    }
    if (decoded === "." || decoded === "..") return null;
  }
  const allowed = ALLOWED_NEXT_PREFIXES.some((base) => {
    if (value === base) return true;
    if (!value.startsWith(base)) return false;
    const nextChar = value.charAt(base.length);
    return nextChar === "/" || nextChar === "?" || nextChar === "#";
  });
  return allowed ? value : null;
}

/** 当前 fullPath 所在 admin base（`/admin` 或 `/admin-v2`）；未知时回退当前激活 base。 */
function baseForPath(path: string): string {
  return adminBaseFromPathname(path) ?? currentAdminBase();
}

/**
 * 当前站内路径对应的登录地址。
 *
 * `fullPath` 是 `pathname + search`；拼成 `<base>/login?next=<encodeURIComponent(fullPath)>`
 * （base 跟随当前前缀：`/admin/...` → `/admin/login`，`/admin-v2/...` → `/admin-v2/login`）。
 * 本身已在登录页时不重复带 `next`（防止登录后原地打转）。
 */
export function adminLoginPathFor(fullPath: string): string {
  const base = baseForPath(fullPath);
  const loginPath = `${base}/login`;
  const next = safeAdminNext(fullPath);
  if (!next) return loginPath;
  const onLogin =
    next === loginPath ||
    (next.startsWith(loginPath) &&
      ["/", "?", "#"].includes(next.charAt(loginPath.length)));
  if (onLogin) return loginPath;
  return `${loginPath}?next=${encodeURIComponent(next)}`;
}

/** 读取错误对象上的 HTTP 状态码（不要求 `instanceof`，测试替身与包装错误都可用）。 */
export function adminErrorStatus(error: unknown): number {
  if (typeof error !== "object" || error === null || !("status" in error)) return 0;
  const status = (error as { readonly status?: unknown }).status;
  return typeof status === "number" ? status : 0;
}

export interface AdminGuardInput {
  /** `useQuery(adminMeQueryOptions).isPending`。 */
  readonly isPending: boolean;
  /** `useQuery(adminMeQueryOptions).error`。 */
  readonly error: unknown;
  /** `useQuery(adminMeQueryOptions).data`。 */
  readonly principal: AdminPrincipal | null | undefined;
  readonly pathname: string;
  readonly search: string;
  /** 当前路径命中的路由元数据；未知路径传 `undefined`。 */
  readonly route: AdminRoute | undefined;
}

export type AdminGuardDecision =
  | { readonly kind: "loading" }
  | { readonly kind: "login"; readonly to: string }
  | { readonly kind: "forbidden"; readonly to: string; readonly state: AdminForbiddenState }
  | { readonly kind: "connection"; readonly status: number }
  | { readonly kind: "force-password" }
  | { readonly kind: "allow" };

/**
 * 路由守卫判定（顺序即优先级）：
 * 1. 还在拉 `/admin/me` → loading；
 * 2. 请求失败：401 → 登录页带 `next`；403 → `/admin-v2/403`；其余（5xx/断网）→ 连接失败；
 * 3. 无 principal（异常空结果）→ 连接失败；
 * 4. `must_change_password` → 强制改密；
 * 5. 路由要求权限点且 principal 不具备 → `/admin-v2/403`（带所需权限点，不跳登录）；
 * 6. 放行。
 */
export function resolveAdminGuard(input: AdminGuardInput): AdminGuardDecision {
  const { isPending, error, principal, pathname, search, route } = input;
  const currentPath = `${pathname}${search}`;
  const forbiddenPath = `${baseForPath(pathname)}/403`;

  if (isPending) return { kind: "loading" };

  if (error) {
    const status = adminErrorStatus(error);
    if (status === 401) {
      return { kind: "login", to: adminLoginPathFor(currentPath) };
    }
    if (status === 403) {
      return {
        kind: "forbidden",
        to: forbiddenPath,
        state: { from: currentPath },
      };
    }
    return { kind: "connection", status };
  }

  if (!principal) return { kind: "connection", status: 0 };

  if (principal.admin.must_change_password) return { kind: "force-password" };

  if (route?.permission && !can(principal, route.permission)) {
    return {
      kind: "forbidden",
      to: forbiddenPath,
      state: { permission: route.permission, from: currentPath },
    };
  }

  return { kind: "allow" };
}
