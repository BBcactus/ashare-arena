import * as React from "react";
import { Link, NavLink } from "react-router";
import { Activity, ArrowLeft, PanelLeftClose, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import type { AdminPermissionPrincipal } from "../api/permissions";
import { v2Path } from "../paths";
import { useAdminBase } from "./admin-base";
import {
  ADMIN_ROUTES,
  adminNavGroupsFor,
  type AdminBadge,
  type AdminRoute,
} from "../routes";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  sidebarMenuButtonClass,
} from "../ui/sidebar";

/**
 * 管理后台 v2 侧栏（T0.2）。
 *
 * 只负责渲染：宽度（w-60 / w-14）、折叠切换、移动端 Sheet 都在 AdminShell 决定；
 * 本组件不读 media query、不写 localStorage，方便独立 SSR 测试。
 * 折叠态下每个入口都有可访问名（aria-label）与右侧 Tooltip；分组之间用分隔线替代标题。
 */

export type AdminBadgeCounts = Readonly<Partial<Record<AdminBadge, number>>>;

export interface AdminSidebarProps {
  readonly principal: AdminPermissionPrincipal | null | undefined;
  readonly collapsed?: boolean;
  readonly routes?: readonly AdminRoute[];
  /** 侧栏菜单徽标计数（pendingEntries / breakers / …），T0.2 暂无数据源，默认空。 */
  readonly badgeCounts?: AdminBadgeCounts;
  /** 展开态头部「折叠侧栏」按钮；折叠态 / 移动端抽屉里不传。 */
  readonly onToggleCollapse?: () => void;
  /** 移动端抽屉里的关闭按钮（点 X）。 */
  readonly onClose?: () => void;
  readonly closeLabel?: string;
  /** 点击任一导航链接后的回调（关闭临时抽屉 / 浮层）。 */
  readonly onNavigate?: () => void;
  readonly className?: string;
}

function badgeCountFor(route: AdminRoute, counts: AdminBadgeCounts): number {
  if (!route.badge) return 0;
  const value = counts[route.badge] ?? 0;
  return Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

export function AdminSidebar({
  principal,
  collapsed = false,
  routes = ADMIN_ROUTES,
  badgeCounts = {},
  onToggleCollapse,
  onClose,
  closeLabel = "关闭导航菜单",
  onNavigate,
  className,
}: AdminSidebarProps) {
  const adminBase = useAdminBase();
  const navGroups = adminNavGroupsFor(principal, routes);
  const headerAction = onClose ? (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className="size-7 shrink-0"
      aria-label={closeLabel}
      onClick={onClose}
    >
      <X className="size-4" aria-hidden="true" />
    </Button>
  ) : !collapsed && onToggleCollapse ? (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className="size-7 shrink-0"
      aria-label="折叠侧栏"
      onClick={onToggleCollapse}
    >
      <PanelLeftClose className="size-4" aria-hidden="true" />
    </Button>
  ) : null;

  const brand = collapsed ? (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          to={adminBase}
          onClick={onNavigate}
          aria-label="缅A竞技台管理后台"
          className="flex size-9 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Activity className="size-4" aria-hidden="true" />
        </Link>
      </TooltipTrigger>
      <TooltipContent side="right">缅A竞技台 · 管理后台</TooltipContent>
    </Tooltip>
  ) : (
    <Link
      to={adminBase}
      onClick={onNavigate}
      className="flex min-w-0 items-center gap-2 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <span className="flex size-8 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground">
        <Activity className="size-4" aria-hidden="true" />
      </span>
      <span className="truncate text-sm font-semibold">缅A竞技台</span>
      <Badge variant="secondary" className="shrink-0 px-1.5 py-0 text-xs">
        管理后台
      </Badge>
    </Link>
  );

  const backToTradingLink = (
    <SidebarMenuButton asChild collapsed={collapsed}>
      <Link
        to="/chat"
        onClick={onNavigate}
        aria-label={collapsed ? "返回交易台" : undefined}
      >
        <ArrowLeft aria-hidden="true" />
        {!collapsed ? <span className="min-w-0 flex-1 truncate">返回交易台</span> : null}
      </Link>
    </SidebarMenuButton>
  );

  return (
    <TooltipProvider delayDuration={200}>
      <Sidebar
        aria-label="管理后台侧栏"
        collapsed={collapsed}
        className={cn(
          "w-60 transition-[width] duration-200 ease-out motion-reduce:transition-none",
          collapsed && "w-14",
          className,
        )}
      >
        <SidebarHeader
          className={cn(
            "justify-between",
            collapsed ? "justify-center px-0" : "gap-1.5",
          )}
        >
          {brand}
          {!collapsed ? headerAction : null}
        </SidebarHeader>

        <SidebarContent>
          {navGroups.length > 0 ? (
            <nav aria-label="管理后台导航" className="flex flex-col px-2 py-2">
              {navGroups.map((group, groupIndex) => (
                <React.Fragment key={group.id}>
                  {collapsed && groupIndex > 0 ? <Separator className="my-1.5" /> : null}
                  <SidebarGroup role="group" aria-label={group.label}>
                    {!collapsed ? (
                      <SidebarGroupLabel>{group.label}</SidebarGroupLabel>
                    ) : null}
                    <SidebarMenu>
                      {group.routes.map((route) => {
                        const Icon = route.icon;
                        const count = badgeCountFor(route, badgeCounts);
                        const accessibleName =
                          count > 0 ? `${route.label}，${count} 项待处理` : route.label;
                        const link = (
                          <NavLink
                            key={route.name}
                            to={v2Path(route.name)}
                            end={route.path === ""}
                            onClick={onNavigate}
                            aria-label={collapsed ? accessibleName : undefined}
                            className={({ isActive }) =>
                              sidebarMenuButtonClass({ isActive, collapsed })
                            }
                          >
                            {({ isActive }) => (
                              <>
                                {Icon ? <Icon aria-hidden="true" /> : null}
                                {!collapsed ? (
                                  <span className="min-w-0 flex-1 truncate text-left">
                                    {route.label}
                                  </span>
                                ) : null}
                                {!collapsed && count > 0 ? (
                                  <Badge
                                    variant={isActive ? "secondary" : "outline"}
                                    className="h-5 min-w-5 shrink-0 justify-center px-1.5 py-0 text-xs tabular-nums"
                                  >
                                    {count > 99 ? "99+" : count}
                                  </Badge>
                                ) : null}
                                {collapsed && count > 0 ? (
                                  <span
                                    aria-hidden="true"
                                    className="absolute right-1.5 top-1.5 size-1.5 rounded-full bg-current"
                                  />
                                ) : null}
                              </>
                            )}
                          </NavLink>
                        );
                        return (
                          <SidebarMenuItem key={route.name}>
                            {collapsed ? (
                              <Tooltip>
                                <TooltipTrigger asChild>{link}</TooltipTrigger>
                                <TooltipContent side="right">
                                  {count > 0 ? `${route.label} · ${count}` : route.label}
                                </TooltipContent>
                              </Tooltip>
                            ) : (
                              link
                            )}
                          </SidebarMenuItem>
                        );
                      })}
                    </SidebarMenu>
                  </SidebarGroup>
                </React.Fragment>
              ))}
            </nav>
          ) : null}
        </SidebarContent>

        <SidebarFooter>
          {collapsed ? (
            <Tooltip>
              <TooltipTrigger asChild>{backToTradingLink}</TooltipTrigger>
              <TooltipContent side="right">返回交易台</TooltipContent>
            </Tooltip>
          ) : (
            backToTradingLink
          )}
        </SidebarFooter>
      </Sidebar>
    </TooltipProvider>
  );
}
