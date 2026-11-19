import { Link, Outlet, useLocation } from "react-router-dom";
import { LineChart, MessageCircle, Star, Trophy, User } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export const NAV_ITEMS = [
  { to: "/market", label: "行情", icon: LineChart },
  { to: "/watchlist", label: "自选", icon: Star },
  { to: "/chat", label: "对话", icon: MessageCircle },
  { to: "/arena", label: "大赛", icon: Trophy },
  { to: "/me", label: "我的", icon: User },
] as const;

export function AppLayout() {
  const { pathname } = useLocation();
  const isActive = (to: string) => pathname === to || pathname.startsWith(`${to}/`);

  return (
    <div className="flex min-h-full flex-col bg-background">
      <header className="sticky top-0 z-40 hidden border-b bg-background/95 backdrop-blur lg:block">
        <div className="mx-auto flex h-14 w-full max-w-[1200px] items-center gap-1 px-4">
          <span className="mr-4 text-base font-bold tracking-tight">
            ashare-arena
          </span>
          <nav className="flex items-center gap-1">
            {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
              <Button
                key={to}
                asChild
                variant={isActive(to) ? "secondary" : "ghost"}
                size="sm"
              >
                <Link to={to} className="gap-2">
                  <Icon />
                  {label}
                </Link>
              </Button>
            ))}
          </nav>
        </div>
      </header>

      <main className="flex-1 pb-20 lg:pb-0">
        <div className="mx-auto w-full max-w-[1200px] px-4 py-4 lg:py-6">
          <Outlet />
        </div>
      </main>

      <nav className="fixed inset-x-0 bottom-0 z-40 border-t bg-background/95 backdrop-blur lg:hidden">
        <div className="grid grid-cols-5">
          {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
            <Button
              key={to}
              asChild
              variant="ghost"
              className={cn(
                "h-auto flex-col gap-1 rounded-none py-2 text-xs font-medium text-muted-foreground [&_svg]:size-5",
                isActive(to) && "text-foreground"
              )}
            >
              <Link to={to}>
                <Icon />
                {label}
              </Link>
            </Button>
          ))}
        </div>
      </nav>
    </div>
  );
}
