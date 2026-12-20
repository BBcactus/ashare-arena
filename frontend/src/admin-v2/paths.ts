import { findAdminRouteByName, type AdminRoute, type AdminRouteName } from "./routes";

/** v2 管理后台的 basename；所有 v2 内链都从这里拼，不散落字符串路径。 */
export const ADMIN_V2_BASE = "/admin-v2";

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
 * 生成 v2 页面 URL（含 basename + 路径参数 + query）。
 *
 * - 路径参数按 `encodeURIComponent` 编码；缺参直接抛错，避免拼出 `:agentId` 死链。
 * - 同页详情路径（如 contests 的 `contests/:contestId`）：传了 `contestId` 走详情，
 *   不传走列表；两条路径都由 path 唯一性校验覆盖。
 * - query 的 undefined / null / 空串不发到 URL；数组展开为重复 key。
 */
export function v2Path(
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
  const pathname = resolved ? `${ADMIN_V2_BASE}/${resolved}` : ADMIN_V2_BASE;
  return `${pathname}${buildQuery(query)}`;
}

/** 抽取模板上的参数名（测试与调用方校验用）。 */
export function v2PathParamNames(template: string): readonly string[] {
  return templateParams(template);
}
