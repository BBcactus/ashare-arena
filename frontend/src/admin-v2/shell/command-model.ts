import type { LucideIcon } from "lucide-react";
import { Moon, Sun } from "lucide-react";
import { adminPermissionLabel, can, type AdminPermissionPrincipal } from "../api/permissions";
import { v2Path } from "../paths";
import { ADMIN_ROUTES, adminNavGroupsFor, type AdminRoute } from "../routes";
import type { AdminTheme } from "./preferences";

/**
 * 命令面板（⌘K）的数据模型与快捷键判断（T0.2，纯函数）。
 *
 * 分组：页面跳转（当前管理员有权限的已实现侧栏页）/ 当前页操作（页面注册，暂无）/ 全局动作（切换主题）。
 * `value` 把标题、分组中文名、路由名与权限中文标签拼在一起，cmdk 过滤时都能命中。
 */

export type AdminCommandGroupKey = "pages" | "pageActions" | "globalActions";

export type AdminGlobalActionId = "toggle-theme";

export interface AdminPageAction {
  readonly id: string;
  readonly label: string;
  readonly permission?: string;
  readonly keywords?: readonly string[];
  readonly icon?: LucideIcon;
  readonly disabled?: boolean;
  readonly disabledReason?: string;
  readonly onSelect: () => void;
}

export interface AdminCommandEntry {
  readonly id: string;
  readonly group: AdminCommandGroupKey;
  readonly label: string;
  /** 页面跳转时为侧栏分组中文名（如「运营」），其它分组为空。 */
  readonly groupLabel?: string;
  readonly value: string;
  readonly icon?: LucideIcon;
  readonly to?: string;
  readonly action?: AdminGlobalActionId;
  readonly disabled?: boolean;
  readonly disabledReason?: string;
  readonly onSelect?: () => void;
}

export interface AdminCommandGroupSet {
  readonly pages: readonly AdminCommandEntry[];
  readonly pageActions: readonly AdminCommandEntry[];
  readonly globalActions: readonly AdminCommandEntry[];
}

export interface BuildAdminCommandGroupsInput {
  readonly principal: AdminPermissionPrincipal | null | undefined;
  readonly routes?: readonly AdminRoute[];
  readonly theme: AdminTheme;
  readonly pageActions?: readonly AdminPageAction[];
}

export function buildAdminCommandGroups({
  principal,
  routes = ADMIN_ROUTES,
  theme,
  pageActions = [],
}: BuildAdminCommandGroupsInput): AdminCommandGroupSet {
  const pages: AdminCommandEntry[] = [];
  for (const group of adminNavGroupsFor(principal, routes)) {
    for (const route of group.routes) {
      pages.push({
        id: `page:${route.name}`,
        group: "pages",
        groupLabel: group.label,
        label: route.label,
        icon: route.icon,
        to: v2Path(route.name),
        value: [
          route.label,
          group.label,
          route.name,
          route.path,
          adminPermissionLabel(route.permission),
        ].join(" "),
      });
    }
  }

  const allowedActions: AdminCommandEntry[] = [];
  for (const action of pageActions) {
    if (!can(principal, action.permission)) continue;
    allowedActions.push({
      id: `page-action:${action.id}`,
      group: "pageActions",
      label: action.label,
      icon: action.icon,
      value: [
        action.label,
        "当前页操作",
        ...(action.keywords ?? []),
        adminPermissionLabel(action.permission),
      ].join(" "),
      disabled: action.disabled,
      disabledReason: action.disabledReason,
      onSelect: action.onSelect,
    });
  }

  const themeLabel = theme === "dark" ? "切换到亮色主题" : "切换到暗色主题";
  const globalActions: AdminCommandEntry[] = [
    {
      id: "action:toggle-theme",
      group: "globalActions",
      label: themeLabel,
      icon: theme === "dark" ? Sun : Moon,
      action: "toggle-theme",
      value: [themeLabel, "全局动作", "切换主题", "主题", "亮色", "暗色", "theme"].join(" "),
    },
  ];

  return { pages, pageActions: allowedActions, globalActions };
}

export const ADMIN_COMMAND_GROUP_LABELS: Readonly<Record<AdminCommandGroupKey, string>> = {
  pages: "页面跳转",
  pageActions: "当前页操作",
  globalActions: "全局动作",
};

export interface ShortcutLikeEvent {
  readonly key: string;
  readonly ctrlKey?: boolean;
  readonly metaKey?: boolean;
  readonly altKey?: boolean;
  readonly shiftKey?: boolean;
  readonly isComposing?: boolean;
}

/** Ctrl+K 与 ⌘K 都打开命令面板；带 Alt/Shift 或输入法组合中不拦截。 */
export function isCommandMenuShortcut(event: ShortcutLikeEvent): boolean {
  if (event.isComposing) return false;
  if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return false;
  return event.key.toLowerCase() === "k";
}

/** 顶栏快捷键提示：macOS/iOS 显示 ⌘K，其余显示 Ctrl K。 */
export function commandShortcutHint(platform?: string): string {
  const resolved =
    platform ?? (typeof navigator !== "undefined" ? (navigator.platform ?? "") : "");
  return /Mac|iPhone|iPad|iPod/i.test(resolved) ? "⌘K" : "Ctrl K";
}
