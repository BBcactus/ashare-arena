/** 与后台 has_permission 一致：精确权限、全权和段级通配。 */
export function hasAdminPermission(granted: readonly string[] | undefined, needed: string): boolean {
  return Boolean(granted?.some((permission) =>
    permission === "*" || permission === needed ||
    (permission.endsWith(":*") && needed.startsWith(permission.slice(0, -1)))
  ));
}
