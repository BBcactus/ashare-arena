import { useState } from "react";
import { useNavigate } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Skeleton } from "@/components/ui/skeleton";
import { logoutAdmin } from "@/lib/admin-api";
import { adminRoleLabel } from "@/lib/labels";
import { v2Path } from "../paths";
import { ChangePasswordDialog } from "./ChangePasswordDialog";

/**
 * 顶栏用户菜单（T0.2）。
 *
 * 信息：显示名、@username、角色 Badge；操作：修改密码、退出登录。
 * 退出登录复用 `logoutAdmin`，成功后清空全部 query 缓存并回 `/admin-v2/login`。
 */
export interface AdminUserMenuPrincipal {
  readonly admin: {
    readonly username: string;
    readonly display_name?: string | null;
  };
  readonly role: { readonly name: string };
  readonly permissions: readonly string[];
}

export interface UserMenuProps {
  readonly principal: AdminUserMenuPrincipal | null | undefined;
}

export function UserMenu({ principal }: UserMenuProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [passwordOpen, setPasswordOpen] = useState(false);

  const logoutMutation = useMutation({
    mutationFn: () => logoutAdmin(),
    onSettled: () => {
      queryClient.clear();
      navigate(v2Path("login"), { replace: true });
    },
  });

  if (!principal) {
    return <Skeleton className="size-8 shrink-0 rounded-full" aria-hidden="true" />;
  }

  const displayName = principal.admin.display_name?.trim() || principal.admin.username;
  const username = principal.admin.username;
  const roleLabel = adminRoleLabel(principal.role.name);
  const initial = Array.from(displayName)[0]?.toUpperCase() ?? "管";
  const loggingOut = logoutMutation.isPending;

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-9 shrink-0 gap-1.5 px-1.5 sm:px-2"
            aria-label={`账户菜单：${displayName}`}
          >
            <Avatar className="size-7">
              <AvatarFallback className="text-xs">{initial}</AvatarFallback>
            </Avatar>
            <span className="hidden max-w-24 truncate text-sm sm:inline">{displayName}</span>
            <ChevronDown className="size-3.5 opacity-60" aria-hidden="true" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-56">
          <DropdownMenuLabel className="flex flex-col items-start gap-1">
            <span className="w-full truncate text-sm font-medium">{displayName}</span>
            <span className="w-full truncate text-xs font-normal text-muted-foreground">
              @{username}
            </span>
            <Badge variant="secondary" className="mt-0.5">
              {roleLabel}
            </Badge>
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          <DropdownMenuItem onSelect={() => setPasswordOpen(true)}>修改密码</DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            disabled={loggingOut}
            onSelect={() => logoutMutation.mutate()}
          >
            {loggingOut ? "退出中…" : "退出登录"}
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      <ChangePasswordDialog open={passwordOpen} onOpenChange={setPasswordOpen} />
    </>
  );
}
