import { adminBaseFromPathname, adminPath, currentAdminBase } from "../paths";
import { ADMIN_ROUTES, type AdminRoute, type AdminRouteName } from "../routes";

function stripQueryAndHash(pathname: string): string {
  const queryIndex = pathname.indexOf("?");
  const hashIndex = pathname.indexOf("#");
  let end = pathname.length;
  if (queryIndex >= 0) end = Math.min(end, queryIndex);
  if (hashIndex >= 0) end = Math.min(end, hashIndex);
  return pathname.slice(0, end);
}

function splitSegments(value: string): string[] {
  return value.split("/").filter((segment) => segment.length > 0);
}

function matchesTemplate(template: string, relative: string): boolean {
  const expected = splitSegments(template);
  const actual = splitSegments(relative);
  if (expected.length !== actual.length) return false;
  return expected.every((segment, index) =>
    segment.startsWith(":") ? actual[index].length > 0 : segment === actual[index],
  );
}

/**
 * 当前浏览器路径命中的 admin-v2 路由名（只认元数据里的 `path` / `detailPath`）。
 * 同时支持 `/admin-v2/...` 与 T5.1 切换后的 `/admin/...` 两个前缀；
 * 没命中返回 null（调用方按未知路径处理，例如命令面板不列当前页动作）。
 */
export function matchAdminRouteName(
  pathname: string,
  routes: readonly AdminRoute[] = ADMIN_ROUTES,
): AdminRouteName | null {
  const clean = stripQueryAndHash(pathname).replace(/\/+$/, "");
  const base = adminBaseFromPathname(clean);
  if (!base) return null;
  const relative = clean === base ? "" : clean.slice(base.length + 1);
  for (const route of routes) {
    if (matchesTemplate(route.path, relative)) return route.name;
    if (route.detailPath && matchesTemplate(route.detailPath, relative)) return route.name;
  }
  return null;
}

/**
 * 从当前 location 推算某条元数据路由的链接（面包屑沿 parent 链上溯时，
 * 祖先模板里的 `:param` 从当前路径前缀取值；取不到返回 null，调用方渲染成纯文本）。
 * 链接沿用当前路径的 base（`/admin` 或 `/admin-v2`）。
 */
export function adminRouteHrefForLocation(
  route: AdminRoute,
  pathname: string,
): string | null {
  const clean = stripQueryAndHash(pathname).replace(/\/+$/, "");
  const base = adminBaseFromPathname(clean) ?? currentAdminBase();
  if (route.path === "") return base;
  const fullPrefix = `${base}/${route.path}`;
  const expected = splitSegments(fullPrefix);
  const actual = splitSegments(clean);
  if (actual.length < expected.length) return null;
  const params: Record<string, string> = {};
  for (let index = 0; index < expected.length; index += 1) {
    const segment = expected[index];
    const actualSegment = actual[index];
    if (!actualSegment) return null;
    if (segment.startsWith(":")) {
      try {
        params[segment.slice(1)] = decodeURIComponent(actualSegment);
      } catch {
        return null;
      }
    } else if (segment !== actualSegment) {
      return null;
    }
  }
  try {
    // 带 detailPath 的列表页（如 contests）在详情地址下仍应链到列表，不加末尾参数
    return adminPath(base, route.name, params);
  } catch {
    return null;
  }
}
