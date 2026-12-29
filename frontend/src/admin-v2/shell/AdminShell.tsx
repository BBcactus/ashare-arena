import { useCallback, useEffect, useRef, useState } from "react";
import { Outlet, useLocation } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { useMediaQuery } from "@/lib/use-media-query";
import { cn } from "@/lib/utils";
import { useAdminOverviewBadgeCounts } from "../pages/overview/use-overview-data";
import { ADMIN_BREADCRUMBS, type AdminRoute } from "../routes";
import { AdminSidebar } from "./AdminSidebar";
import { AdminTopbar } from "./AdminTopbar";
import {
  BreadcrumbTailContext,
  type AdminBreadcrumbItem,
} from "./Breadcrumbs";
import { AdminCommandMenu } from "./CommandMenu";
import { isCommandMenuShortcut } from "./command-model";
import { AdminRouteErrorBoundary } from "./ErrorBoundary";
import {
  applyThemeToDocument,
  readStoredSidebarCollapsed,
  readStoredTheme,
  writeStoredSidebarCollapsed,
  writeStoredTheme,
  type AdminTheme,
} from "./preferences";
import { adminRouteHrefForLocation, matchAdminRouteName } from "./route-match";

/**
 * 管理后台 v2 总壳（T0.2）。
 *
 * 布局（见 docs/design/admin-console-redesign.md §3）：
 * - ≥1024：左侧 w-60 侧栏，可折叠为 w-14 图标列，状态存 localStorage["admin-v2:sidebar"]；
 * - 768–1023：默认折叠为图标列，点开为左侧浮层（不写 localStorage）；
 * - <768：侧栏收进左侧 Sheet 抽屉，顶栏左侧菜单按钮打开。
 * 顶栏 sticky h-14；主区 max-w-[1440px]，无横向页面滚动。
 * 页面级错误边界只包 `<Outlet/>`，单页崩溃时侧栏/顶栏仍可用。
 *
 * 全局 Toaster 已在 `src/main.tsx` 挂载（共享文件不在本任务改动清单），本壳不重复挂。
 * `/admin-v2` 未登录守卫（RequireAdminV2）由 T0.3 接入；本壳只按 `adminMeQueryOptions` 展示用户信息。
 */
export interface AdminShellProps {
  /** 仅测试/嵌入时覆盖路由表；正常运行用 `ADMIN_ROUTES`。 */
  readonly routes?: readonly AdminRoute[];
}

