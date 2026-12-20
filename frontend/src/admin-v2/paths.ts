import { findAdminRouteByName, type AdminRoute, type AdminRouteName } from "./routes";

/** v2 管理后台的新 basename（历史/测试默认口径）。 */
export const ADMIN_V2_BASE = "/admin-v2";

/** T5.1 切换后旧 `/admin` 前缀也挂同一套 v2 路由表（书签/深链兼容）。 */
export const ADMIN_LEGACY_BASE = "/admin";

const ADMIN_BASES: readonly string[] = [ADMIN_V2_BASE, ADMIN_LEGACY_BASE];

export type AdminPathParamValue = string | number | boolean | null | undefined;

export type AdminPathParams = Readonly<Record<string, AdminPathParamValue>>;

export type AdminQueryScalar = string | number | boolean;

export type AdminQueryValue =
  | AdminQueryScalar
  | null
  | undefined
  | readonly AdminQueryScalar[];

export type AdminQuery = Readonly<Record<string, AdminQueryValue>>;

const PARAM_PATTERN = /:([A-Za-z0-9_]+)/g;

/**
 * 当前挂载的 admin base：`AdminV2App` 每次渲染按 `location.pathname` 激活
 * （`/admin/...` 与 `/admin-v2/...` 共用同一套路由元数据）。纯函数测试默认 `/admin-v2`。
 */
let activeAdminBase: string = ADMIN_V2_BASE;

/** 从 pathname 判断当前落在哪个 admin base；不是 admin 路径返回 null。 */
export function adminBaseFromPathname(pathname: string): string | null {
  const clean = pathname.split(/[?#]/, 1)[0]?.replace(/\/+$/, "") ?? "";
  for (const base of ADMIN_BASES) {
    if (clean === base || clean.startsWith(`${base}/`)) return base;
  }
  return null;
}

/** `AdminV2App` 渲染前按当前 pathname 激活 base；返回生效的 base。 */
export function activateAdminBase(pathname: string): string {
  activeAdminBase = adminBaseFromPathname(pathname) ?? ADMIN_V2_BASE;
  return activeAdminBase;
}

/** 卸载/切换时复位默认 base（避免影响后续纯函数/测试）。 */
export function resetAdminBase(): void {
  activeAdminBase = ADMIN_V2_BASE;
}

export function currentAdminBase(): string {
  return activeAdminBase;
}

function isProvided(value: AdminPathParamValue): value is string | number | boolean {
  return value !== undefined && value !== null && value !== "";
}

function templateParams(template: string): string[] {
  return [...template.matchAll(PARAM_PATTERN)].map((match) => match[1]);
}

function hasAllParams(template: string, params: AdminPathParams): boolean {
  const keys = templateParams(template);
  return keys.length > 0 && keys.every((key) => isProvided(params[key]));
}

function fillTemplate(
  routeName: AdminRouteName,
  template: string,
  params: AdminPathParams,
): string {
  return template.replace(PARAM_PATTERN, (_match, key: string) => {
    const value = params[key];
    if (!isProvided(value)) {
      throw new Error(`v2Path("${routeName}"): 缺少路径参数 ${key}`);
    }
    return encodeURIComponent(String(value));
  });
}

function buildQuery(query?: AdminQuery): string {
  if (!query) return "";
  const search = new URLSearchParams();
  for (const [key, raw] of Object.entries(query)) {
    if (raw === undefined || raw === null || raw === "") continue;
    if (Array.isArray(raw)) {
      for (const item of raw as readonly AdminQueryScalar[]) {
        if (item === "") continue;
        search.append(key, String(item));
      }
    } else {
      search.set(key, String(raw));
    }
  }
  const serialized = search.toString();
  return serialized ? `?${serialized}` : "";
}

function requireRoute(name: AdminRouteName): AdminRoute {
  const route = findAdminRouteByName(name);
  if (!route) throw new Error(`v2Path: 未知路由 ${String(name)}`);
  return route;
}

/**
 * 按指定 base 生成 admin 页面 URL（含 base + 路径参数 + query）。
 *
 * - 路径参数按 `encodeURIComponent` 编码；缺参直接抛错，避免拼出 `:agentId` 死链。
 * - 同页详情路径（如 contests 的 `contests/:contestId`）：传了 `contestId` 走详情，
 *   不传走列表；两条路径都由 path 唯一性校验覆盖。
 * - query 的 undefined / null / 空串不发到 URL；数组展开为重复 key。
 */
export function adminPath(
  base: string,
  name: AdminRouteName,
  params: AdminPathParams = {},
  query?: AdminQuery,
): string {
  const route = requireRoute(name);
  const useDetail = Boolean(
    route.detailPath && hasAllParams(route.detailPath, params),
  );
  const template = useDetail ? route.detailPath! : route.path;
  const resolved = template ? fillTemplate(name, template, params) : "";
  const pathname = resolved ? `${base}/${resolved}` : base;
  return `${pathname}${buildQuery(query)}`;
}

/**
 * 生成 v2 页面 URL（含当前 base + 路径参数 + query）。
 *
 * base 由 `AdminV2App` 按 location 激活：`/admin/*` 下生成 `/admin/...`，
 * `/admin-v2/*` 下生成 `/admin-v2/...`，保证两套前缀内链不串台。
 */
export function v2Path(
  name: AdminRouteName,
  params: AdminPathParams = {},
  query?: AdminQuery,
): string {
  return adminPath(currentAdminBase(), name, params, query);
}

/** 抽取模板上的参数名（测试与调用方校验用）。 */
export function v2PathParamNames(template: string): readonly string[] {
  return templateParams(template);
}
