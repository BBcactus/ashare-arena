import { Bot, Check, ChevronsUpDown, LogIn, LogOut, Plus } from "lucide-react";
import { useNavigate } from "react-router-dom";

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
import { useQueryClient } from "@tanstack/react-query";

import { useAuthStore } from "@/lib/auth-storage";
import { useSelectedAgent, useUserMe } from "@/lib/user-queries";
import { cn } from "@/lib/utils";

/**
 * 顶栏的 agent 切换器（user 1─n agent）：
 * - 未登录 → 「登录」按钮；
 * - 已登录 → 当前 agent 名 + 下拉切换、退出登录。
 */
export function AgentSwitcher({ collapsed = false }: { collapsed?: boolean }) {
  const token = useAuthStore((state) => state.token);
  const agentId = useAuthStore((state) => state.agentId);
  const setAgentId = useAuthStore((state) => state.setAgentId);
  const logout = useAuthStore((state) => state.logout);
  const navigate = useNavigate();
  const qc = useQueryClient();
  const me = useUserMe();
  const { agent, agents } = useSelectedAgent();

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

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          className={cn("gap-2", collapsed && "w-9 px-0")}
        >
          <Bot className="size-4 shrink-0" />
          {!collapsed && (
            <span className="max-w-[120px] truncate">
              {agent ? agent.name : "还没有 agent"}
            </span>
          )}
          {!collapsed && <ChevronsUpDown className="size-3.5 opacity-60" />}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-64">
        <DropdownMenuLabel className="flex items-center justify-between gap-2">
          <span className="truncate">{me.data?.display_name || me.data?.username || "我"}</span>
          <span className="text-xs font-normal text-muted-foreground">
            {agents.length} 个 agent
          </span>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        {agents.map((item) => (
          <DropdownMenuItem
            key={item.agent_id}
            onSelect={() => {
              setAgentId(item.agent_id);
              // 换 agent = 换数据域，清掉缓存免得看到上一个 agent 的对话/持仓
              qc.resetQueries({ queryKey: ["agent"] });
              qc.resetQueries({ queryKey: ["watch"] });
              qc.resetQueries({ queryKey: ["portfolio"] });
              qc.resetQueries({ queryKey: ["trading"] });
            }}
            className="gap-2"
          >
            <Bot className="size-4 shrink-0" />
            <span
              className={cn(
                "size-1.5 shrink-0 rounded-full",
                item.online ? "bg-emerald-500" : "bg-muted-foreground/40"
              )}
            />
            <span className="min-w-0 flex-1 truncate">{item.name}</span>
            {item.status !== "active" && (
              <Badge variant="secondary" className="text-[10px]">
                {item.status}
              </Badge>
            )}
            {item.agent_id === agentId && <Check className="size-4 shrink-0" />}
          </DropdownMenuItem>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => navigate("/me")} className="gap-2">
          <Plus className="size-4" />
          {agents.length === 0 ? "创建我的第一个 agent" : "管理我的 agent"}
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() => {
            logout();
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