export function AdminShell({ routes }: AdminShellProps = {}) {
  const location = useLocation();
  const meQuery = useQuery(adminMeQueryOptions);
  const principal = meQuery.data ?? null;
  // 侧栏徽标数据源（T1.1）：与运行总览共用同一组查询（同一组 key，React Query 去重）。
  const badgeCounts = useAdminOverviewBadgeCounts(principal);

  const isDesktop = useMediaQuery("(min-width: 1024px)");
  const isTablet = useMediaQuery("(min-width: 768px) and (max-width: 1023.98px)");

  const [desktopCollapsed, setDesktopCollapsed] = useState<boolean>(() =>
    readStoredSidebarCollapsed(),
  );
  const [tabletOpen, setTabletOpen] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [commandOpen, setCommandOpen] = useState(false);
  const [theme, setTheme] = useState<AdminTheme>(() => readStoredTheme());

  const collapsed = isTablet ? !tabletOpen : isDesktop ? desktopCollapsed : false;
  const showTabletOverlay = isTablet && tabletOpen;

  // 面包屑尾项（对象名）由页面通过 useBreadcrumbTail 设置；离开该页面后按 pathname 自动失效
  const pathnameRef = useRef(location.pathname);
  pathnameRef.current = location.pathname;
  const [tailState, setTailState] = useState<{ pathname: string; value: string | null }>({
    pathname: location.pathname,
    value: null,
  });
  const setBreadcrumbTail = useCallback((value: string | null) => {
    setTailState({ pathname: pathnameRef.current, value });
  }, []);
  const breadcrumbTail =
    tailState.pathname === location.pathname ? tailState.value : null;

  // 主题写到 <html class="dark">；卸载时恢复进入前状态，避免影响非 admin-v2 页面
  useEffect(() => {
    if (typeof document === "undefined") return;
    const root = document.documentElement;
    const hadDark = root.classList.contains("dark");
    applyThemeToDocument(theme, root);
    return () => {
      root.classList.toggle("dark", hadDark);
    };
  }, [theme]);

  // 路由变化：关掉临时导航浮层与命令面板
  useEffect(() => {
    setMobileOpen(false);
    setTabletOpen(false);
    setCommandOpen(false);
  }, [location.pathname, location.search]);

  // 视口跨界时收起不再适用的临时层
  useEffect(() => {
    if (!isTablet) setTabletOpen(false);
  }, [isTablet]);
  useEffect(() => {
    if (isDesktop || isTablet) setMobileOpen(false);
  }, [isDesktop, isTablet]);

  // Ctrl+K / ⌘K 打开命令面板
  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (!isCommandMenuShortcut(event)) return;
      event.preventDefault();
      setCommandOpen((current) => !current);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  // 平板浮层按 Esc 收起
  useEffect(() => {
    if (!tabletOpen || typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setTabletOpen(false);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [tabletOpen]);

  const handleToggleSidebar = useCallback(() => {
    if (isTablet) {
      setTabletOpen((current) => !current);
      return;
    }
    const next = !desktopCollapsed;
    setDesktopCollapsed(next);
    writeStoredSidebarCollapsed(next);
  }, [desktopCollapsed, isTablet]);

  const handleToggleTheme = useCallback(() => {
    setTheme((current) => {
      const next: AdminTheme = current === "dark" ? "light" : "dark";
      writeStoredTheme(next);
      return next;
    });
  }, []);

  const closeTransientNav = useCallback(() => {
    setTabletOpen(false);
    setMobileOpen(false);
  }, []);

  const routeTable = routes ?? undefined;
  const currentRouteName = matchAdminRouteName(location.pathname, routeTable);
  const breadcrumbRoutes = currentRouteName ? ADMIN_BREADCRUMBS[currentRouteName] : [];
  const breadcrumbItems: AdminBreadcrumbItem[] = breadcrumbRoutes.map((route) => ({
    label: route.label,
    to: adminRouteHrefForLocation(route, location.pathname) ?? undefined,
  }));

  return (
    <BreadcrumbTailContext.Provider value={setBreadcrumbTail}>
      <div className="admin-v2-root min-h-screen bg-background text-foreground">
        <a
          href="#admin-v2-main"
          className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-[60] focus:rounded-md focus:bg-primary focus:px-3 focus:py-2 focus:text-sm focus:text-primary-foreground focus:shadow-lg"
        >
          跳到主要内容
        </a>

        <div className="flex min-h-screen w-full">
          <div
            className={cn(
              "hidden shrink-0 md:block",
              showTabletOverlay
                ? "fixed inset-y-0 left-0 z-50 shadow-xl"
                : "sticky top-0 h-screen",
            )}
          >
            <AdminSidebar
              principal={principal}
              collapsed={collapsed}
              routes={routeTable}
              badgeCounts={badgeCounts}
              onToggleCollapse={collapsed ? undefined : handleToggleSidebar}
              onNavigate={closeTransientNav}
              className="h-full"
            />
          </div>
          {showTabletOverlay ? (
            <div
              aria-hidden="true"
              className="fixed inset-0 z-40 hidden bg-black/40 md:block"
              onClick={() => setTabletOpen(false)}
            />
          ) : null}

          <div className="flex min-w-0 flex-1 flex-col">
            <AdminTopbar
              breadcrumbItems={breadcrumbItems}
              breadcrumbTail={breadcrumbTail}
              collapsed={collapsed}
              theme={theme}
              principal={principal}
              onToggleSidebar={handleToggleSidebar}
              onOpenMobileNav={() => setMobileOpen(true)}
              onOpenCommandMenu={() => setCommandOpen(true)}
              onToggleTheme={handleToggleTheme}
            />
            <main
              id="admin-v2-main"
              tabIndex={-1}
              className="mx-auto w-full min-w-0 max-w-[1440px] flex-1 space-y-6 px-4 py-4 focus-visible:outline-none md:px-6 md:py-6"
            >
              <AdminRouteErrorBoundary
                resetKeys={[location.pathname, location.search]}
              >
                <Outlet />
              </AdminRouteErrorBoundary>
            </main>
          </div>
        </div>

        <Sheet open={mobileOpen} onOpenChange={setMobileOpen}>
          <SheetContent
            side="left"
            className="w-60 p-0 [&>button]:hidden"
            aria-describedby={undefined}
          >
            <SheetTitle className="sr-only">管理后台导航</SheetTitle>
            <AdminSidebar
              principal={principal}
              collapsed={false}
              routes={routeTable}
              badgeCounts={badgeCounts}
              onClose={() => setMobileOpen(false)}
              onNavigate={closeTransientNav}
              className="h-full w-full"
            />
          </SheetContent>
        </Sheet>

        <AdminCommandMenu
          open={commandOpen}
          onOpenChange={setCommandOpen}
          principal={principal}
          theme={theme}
          onToggleTheme={handleToggleTheme}
          routes={routeTable}
        />
      </div>
    </BreadcrumbTailContext.Provider>
  );
}
