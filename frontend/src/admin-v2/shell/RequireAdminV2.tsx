import type { ReactNode } from "react";
import { Navigate, Outlet, useLocation } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Skeleton } from "@/components/ui/skeleton";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { ConnectionError } from "../pages/errors/ConnectionError";
import { findAdminRouteByName } from "../routes";
import { ForcePasswordChange } from "./ForcePasswordChange";
import { resolveAdminGuard } from "./guard-model";
import { matchAdminRouteName } from "./route-match";

/**
 * admin-v2 路由守卫（T0.3）：挂在 `AdminShell` 外层，包住所有业务路由。
 *
 * 判定逻辑全在纯函数 `resolveAdminGuard`：
 * - 拉 `/admin/me` 中 → 居中骨架屏；
 * - 401 → 登录页（`?next=` 保留当前 pathname+search）；403 → `/admin-v2/403`（不跳登录）；
 * - 5xx/断网 → `ConnectionError`（可重试/reload）；
 * - `must_change_password` → `ForcePasswordChange`（整屏，不进壳）；
 * - 路由权限点不足 → `/admin-v2/403`（带所需权限点与来源路径）；
 * - 通过 → 渲染 children 或 `<Outlet/>`。
 */
export interface RequireAdminV2Props {
  readonly children?: ReactNode;
}

function AdminGuardLoading() {
  return (
    <div className="admin-v2-root flex min-h-screen items-center justify-center bg-background px-4 py-6 text-foreground">
      <div
        className="w-full max-w-md space-y-4"
        aria-busy="true"
        aria-live="polite"
      >
        <span className="sr-only">正在确认管理员身份</span>
        <Skeleton className="h-6 w-32" />
        <Skeleton className="h-4 w-64 max-w-full" />
        <Skeleton className="h-40 w-full" />
      </div>
    </div>
  );
}

export function RequireAdminV2({ children }: RequireAdminV2Props) {
  const location = useLocation();
  const meQuery = useQuery(adminMeQueryOptions);
  const routeName = matchAdminRouteName(location.pathname);
  const route = routeName ? findAdminRouteByName(routeName) : undefined;
  const decision = resolveAdminGuard({
    isPending: meQuery.isPending,
    error: meQuery.error,
    principal: meQuery.data,
    pathname: location.pathname,
    search: location.search,
    route,
  });

  switch (decision.kind) {
    case "loading":
      return <AdminGuardLoading />;
    case "login":
      return <Navigate to={decision.to} replace />;
    case "forbidden":
      return <Navigate to={decision.to} state={decision.state} replace />;
    case "connection":
      return (
        <ConnectionError
          error={meQuery.error}
          status={decision.status}
          onRetry={() => {
            void meQuery.refetch();
          }}
        />
      );
    case "force-password":
      return <ForcePasswordChange principal={meQuery.data} />;
    case "allow":
      return <>{children ?? <Outlet />}</>;
  }
}

export default RequireAdminV2;
