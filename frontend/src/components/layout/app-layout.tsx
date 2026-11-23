import { useEffect, useState } from "react";
import { Link, Outlet, useLocation } from "react-router-dom";
import {
  LineChart,
  Menu,
  MessageCircle,
  Star,
  Trophy,
  User,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { ErrorBoundary } from "@/components/ui/error-boundary";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { GlobalSearch } from "@/components/layout/global-search";
import { IndexTicker } from "@/components/layout/index-ticker";
import { MarketClock } from "@/components/layout/market-clock";
import { MarketSession } from "@/components/layout/market-session";
import { NotificationBell } from "@/components/layout/notification-bell";
import { UserMenu } from "@/components/layout/user-menu";
import { cn } from "@/lib/utils";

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
    </nav>
  );
}

/** 左侧导航（抽屉式左栏：宽栏 212px，可折叠成图标栏）。 */
export function AppLayout() {
  const { pathname, search } = useLocation();
  const [collapsed, setCollapsed] = useRailCollapsed();
  const [drawerOpen, setDrawerOpen] = useState(false);

  useEffect(() => {
    setDrawerOpen(false);
  }, [pathname]);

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
          <div className="ml-auto flex items-center gap-3">
            <GlobalSearch />
            <NotificationBell />
            <UserMenu />
            <MarketClock />
          </div>
        </header>

        <header className="sticky top-0 z-30 flex h-14 items-center gap-2 border-b bg-background/95 px-2 backdrop-blur min-[900px]:hidden sm:px-4">
          <Button
            variant="ghost"
            size="icon"
            aria-label="打开导航"
            onClick={() => setDrawerOpen(true)}
          >
            <Menu />
          </Button>
          <span className="hidden shrink-0 text-sm font-semibold sm:inline">缅A竞技台</span>
          <GlobalSearch className="min-w-0 w-auto flex-1" />
          <NotificationBell />
          <UserMenu collapsed />
          <MarketClock />
        </header>

        <main className="flex-1">
          <div className="mx-auto w-full max-w-[1200px] px-4 py-4">
            <ErrorBoundary key={pathname + search}>
              <Outlet />
            </ErrorBoundary>
          </div>
        </main>
      </div>

      <Sheet open={drawerOpen} onOpenChange={setDrawerOpen}>
        <SheetContent side="left" className="w-[240px] p-0">
          <SheetHeader className="border-b px-4 py-3 text-left">
            <SheetTitle>缅A竞技台</SheetTitle>
          </SheetHeader>
          <div className="p-2">
            <NavLinks
              pathname={pathname}
              onNavigate={() => setDrawerOpen(false)}
            />
          </div>
        </SheetContent>
      </Sheet>
    </div>
  );
}
