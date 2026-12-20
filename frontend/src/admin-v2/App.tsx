import {
  Suspense,
  lazy,
  type ComponentType,
  type LazyExoticComponent,
  type ReactNode,
} from "react";
import { Navigate, Route, Routes, useLocation } from "react-router";
import { Skeleton } from "@/components/ui/skeleton";
import { ADMIN_V2_BASE } from "./paths";
import {
  ADMIN_ROUTES,
  findAdminRouteByName,
  type AdminRoute,
} from "./routes";
import { AdminShell } from "./shell/AdminShell";
import { AdminRouteErrorBoundary } from "./shell/ErrorBoundary";

/**
 * admin-v2 应用入口（T0.2）。
 *
 * 只在 `src/App.tsx` 以 `/admin-v2/*` 懒加载挂载；内部用嵌套 `<Routes>`：
 * - `login`（hidden 路由）在壳外、独立整屏错误边界（T0.3 接登录页）；
 * - 其余元数据路由（含 403、详情页）走 `AdminShell` 布局路由，`*` 兜底回运行总览；
 * - 页面组件经 `page-registry` 的 `loadAdminPage` 懒加载，T0.2 注册表为空 → 页面未实现时由
 *   页面级 ErrorBoundary 兜底（不白屏），T0.3+ 往注册表里补页面即可。
 */

type AdminLazyPage = LazyExoticComponent<ComponentType>;

const lazyPages = new Map<string, AdminLazyPage>();

function adminLazyPage(route: AdminRoute): AdminLazyPage {
  const cached = lazyPages.get(route.name);
  if (cached) return cached;
  const Page = lazy(route.element);
  lazyPages.set(route.name, Page);
  return Page;
}

function AdminPageLoading() {
  return (
    <div className="space-y-6" aria-busy="true" aria-live="polite">
      <span className="sr-only">正在加载页面</span>
      <div className="space-y-2">
        <Skeleton className="h-6 w-40" />
        <Skeleton className="h-4 w-72 max-w-full" />
      </div>
      <Skeleton className="h-64 w-full" />
    </div>
  );
}

function AdminRoutePage({ route }: { readonly route: AdminRoute }) {
  const Page = adminLazyPage(route);
  return (
    <Suspense fallback={<AdminPageLoading />}>
      <Page />
    </Suspense>
  );
}

function buildShellRoutes(): ReactNode[] {
  const nodes: ReactNode[] = [];
  for (const route of ADMIN_ROUTES) {
    if (route.name === "login") continue;
    if (route.path === "") {
      nodes.push(
        <Route
          key={`${route.name}:index`}
          index
          element={<AdminRoutePage route={route} />}
        />,
      );
    } else {
      nodes.push(
        <Route
          key={`${route.name}:path`}
          path={route.path}
          element={<AdminRoutePage route={route} />}
        />,
      );
    }
    if (route.detailPath) {
      nodes.push(
        <Route
          key={`${route.name}:detail`}
          path={route.detailPath}
          element={<AdminRoutePage route={route} />}
        />,
      );
    }
  }
  nodes.push(
    <Route key="admin-v2:fallback" path="*" element={<Navigate to={ADMIN_V2_BASE} replace />} />,
  );
  return nodes;
}

const SHELL_ROUTES = buildShellRoutes();

export function AdminV2App() {
  const location = useLocation();
  const loginRoute = findAdminRouteByName("login");

  return (
    <Routes>
      {loginRoute ? (
        <Route
          path={loginRoute.path}
          element={
            <div className="admin-v2-root flex min-h-screen items-center justify-center bg-background px-4 py-6 text-foreground">
              <div className="w-full max-w-[400px]">
                <AdminRouteErrorBoundary
                  resetKeys={[location.pathname, location.search]}
                >
                  <AdminRoutePage route={loginRoute} />
                </AdminRouteErrorBoundary>
              </div>
            </div>
          }
        />
      ) : null}
      <Route element={<AdminShell />}>{SHELL_ROUTES}</Route>
    </Routes>
  );
}

export default AdminV2App;
