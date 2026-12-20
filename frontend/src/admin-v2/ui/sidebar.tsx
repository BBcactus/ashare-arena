import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cn } from "@/lib/utils";

/**
 * admin-v2 最小侧栏原语（T0.2）。
 *
 * 只负责布局与样式：宽度、折叠切换、移动端 Sheet 由 `shell/AdminSidebar` / `AdminShell` 决定；
 * 这里不读 media query、不碰 localStorage，方便独立 SSR 渲染与复用。
 */

export const Sidebar = React.forwardRef<
  HTMLElement,
  React.ComponentProps<"aside"> & { collapsed?: boolean }
>(({ className, collapsed = false, ...props }, ref) => (
  <aside
    ref={ref}
    data-slot="sidebar"
    data-collapsed={collapsed ? "true" : "false"}
    className={cn(
      "flex h-full shrink-0 flex-col border-r border-border bg-card text-foreground",
      className,
    )}
    {...props}
  />
));
Sidebar.displayName = "Sidebar";

export const SidebarHeader = React.forwardRef<HTMLDivElement, React.ComponentProps<"div">>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="sidebar-header"
      className={cn(
        "flex h-14 shrink-0 items-center gap-2 border-b border-border px-3",
        className,
      )}
      {...props}
    />
  ),
);
SidebarHeader.displayName = "SidebarHeader";

export const SidebarContent = React.forwardRef<HTMLDivElement, React.ComponentProps<"div">>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="sidebar-content"
      className={cn("flex min-h-0 flex-1 flex-col overflow-y-auto", className)}
      {...props}
    />
  ),
);
SidebarContent.displayName = "SidebarContent";

export const SidebarFooter = React.forwardRef<HTMLDivElement, React.ComponentProps<"div">>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="sidebar-footer"
      className={cn("mt-auto flex shrink-0 flex-col border-t border-border p-2", className)}
      {...props}
    />
  ),
);
SidebarFooter.displayName = "SidebarFooter";

export const SidebarGroup = React.forwardRef<HTMLDivElement, React.ComponentProps<"div">>(
  ({ className, ...props }, ref) => (
    <div ref={ref} data-slot="sidebar-group" className={cn("flex flex-col", className)} {...props} />
  ),
);
SidebarGroup.displayName = "SidebarGroup";

export const SidebarGroupLabel = React.forwardRef<HTMLDivElement, React.ComponentProps<"div">>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="sidebar-group-label"
      className={cn("px-2 pb-1 pt-2 text-xs font-medium text-muted-foreground", className)}
      {...props}
    />
  ),
);
SidebarGroupLabel.displayName = "SidebarGroupLabel";

export const SidebarMenu = React.forwardRef<HTMLUListElement, React.ComponentProps<"ul">>(
  ({ className, ...props }, ref) => (
    <ul
      ref={ref}
      data-slot="sidebar-menu"
      className={cn("flex flex-col gap-0.5", className)}
      {...props}
    />
  ),
);
SidebarMenu.displayName = "SidebarMenu";

export const SidebarMenuItem = React.forwardRef<HTMLLIElement, React.ComponentProps<"li">>(
  ({ className, ...props }, ref) => (
    <li ref={ref} data-slot="sidebar-menu-item" className={cn("relative", className)} {...props} />
  ),
);
SidebarMenuItem.displayName = "SidebarMenuItem";

export function sidebarMenuButtonClass(options: {
  isActive?: boolean;
  collapsed?: boolean;
}): string {
  return cn(
    "group relative flex h-9 w-full items-center gap-2 rounded-md px-2 text-sm outline-none transition-colors",
    "focus-visible:ring-2 focus-visible:ring-ring",
    "[&>svg]:size-4 [&>svg]:shrink-0",
    options.collapsed && "justify-center px-0",
    options.isActive
      ? "bg-primary font-medium text-primary-foreground"
      : "text-muted-foreground hover:bg-accent hover:text-accent-foreground",
  );
}

export interface SidebarMenuButtonProps extends React.ComponentProps<"button"> {
  asChild?: boolean;
  isActive?: boolean;
  collapsed?: boolean;
}

export const SidebarMenuButton = React.forwardRef<HTMLButtonElement, SidebarMenuButtonProps>(
  ({ asChild = false, isActive = false, collapsed = false, className, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp
        ref={ref}
        data-slot="sidebar-menu-button"
        data-active={isActive ? "true" : "false"}
        className={cn(sidebarMenuButtonClass({ isActive, collapsed }), className)}
        {...props}
      />
    );
  },
);
SidebarMenuButton.displayName = "SidebarMenuButton";
