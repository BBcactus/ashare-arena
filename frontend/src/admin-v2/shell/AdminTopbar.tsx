import { useEffect, useState } from "react";
import { Menu, PanelLeftOpen, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { AdminPrincipal } from "@/lib/admin-api";
import { cn } from "@/lib/utils";
import { commandShortcutHint } from "./command-model";
import { Breadcrumbs, type AdminBreadcrumbItem } from "./Breadcrumbs";
import type { AdminTheme } from "./preferences";
import { ThemeToggle } from "./ThemeToggle";
import { UserMenu } from "./UserMenu";
import { Kbd } from "../ui/kbd";

/**
 * 管理后台 v2 顶栏（T0.2）。
 *
 * sticky top-0 h-14；左侧 = 移动端菜单按钮（<768）+ 折叠态展开按钮（≥768）+ 面包屑；
 * 右侧 = ⌘K 搜索入口 + 主题切换 + 用户菜单；页面滚动后加轻阴影、不改高度。
 */

export interface AdminTopbarProps {
  readonly breadcrumbItems: readonly AdminBreadcrumbItem[];
  readonly breadcrumbTail?: string | null;
  /** 当前是否是折叠态（决定是否显示「展开侧栏」按钮）。 */
  readonly collapsed: boolean;
  readonly theme: AdminTheme;
  readonly principal: AdminPrincipal | null;
  readonly onToggleSidebar: () => void;
  readonly onOpenMobileNav: () => void;
  readonly onOpenCommandMenu: () => void;
  readonly onToggleTheme: () => void;
}

export function AdminTopbar({
  breadcrumbItems,
  breadcrumbTail,
  collapsed,
  theme,
  principal,
  onToggleSidebar,
  onOpenMobileNav,
  onOpenCommandMenu,
  onToggleTheme,
}: AdminTopbarProps) {
  const [scrolled, setScrolled] = useState(false);

  useEffect(() => {
    const handleScroll = () => setScrolled(window.scrollY > 0);
    handleScroll();
    window.addEventListener("scroll", handleScroll, { passive: true });
    return () => window.removeEventListener("scroll", handleScroll);
  }, []);

  const shortcutHint = commandShortcutHint();

  return (
    <header
      className={cn(
        "sticky top-0 z-30 flex h-14 shrink-0 items-center gap-2 border-b border-border bg-background/95 px-3 backdrop-blur transition-shadow supports-[backdrop-filter]:bg-background/80 sm:px-4",
        scrolled && "shadow-sm",
      )}
    >
      <div className="flex min-w-0 flex-1 items-center gap-1.5">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-9 shrink-0 md:hidden"
          aria-label="打开导航菜单"
          onClick={onOpenMobileNav}
        >
          <Menu className="size-5" aria-hidden="true" />
        </Button>
        {collapsed ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="hidden size-9 shrink-0 md:inline-flex"
            aria-label="展开侧栏"
            onClick={onToggleSidebar}
          >
            <PanelLeftOpen className="size-4" aria-hidden="true" />
          </Button>
        ) : null}
        <Breadcrumbs items={breadcrumbItems} tail={breadcrumbTail} />
      </div>

      <div className="flex shrink-0 items-center gap-1">
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-9 gap-2 px-2 text-muted-foreground sm:px-3"
          aria-label="打开命令面板"
          aria-keyshortcuts="Control+K Meta+K"
          onClick={onOpenCommandMenu}
        >
          <Search className="size-4" aria-hidden="true" />
          <span className="hidden text-xs lg:inline">搜索</span>
          <Kbd className="hidden sm:inline-flex">{shortcutHint}</Kbd>
        </Button>
        <ThemeToggle theme={theme} onToggleTheme={onToggleTheme} />
        <UserMenu principal={principal} />
      </div>
    </header>
  );
}
