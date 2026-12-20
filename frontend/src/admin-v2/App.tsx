import {
  Suspense,
  lazy,
  useEffect,
  type ComponentType,
  type LazyExoticComponent,
  type ReactNode,
} from "react";
import { Route, Routes, useLocation } from "react-router";
import { Skeleton } from "@/components/ui/skeleton";
import { NotFoundPage } from "./pages/errors/NotFoundPage";
import {
  ADMIN_ROUTES,
  findAdminRouteByName,
  type AdminRoute,
} from "./routes";
import { AdminShell } from "./shell/AdminShell";
import { AdminRouteErrorBoundary } from "./shell/ErrorBoundary";
import { applyAdminScopeToDocument } from "./shell/preferences";
import { RequireAdminV2 } from "./shell/RequireAdminV2";
import { activateAdminBase } from "./paths";

/**
 * admin-v2 应用入口（T0.2 壳；T0.3 接守卫与壳外页；T5.1 接管 `/admin/*`）。
 *
 * 在 `src/App.tsx` 以 `/admin-v2/*` 与 `/admin/*` 两个前缀懒加载挂载；内部用嵌套 `<Routes>`：
 * - `login`、`403` 两个 hidden 路由在壳外独立渲染（各自整屏）；
 * - 其它所有路由（含 `*` 404 兜底）统一包在 `RequireAdminV2` 里；
 * - 通过守卫后进入 `AdminShell` 布局路由，页面经 `page-registry` 懒加载。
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

/** 壳外独立页（登录 / 403）：仍挂整屏错误边界，渲染异常不白屏。 */
function StandaloneRoutePage({ route }: { readonly route: AdminRoute }) {
  const location = useLocation();
  return (
    <div className="admin-v2-root min-h-screen bg-background text-foreground">
      <AdminRouteErrorBoundary resetKeys={[location.pathname, location.search]}>
        <AdminRoutePage route={route} />
      </AdminRouteErrorBoundary>
    </div>
  );
}

const STANDALONE_ROUTE_NAMES: ReadonlySet<string> = new Set(["login", "forbidden"]);

function buildShellRoutes(): ReactNode[] {
  const nodes: ReactNode[] = [];
  for (const route of ADMIN_ROUTES) {
    if (STANDALONE_ROUTE_NAMES.has(route.name)) continue;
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
    <Route key="admin-v2:fallback" path="*" element={<NotFoundPage />} />,
  );
  return nodes;
}

const SHELL_ROUTES = buildShellRoutes();

export function AdminV2App() {
  const location = useLocation();
  // 先按当前 pathname 激活 base（/admin 或 /admin-v2），本渲染内所有 v2Path 内链都跟随前缀
  activateAdminBase(location.pathname);
  // 整个 admin 子树（含登录/403/加载态/portal）挂 html.admin-v2，供 index.css 暗色 token 覆盖
  useEffect(() => {
    applyAdminScopeToDocument(true);
    return () => {
      applyAdminScopeToDocument(false);
      // 不在这里 resetAdminBase()：React 严格模式会 mount → cleanup → mount，
      // cleanup 复位会让已挂载的子组件在后续重渲染时拼回 /admin-v2 前缀。
      // 每次挂载/路由变化都由上面的 activateAdminBase(location.pathname) 覆盖；
      // 卸载后非 admin 路由不消费 v2Path。
    };
  }, []);
  const loginRoute = findAdminRouteByName("login");
  const forbiddenRoute = findAdminRouteByName("forbidden");

  return (
    <Routes>
      {loginRoute ? (
        <Route
          path={loginRoute.path}
          element={<StandaloneRoutePage route={loginRoute} />}
        />
      ) : null}
      {forbiddenRoute ? (
        <Route
          path={forbiddenRoute.path}
          element={<StandaloneRoutePage route={forbiddenRoute} />}
        />
      ) : null}
      <Route element={<RequireAdminV2 />}>
        <Route element={<AdminShell />}>{SHELL_ROUTES}</Route>
      </Route>
    </Routes>
  );
}

export default AdminV2App;
