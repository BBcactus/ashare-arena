import { Link, useLocation } from "react-router-dom";

import { NAV_ITEMS } from "@/components/layout/app-layout";
import { cn } from "@/lib/utils";
import { ClipboardCheck } from "lucide-react";
import { useConfigRequests } from "@/lib/config-request-queries";
import { pendingRequestCount } from "@/lib/config-request-utils";

export function MobileTabBar() {
  const { pathname } = useLocation();
  const pendingRequests = useConfigRequests("pending");
  const pendingCount = pendingRequestCount(pendingRequests.data?.items ?? []);

  return (
    <nav
      aria-label="主导航"
      className="fixed inset-x-0 bottom-0 z-40 flex border-t bg-background/95 pb-[env(safe-area-inset-bottom)] backdrop-blur min-[900px]:hidden"
    >
      {NAV_ITEMS.map(({ to, label, icon: Icon }) => {
        const active = pathname === to || pathname.startsWith(`${to}/`);
        return (
          <Link
            key={to}
            to={to}
            aria-current={active ? "page" : undefined}
            className={cn(
              "flex flex-1 flex-col items-center gap-0.5 py-2",
              active ? "text-foreground" : "text-muted-foreground"
            )}
          >
            <Icon className="size-5" aria-hidden="true" />
            <span className="text-[10px]">{label}</span>
          </Link>
        );
      })}
      <Link
        to="/me/config-requests"
        aria-current={pathname === "/me/config-requests" ? "page" : undefined}
        className={cn(
          "relative flex flex-1 flex-col items-center gap-0.5 py-2",
          pathname === "/me/config-requests" ? "text-foreground" : "text-muted-foreground"
        )}
      >
        <ClipboardCheck className="size-5" aria-hidden="true" />
        <span className="text-[10px]">审批</span>
        {pendingCount > 0 ? <span className="absolute right-1/4 top-0 min-w-4 rounded-full bg-destructive px-1 text-center text-[10px] leading-4 text-destructive-foreground">{pendingCount}</span> : null}
      </Link>
    </nav>
  );
}
