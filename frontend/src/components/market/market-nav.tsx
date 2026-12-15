import { Link, useLocation } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { useHorizontalOverflow } from "@/lib/use-horizontal-overflow";
import { cn } from "@/lib/utils";

export interface MarketNavItem {
  label: string;
  to: string;
  /** 详情页也归到所属栏目，例如 `/market/stock/:code` 高亮「个股」。 */
  extraPrefixes?: string[];
  /** 总览只在 `/market` 精确命中，避免在子页也亮着。 */
  exact?: boolean;
}

export const MARKET_NAV_ITEMS: MarketNavItem[] = [
  { label: "行情总览", to: "/market", exact: true },
  { label: "指数", to: "/market/indexes", extraPrefixes: ["/market/index/"] },
  { label: "个股", to: "/market/stocks", extraPrefixes: ["/market/stock/"] },
  { label: "竞价", to: "/market/auction" },
  { label: "涨停天梯", to: "/market/limit-up" },
  { label: "板块", to: "/market/sectors" },
  { label: "相对强度", to: "/market/relative-strength" },
  { label: "龙虎榜", to: "/market/dragon-tiger" },
  { label: "资讯", to: "/market/news" },
];

/** 行情区二级导航：页内横向滚动，当前栏目用 `aria-current="page"` 标出。 */
export function isMarketNavActive(pathname: string, item: MarketNavItem): boolean {
  if (item.exact) return pathname === item.to;
  if (pathname === item.to || pathname.startsWith(`${item.to}/`)) return true;
  return (item.extraPrefixes ?? []).some((prefix) => pathname.startsWith(prefix));
}

export function MarketNav({ className }: { className?: string }) {
  const { pathname } = useLocation();
  const overflow = useHorizontalOverflow<HTMLElement>();

  return (
    <div className="relative">
      <nav
        ref={overflow.ref}
        aria-label="行情导航"
        className={cn("flex gap-1.5 overflow-x-auto pb-1", className)}
      >
        {MARKET_NAV_ITEMS.map((item) => {
          const active = isMarketNavActive(pathname, item);
          return (
            <Button
              key={item.to}
              asChild
              size="sm"
              variant={active ? "secondary" : "ghost"}
              className="shrink-0"
            >
              <Link
                to={item.to}
                aria-current={active ? "page" : undefined}
              >
                {item.label}
              </Link>
            </Button>
          );
        })}
      </nav>
      {overflow.atStart ? null : (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-y-0 left-0 w-6 bg-gradient-to-r from-background to-transparent"
        />
      )}
      {overflow.atEnd ? null : (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-y-0 right-0 w-6 bg-gradient-to-l from-background to-transparent"
        />
      )}
    </div>
  );
}
