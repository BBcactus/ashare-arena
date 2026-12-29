/** 与后台 has_permission 一致：精确权限、全权和段级通配。 */
export function hasAdminPermission(granted: readonly string[] | undefined, needed: string): boolean {
  return Boolean(granted?.some((permission) =>
    permission === "*" || permission === needed ||
    (permission.endsWith(":*") && needed.startsWith(permission.slice(0, -1)))
  ));
}

/** 超级管理员（`super_admin` 角色或 `*` 全权）：仅用于 `superAdminOnly` 导航/入口过滤，不放宽接口权限。 */
export function isSuperAdmin(principal: {
  role: { name: string };
  permissions: readonly string[];
}): boolean {
  return principal.role.name === "super_admin" || principal.permissions.includes("*");
}
