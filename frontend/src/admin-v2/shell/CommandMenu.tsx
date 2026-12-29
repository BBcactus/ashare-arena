import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import type { AdminPermissionPrincipal } from "../api/permissions";
import { ADMIN_ROUTES, type AdminRoute } from "../routes";
import {
  ADMIN_COMMAND_GROUP_LABELS,
  buildAdminCommandGroups,
  type AdminCommandEntry,
  type AdminCommandGroupKey,
  type AdminPageAction,
} from "./command-model";
import type { AdminTheme } from "./preferences";

/**
 * ⌘K / Ctrl+K 命令面板（T0.2 最小可用版）。
 *
 * 分组：页面跳转（已实现且当前管理员有权限的侧栏页）/ 当前页操作（页面注册，暂无）/ 全局动作（切换主题）。
 * 只列当前管理员有权限的项；输入可匹配标题、分组名与权限中文标签；选中页面直接 navigate。
 */
export interface AdminCommandMenuProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly principal: AdminPermissionPrincipal | null | undefined;
  readonly theme: AdminTheme;
  readonly onToggleTheme: () => void;
  readonly routes?: readonly AdminRoute[];
  readonly pageActions?: readonly AdminPageAction[];
}

export function AdminCommandMenu({
  open,
  onOpenChange,
  principal,
  theme,
  onToggleTheme,
  routes = ADMIN_ROUTES,
  pageActions = [],
}: AdminCommandMenuProps) {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");

  useEffect(() => {
    if (!open) setQuery("");
  }, [open]);

  const groups = buildAdminCommandGroups({ principal, routes, theme, pageActions });
  const totalEntries =
    groups.pages.length + groups.pageActions.length + groups.globalActions.length;

  const close = () => {
    setQuery("");
    onOpenChange(false);
  };

  const runEntry = (entry: AdminCommandEntry) => {
    if (entry.disabled) return;
    close();
    if (entry.group === "pages" && entry.to) {
      navigate(entry.to);
      return;
    }
    if (entry.action === "toggle-theme") {
      onToggleTheme();
      return;
    }
    entry.onSelect?.();
  };

  const renderGroup = (
    key: AdminCommandGroupKey,
    heading: string,
    entries: readonly AdminCommandEntry[],
  ) => {
    if (entries.length === 0) return null;
    return (
      <CommandGroup key={key} heading={heading}>
        {entries.map((entry) => {
          const Icon = entry.icon;
          return (
            <CommandItem
              key={entry.id}
              value={`${entry.id} ${entry.value}`}
              disabled={entry.disabled}
              onSelect={() => runEntry(entry)}
            >
              {Icon ? <Icon className="size-4 shrink-0" aria-hidden="true" /> : null}
              <span className="min-w-0 flex-1 truncate">{entry.label}</span>
              {entry.disabled && entry.disabledReason ? (
                <span className="shrink-0 text-xs text-muted-foreground">
                  {entry.disabledReason}
                </span>
              ) : entry.groupLabel ? (
                <span className="shrink-0 text-xs text-muted-foreground">
                  {entry.groupLabel}
                </span>
              ) : null}
            </CommandItem>
          );
        })}
      </CommandGroup>
    );
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) setQuery("");
        onOpenChange(next);
      }}
    >
      <DialogContent className="overflow-hidden p-0" aria-describedby={undefined}>
        <DialogTitle className="sr-only">命令面板</DialogTitle>
        <Command loop>
          <CommandInput
            placeholder="搜索页面或操作"
            value={query}
            onValueChange={setQuery}
          />
          <CommandList className="max-h-[min(360px,60vh)]">
            <CommandEmpty>
              {totalEntries === 0 ? "暂无可用的页面或操作" : "没有匹配的页面或操作"}
            </CommandEmpty>
            {renderGroup("pages", ADMIN_COMMAND_GROUP_LABELS.pages, groups.pages)}
            {renderGroup(
              "pageActions",
              ADMIN_COMMAND_GROUP_LABELS.pageActions,
              groups.pageActions,
            )}
            {renderGroup(
              "globalActions",
              ADMIN_COMMAND_GROUP_LABELS.globalActions,
              groups.globalActions,
            )}
          </CommandList>
        </Command>
      </DialogContent>
    </Dialog>
  );
}
