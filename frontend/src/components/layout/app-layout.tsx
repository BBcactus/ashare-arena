import { useEffect, useState } from "react";
import { Link, Outlet, useLocation } from "react-router-dom";
import {
  LineChart,
  Menu,
  MessageCircle,
  Star,
  Trophy,
  User,
  ClipboardCheck,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { ErrorBoundary } from "@/components/ui/error-boundary";
import { GlobalSearch } from "@/components/layout/global-search";
import { IndexTicker } from "@/components/layout/index-ticker";
import { MarketClock } from "@/components/layout/market-clock";
import { MarketSession } from "@/components/layout/market-session";
import { MobileTabBar } from "@/components/layout/mobile-tab-bar";
import { NotificationBell } from "@/components/layout/notification-bell";
import { UserMenu } from "@/components/layout/user-menu";
import { cn } from "@/lib/utils";
import { useConfigRequests } from "@/lib/config-request-queries";
import { pendingRequestCount } from "@/lib/config-request-utils";

export const NAV_ITEMS = [
  { to: "/market", label: "行情", icon: LineChart },
  { to: "/watchlist", label: "自选", icon: Star },
  { to: "/chat", label: "对话", icon: MessageCircle },
  { to: "/arena", label: "大赛", icon: Trophy },
  { to: "/me", label: "我的", icon: User },
] as const;

const RAIL_KEY = "ashare.rail.collapsed";

function useRailCollapsed() {
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      const saved = window.localStorage.getItem(RAIL_KEY);
      return saved === null ? window.innerWidth < 1200 : saved === "true";
    } catch {
      return false;
    }
  });
  useEffect(() => {
    try {
      window.localStorage.setItem(RAIL_KEY, String(collapsed));
    } catch {
      /* 隐私模式下写不进去就按内存状态走 */
    }
  }, [collapsed]);
  return [collapsed, setCollapsed] as const;
}

interface NavLinksProps {
  pathname: string;
  collapsed?: boolean;
  onNavigate?: () => void;
}

function NavLinks({ pathname, collapsed = false, onNavigate }: NavLinksProps) {
  const pendingRequests = useConfigRequests("pending");
  const pendingCount = pendingRequestCount(pendingRequests.data?.items ?? []);
  const isActive = (to: string) =>
    pathname === to || pathname.startsWith(`${to}/`);

  return (
    <nav className="flex flex-col gap-1">
      {NAV_ITEMS.map(({ to, label, icon: Icon }) => {
        const active = isActive(to);
        return (
          <Button
            key={to}
            asChild
            variant={active ? "secondary" : "ghost"}
            className={cn(
              "h-10 justify-start gap-3 px-3",
              collapsed && "w-10 justify-center px-0"
            )}
            title={collapsed ? label : undefined}
          >
            <Link to={to} onClick={onNavigate}>
              <Icon />
              {!collapsed && <span className="truncate">{label}</span>}
            </Link>
          </Button>
        );
      })}
      <Button
        asChild
        variant={isActive("/me/config-requests") ? "secondary" : "ghost"}
        className={cn(
          "h-10 justify-start gap-3 px-3",
          collapsed && "w-10 justify-center px-0"
        )}
        title={collapsed ? "审批" : undefined}
      >
        <Link to="/me/config-requests" onClick={onNavigate}>
          <span className="relative">
            <ClipboardCheck />
            {!collapsed && pendingCount > 0 ? <span className="absolute -right-3 -top-2 min-w-4 rounded-full bg-destructive px-1 text-center text-[10px] leading-4 text-destructive-foreground">{pendingCount}</span> : null}
          </span>
          {!collapsed && <span className="truncate">审批</span>}
          {collapsed && pendingCount > 0 ? <span className="sr-only">{pendingCount} 条待审批</span> : null}
        </Link>
      </Button>
    </nav>
  );
}

/** 左侧导航（抽屉式左栏：宽栏 212px，可折叠成图标栏）。 */
export function AppLayout() {
  const { pathname, search } = useLocation();
  const [collapsed, setCollapsed] = useRailCollapsed();

  return (
    <div className="flex min-h-screen bg-background">
      <aside
        className={cn(
          "sticky top-0 hidden h-screen shrink-0 flex-col gap-4 border-r bg-background px-2 py-3 transition-[width] min-[900px]:flex",
          collapsed ? "w-[60px]" : "w-[212px]"
        )}
      >
        <div className="flex items-center gap-2 px-1">
          <span className="grid h-9 w-9 shrink-0 place-items-center rounded-md bg-foreground text-background">
            <LineChart className="size-5" />
          </span>
          {!collapsed && (
            <span className="min-w-0 flex-1 truncate text-sm font-semibold">
              缅A竞技台
            </span>
          )}
        </div>

        <NavLinks pathname={pathname} collapsed={collapsed} />
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 hidden h-14 items-center gap-3 border-b bg-background/90 px-4 backdrop-blur min-[900px]:flex">
          <Button
            variant="ghost"
            size="icon"
            aria-label={collapsed ? "展开导航" : "收起导航"}
            aria-expanded={!collapsed}
            onClick={() => setCollapsed(!collapsed)}
          >
            <Menu />
          </Button>
          <MarketSession />
          <IndexTicker />
          <div className="ml-auto flex shrink-0 items-center gap-3">
            <GlobalSearch />
            <NotificationBell />
            <UserMenu />
            <MarketClock />
          </div>
        </header>

        <header className="sticky top-0 z-30 flex h-14 items-center gap-2 border-b bg-background/95 px-2 backdrop-blur min-[900px]:hidden sm:px-4">
          <span className="hidden shrink-0 text-sm font-semibold sm:inline">缅A竞技台</span>
          <GlobalSearch className="ml-auto min-w-0 shrink" />
          <NotificationBell />
          <UserMenu collapsed />
          <MarketClock />
        </header>

        <main className="flex-1">
          <div className="mx-auto w-full max-w-[1200px] px-4 pt-4 pb-[calc(4rem+env(safe-area-inset-bottom))] min-[900px]:pb-4">
            <ErrorBoundary key={pathname + search}>
              <Outlet />
            </ErrorBoundary>
          </div>
        </main>
      </div>

      <MobileTabBar />
    </div>
  );
}
