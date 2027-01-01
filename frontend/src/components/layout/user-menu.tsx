import { ErrorState } from "@/components/market/data-state";
import { useQueryClient } from "@tanstack/react-query";
import { LogIn, LogOut, ShieldCheck, UserRound } from "lucide-react";
import { Link, useNavigate } from "react-router";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useAuthStore } from "@/lib/auth-storage";
import { useMyAgents, useUserMe } from "@/lib/user-queries";
import { cn } from "@/lib/utils";

/**
 * 顶栏的用户菜单：页面是用户视角，agent 不在这里切。
 *
 * 跟哪个 agent 说话由对话页的会话决定（DM 就是某个 agent），其它页面跨 agent 聚合显示。
 * 菜单里的「N 个 agent」只是个数统计，**不选中任何 agent**——请求头里的 `X-Arena-Agent`
 * 由每个调用点按数据归属显式传（item 157 拆掉了全局选中兜底）。
 */
export function UserMenu({ collapsed = false }: { collapsed?: boolean }) {
  const token = useAuthStore((state) => state.token);
  const logout = useAuthStore((state) => state.logout);
  const navigate = useNavigate();
  const qc = useQueryClient();
  const me = useUserMe();
  const myAgents = useMyAgents();
  const agents = myAgents.data?.items ?? [];

  if (!token) {
    return (
      <Button
        variant="outline"
        size={collapsed ? "icon" : "sm"}
        onClick={() => navigate("/login")}
        aria-label="登录"
      >
        <LogIn />
        {!collapsed && <span>登录</span>}
      </Button>
    );
  }

  const name = me.data?.display_name || me.data?.username || "我";

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          size="sm"
          className={cn("gap-2", collapsed && "w-9 px-0")}
        >
          <UserRound className="size-4 shrink-0" />
          {!collapsed && <span className="max-w-[120px] truncate">{name}</span>}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-56">
        <DropdownMenuLabel className="flex items-center justify-between gap-2">
          <span className="truncate">{name}</span>
          <div className="text-xs font-normal text-muted-foreground">
            {myAgents.isError ? <ErrorState message={myAgents.error.message} onRetry={() => void myAgents.refetch()} inline /> : `${agents.length} 个 agent`}
          </div>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuItem asChild className="gap-2">
          <Link to="/admin">
            <ShieldCheck className="size-4" />
            管理后台
          </Link>
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuItem
          onSelect={() => {
            void logout();
            qc.clear();
            navigate("/login", { replace: true });
          }}
          className="gap-2"
        >
          <LogOut className="size-4" />
          退出登录
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
